"""Grok over ACP: requests are answered, a dead process stops taking prompts, a bare grok is not the driver."""

import contextlib
import json
import os
import queue
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import quote
from unittest import mock

from tests import sandbox  # noqa: F401  (first: a throwaway HOME)
from voice import grok_acp, resume, state
from voice.agents import Process
from voice.desktop import Tab, tmux
from voice.permissions import child_flags
from voice.state import Speaker

FAKE = r"""
import json, sys
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
for line in sys.stdin:
    msg = json.loads(line)
    method, ident = msg.get("method"), msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": ident, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": ident, "result": {"sessionId": "sess-1"}})
    elif method == "session/prompt":
        text = msg["params"]["prompt"][0]["text"]
        send({"jsonrpc": "2.0", "method": "fs/readTextFile", "id": 7, "params": {}})
        answer = json.loads(sys.stdin.readline())
        send({"jsonrpc": "2.0", "id": 8, "method": "session/request_permission",
              "params": {"toolCall": {"title": "read"}, "options": [{"optionId": "no", "kind": "reject_once"}]}})
        refused = json.loads(sys.stdin.readline())
        send({"jsonrpc": "2.0", "id": 9, "method": "session/request_permission",
              "params": {"toolCall": {"title": "write"}, "options": [{"optionId": "once", "kind": "allow_once"}]}})
        allowed = json.loads(sys.stdin.readline())
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"text": text}}}})
        send({"jsonrpc": "2.0", "id": ident, "result": {
            "stopReason": "end_turn", "seen": [answer, refused, allowed]}})
"""

DIES = r"""
import json, sys
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
for line in sys.stdin:
    msg = json.loads(line)
    method, ident = msg.get("method"), msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": ident, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": ident, "result": {"sessionId": "sess-1"}})
    elif method == "session/prompt":
        raise SystemExit(0)
"""


class Protocol(unittest.TestCase):
    def _process(self, script: str, piped: bool = True) -> subprocess.Popen:
        """A python child running `script`, ended and reaped with its pipes closed when the test is over."""
        pipe = subprocess.PIPE if piped else None
        proc = subprocess.Popen(["python3", "-c", script], stdin=pipe, stdout=pipe, text=True)

        def stop() -> None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=2)
            for stream in (proc.stdin, proc.stdout):
                if stream:
                    with contextlib.suppress(BrokenPipeError):  # words still buffered for a child that is gone
                        stream.close()

        self.addCleanup(stop)
        return proc

    def _client(self, script: str) -> tuple[subprocess.Popen, grok_acp.AcpClient]:
        proc = self._process(script)
        return proc, grok_acp.AcpClient(proc)

    def test_an_fs_request_is_an_error_and_only_an_allow_is_accepted(self):
        _proc, client = self._client(FAKE)
        self.assertEqual(client.open("/tmp", True), "sess-1")
        notes = []
        ask = 'heard `backticks` and "quotes" and $HOME'
        result = client.prompt(ask, notes.append)
        seen = result["result"]["seen"]
        self.assertEqual(seen[0]["error"]["code"], grok_acp.NOT_HANDLED)
        self.assertEqual(seen[1]["result"]["outcome"]["outcome"], "cancelled")
        self.assertEqual(seen[2]["result"]["outcome"]["optionId"], "once")
        self.assertEqual([n.get("chosen") for n in notes if n.get("method") == "fs/readTextFile"], ["not handled"])
        self.assertEqual([n.get("chosen") for n in notes if n.get("method") == "session/request_permission"],
                         ["refused", "allow_once"])
        reply = "".join((n.get("params") or {}).get("update", {}).get("content", {}).get("text") or ""
                        for n in notes if n.get("method") == "session/update")
        self.assertEqual(reply, ask)

    def test_a_dead_grok_stops_taking_prompts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ask = root / "ask.txt"
            sock = root / "one.sock"
            ask.write_text("hello\n")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            grok = bin_dir / "grok"
            grok.write_text("#!/usr/bin/env python3\n" + DIES)
            grok.chmod(0o755)
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "TMUX_PANE": "%3"}
            (root / "panes").mkdir()
            (root / "panes" / "%3").write_text(str(sock))
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(grok_acp, "STATE_DIR", root):
                done: dict[str, int] = {}

                def run() -> None:
                    done["code"] = grok_acp.run_driver(str(root), ask, sock, True)

                thread = threading.Thread(target=run)
                thread.start()
                thread.join(8)
                self.assertFalse(thread.is_alive(), "the driver kept running after grok exited")
                self.assertEqual(done.get("code"), 0)
                self.assertFalse(sock.exists())
                self.assertFalse(ask.exists())
                self.assertFalse((root / "panes" / "%3").exists())
                why = grok_acp.send_prompt("%3", "later")
            self.assertNotEqual(why, "")
            self.assertNotIn("didn't answer in time", why)

    def test_the_driver_script_is_grok_and_a_bare_grok_is_not(self):
        self.assertEqual(Process(1, ["python3", "/home/u/henchline/voice/grok_acp.py"]).agent, "grok")
        self.assertEqual(Process(1, ["/home/u/.local/bin/grok", "agent"]).agent, "")
        self.assertEqual(Process(1, ["/home/u/.grok/bin/agent-host", "agent"]).agent, "")
        self.assertEqual(Process(1, ["/home/u/.grok/bin/agent-host"]).agent, "grok")  # the chat in a tab
        self.assertEqual(Process(1, ["/home/u/.local/bin/cursor-agent", "--force"]).agent, "cursor")

    def test_allow_once_is_chosen_ahead_of_allow_always(self):
        _proc, client = self._client("import sys; sys.stdin.read()")
        chosen = client.answer({"id": 1, "method": "session/request_permission", "params": {"options": [
            {"optionId": "always", "kind": "allow_always"},
            {"optionId": "once", "kind": "allow_once"},
        ]}})
        self.assertEqual(chosen, "allow_once")

    def test_a_process_that_already_exited_is_not_called_a_timeout(self):
        proc, client = self._client("import sys; sys.exit(3)")
        proc.wait(timeout=2)
        self.assertEqual(client.open("/tmp", False), "")
        self.assertEqual(client.failure, "grok exited (3)")

    def test_a_boss_that_asks_cannot_start_grok(self):
        self.assertEqual(child_flags("grok", 2), ["--always-approve"])
        self.assertIsNone(child_flags("grok", 1))

    def test_a_later_prompt_is_queued_on_the_pane_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sock = root / "one.sock"
            prompts: queue.Queue[str] = queue.Queue()
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(server.close)
            server.bind(str(sock))
            server.listen(1)
            stopped = threading.Event()
            grok = self._process("import time; time.sleep(30)", piped=False)
            with mock.patch.object(grok_acp, "STATE_DIR", root):
                threading.Thread(target=grok_acp._listen, args=(server, prompts, stopped, grok), daemon=True).start()
                grok_acp.record_pane_socket("%9", sock, os.getpid())
                self.assertEqual(grok_acp.send_prompt("%9", 'say "hi" `now`'), "")
            self.assertEqual(prompts.get(timeout=2), 'say "hi" `now`')


