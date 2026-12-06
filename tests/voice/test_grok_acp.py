"""Grok over ACP: requests are answered, a dead process stops taking prompts, a bare grok is not the driver."""

import contextlib
import json
import os
import queue
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from voice import grok_acp
from voice.agents import Process
from voice.permissions import child_flags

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
        self.assertEqual(Process(1, ["/home/u/.grok/bin/agent-host"]).agent, "cursor")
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
                grok_acp.record_pane_socket("%9", sock)
                self.assertEqual(grok_acp.send_prompt("%9", 'say "hi" `now`'), "")
            self.assertEqual(prompts.get(timeout=2), 'say "hi" `now`')