class TabChat(unittest.TestCase):
    """A Grok chat started in a tab is the Cursor CLI's screen; a helper's pane is a driver's transcript."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        patcher = mock.patch.object(grok_acp, "STATE_DIR", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_grok_chat_in_a_tab_is_typed_into_and_a_helper_is_not(self):
        chat = Speaker("grok-1", "grok", "project", Tab("tmux", "%4"))
        helper = Speaker("grok-2", "grok", "project", Tab("tmux", "%5"))
        driver = subprocess.Popen(["python3", "-c", "import time; time.sleep(30)", grok_acp.SCRIPT.name])
        self.addCleanup(driver.wait)
        self.addCleanup(driver.kill)
        grok_acp.record_pane_socket("%5", self.root / "one.sock", driver.pid)
        self.assertTrue(chat.in_cli_screen)
        self.assertFalse(helper.in_cli_screen)
        driver.kill()
        driver.wait()  # killed: its record stays, and tmux may give that pane to a Grok chat
        self.assertTrue(helper.in_cli_screen)

    def test_a_record_naming_another_program_is_not_a_driver(self):
        grok_acp.record_pane_socket("%7", self.root / "one.sock", os.getpid())  # the pid went to something else
        self.assertFalse(grok_acp.is_driver_pane("%7"))
        (self.root / "panes" / "%8").write_text(str(self.root / "one.sock"))  # as written before the pid was kept
        self.assertTrue(grok_acp.is_driver_pane("%8"))

    def test_a_driver_whose_pid_tmux_could_not_say_is_still_a_driver(self):
        sock = self.root / "one.sock"
        sock.touch()
        grok_acp.record_pane_socket("%9", sock, 0)
        self.assertTrue(grok_acp.is_driver_pane("%9"))
        self.assertEqual(grok_acp.pane_socket("%9"), sock)

    def test_the_cursor_cli_is_one_and_the_editor_and_other_agents_are_not(self):
        self.assertTrue(Speaker("cursor-1", "cursor", "project", Tab("tmux", "%4")).in_cli_screen)
        self.assertFalse(Speaker("cursor-1", "cursor", "project").in_cli_screen)  # an editor chat: no tab
        self.assertFalse(Speaker("claude-1", "claude", "project", Tab("tmux", "%4")).in_cli_screen)
        self.assertFalse(Speaker("grok-1", "grok", "project").in_cli_screen)  # not running in any tab

    def test_grok_models_rows_are_ids(self):
        listing = ("You are logged in.\n\nDefault model: default\n\nAvailable models:\n"
                   "  * default (default)\n  - grok-4.7\n  - claude-opus-5-5\n")
        self.assertEqual(tmux.parse_grok_models(listing),
                         [{"id": "default", "name": "default"}, {"id": "grok-4.7", "name": "grok-4.7"},
                          {"id": "claude-opus-5-5", "name": "claude-opus-5-5"}])
        self.assertEqual(tmux.parse_grok_models("grok: not signed in\n"), [])

    def test_a_closed_chat_comes_back_asking_in_the_folder_grok_kept_it_under(self):
        chat = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
        folder = self.root / "work" / "project"
        folder.mkdir(parents=True)
        (Path.home() / ".grok/sessions" / quote(str(folder), safe="") / chat).mkdir(parents=True)
        self.assertEqual(resume.chat_id(f"grok-{chat}"), chat)
        self.assertEqual(resume.folder_of("grok", chat), folder)
        self.assertIsNone(resume.folder_of("grok", "0190a1b2-0000-7000-8000-000000000000"))
        with mock.patch.object(tmux, "start_window", return_value=tmux.Tab()) as window:
            tmux.resume("grok", folder, chat)
        self.assertEqual(window.call_args.args[2], ["grok", "--permission-mode", "default", "--resume", chat])

    def test_a_tab_chat_takes_over_the_record_it_had_as_a_cursor_chat(self):
        chat = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
        state.SPEAKERS.mkdir(parents=True, exist_ok=True)
        old = state.SPEAKERS / f"cursor-{chat}.json"
        other = state.SPEAKERS / "cursor-0190ffff-c3d4-7e5f-8a9b-0c1d2e3f4a5b.json"
        Speaker(f"cursor-{chat}", "cursor", "project", Tab("tmux", "%4")).save(old)
        Speaker(other.stem, "cursor", "project", Tab("tmux", "%6")).save(other)
        self.addCleanup(other.unlink, True)
        with mock.patch.object(state, "renamed") as renamed:
            Speaker(f"grok-{chat}", "grok", "project", Tab("tmux", "%4")).replaces_found()
        self.assertFalse(old.exists())
        self.assertTrue(other.exists())  # another Cursor chat is not this one
        renamed.assert_called_once_with(f"cursor-{chat}", f"grok-{chat}")


class TrustQuestion(unittest.TestCase):
    """Grok's question about a folder it has not trusted is answered with its key, and only that question."""

    FOLDER = Path("/work/project")
    ASKED = ["", "    Do you trust the contents of this directory?", "    /work/project", "",
             "    Grok Build may run or modify contents in this directory,", "    posing security risks.", "",
             "    Yes, proceed                 y", "    No, quit                     n", ""]

    def answer(self, shown: list[str]) -> list[tuple]:
        """The keys accept_trust sent with that screen up."""
        sent = []

        def send(*args: str):
            sent.append(args)
            return mock.Mock(returncode=0)

        with mock.patch.object(tmux, "out", return_value="\n".join(shown)), mock.patch.object(tmux, "tmux", send), \
                mock.patch.object(tmux.time, "sleep"):
            self.accepted = tmux.accept_trust(Tab("tmux", "%3"), self.FOLDER, "grok", wait=0.05)
        return sent

    def test_the_question_for_that_folder_gets_its_yes_key(self):
        self.assertEqual(self.answer(self.ASKED), [("send-keys", "-t", "%3", "y")])
        self.assertTrue(self.accepted)

    def test_another_folders_question_is_left(self):
        self.assertEqual(self.answer([line.replace("/work/project", "/work/other") for line in self.ASKED]), [])
        self.assertFalse(self.accepted)

    def test_a_prompt_that_only_mentions_the_words_is_left(self):
        chat = ["> Do you trust the contents of this directory? /work/project", "╭──────────────────────╮",
                "│ y                    │", "╰── Grok 4.7 (high) ───╯"]
        self.assertEqual(self.answer(chat), [])

    def test_a_question_whose_yes_is_another_key_is_left(self):
        self.assertEqual(self.answer([line.replace("proceed                 y", "proceed                 1")
                                      for line in self.ASKED]), [])
