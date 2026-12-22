"""voice/launchers.py and its users: which files are offered, the words a launcher's chat starts and resumes with,
the environment mark, and a launcher's chat never reopened with the agent's own program."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox  # noqa: F401  (first: a throwaway HOME)
import routing
from voice import launchers
from voice.agents import Process
from voice.desktop import Tab, tmux
from voice.launchers import Launcher, read_launchers
from voice.state import Speaker

CHAT = "5a5a5a5a-1111-4222-8333-444444444444"
LOCAL = Launcher("my-local", ("my-local-claude", "--quiet"), "claude")


class Files(unittest.TestCase):
    """The folder is read as it is: each file offered, or skipped with why."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        self.bin = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        program = self.bin / "my-local-claude"
        program.write_text("#!/bin/sh\nexec claude \"$@\"\n")
        program.chmod(0o755)
        for patch in (mock.patch.object(launchers, "_FOLDER", self.folder),
                      mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ.get('PATH', '')}"})):
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, name: str, text: str) -> None:
        (self.folder / name).write_text(text)

    def test_a_good_file_is_offered_by_its_name(self):
        self.write("my-local.json", json.dumps({"command": ["my-local-claude", "--quiet"], "agent": "claude"}))
        self.assertEqual(read_launchers(), ([LOCAL], {}))

    def test_bad_files_are_skipped_with_why(self):
        self.write("ok.json", json.dumps({"command": ["my-local-claude"], "agent": "codex"}))
        self.write("broken.json", "{not json")
        self.write("listed.json", json.dumps(["my-local-claude"]))
        self.write("labelled.json", json.dumps({"label": "Mine", "command": ["my-local-claude"], "agent": "claude"}))
        self.write("empty.json", json.dumps({"command": [], "agent": "claude"}))
        self.write("words.json", json.dumps({"command": "my-local-claude", "agent": "claude"}))
        self.write("bad name.json", json.dumps({"command": ["my-local-claude"], "agent": "claude"}))
        self.write("claude.json", json.dumps({"command": ["my-local-claude"], "agent": "claude"}))
        self.write("notes.txt", "launchers are fun")
        offered, skipped = read_launchers()
        self.assertEqual(offered, [Launcher("ok", ("my-local-claude",), "codex")])
        self.assertIn("isn't JSON", skipped["broken.json"])
        self.assertIn("must be an object", skipped["listed.json"])
        self.assertEqual(skipped["labelled.json"], "unknown key label: only command and agent")
        self.assertIn("command must be a list", skipped["empty.json"])
        self.assertIn("command must be a list", skipped["words.json"])
        self.assertIn("letters, digits", skipped["bad name.json"])
        self.assertIn("one of Henchline's own agents", skipped["claude.json"])
        self.assertEqual(skipped["notes.txt"], "not a .json file")

    def test_a_program_not_on_path_is_not_offered(self):
        self.write("gone.json", json.dumps({"command": ["no-such-program-here"], "agent": "claude"}))
        self.assertEqual(read_launchers(), ([], {"gone.json": "no-such-program-here isn't a program on PATH"}))

    def test_an_agent_henchline_doesnt_know_is_not_offered(self):
        self.write("hermes.json", json.dumps({"command": ["my-local-claude"], "agent": "hermes"}))
        offered, skipped = read_launchers()
        self.assertEqual(offered, [])
        self.assertEqual(skipped["hermes.json"], "agent must be one of claude, codex, cursor, grok")

    def test_no_folder_is_no_launchers(self):
        with mock.patch.object(launchers, "_FOLDER", self.folder / "missing"):
            self.assertEqual(read_launchers(), ([], {}))

    def test_the_listing_names_every_file(self):
        self.write("my-local.json", json.dumps({"command": ["my-local-claude"], "agent": "claude"}))
        self.write("gone.json", json.dumps({"command": ["no-such-program-here"], "agent": "claude"}))
        env = {**os.environ, "HOME": sandbox.HOME}
        folder = Path(sandbox.HOME) / ".config/henchline/launchers"
        folder.mkdir(parents=True, exist_ok=True)
        for path in self.folder.iterdir():
            (folder / path.name).write_text(path.read_text())
        self.addCleanup(lambda: [p.unlink() for p in folder.iterdir()])
        shown = subprocess.run([sys.executable, "-m", "voice.launchers"], cwd=sandbox.REPO, env=env,
                               capture_output=True, text=True, check=True).stdout
        self.assertIn("my-local.json: offered as my-local, starts claude with: my-local-claude", shown)
        self.assertIn("gone.json: not offered: no-such-program-here isn't a program on PATH", shown)


class Words(unittest.TestCase):
    """The words a chat's command line has: the launcher's command first, then the agent's own words."""

    def test_command_start_is_the_launchers_command_or_the_agents_program(self):
        self.assertEqual(tmux.command_start("claude", None), ["claude"])
        self.assertEqual(tmux.command_start("codex", None), ["codex"])
        self.assertEqual(tmux.command_start("claude", LOCAL), ["my-local-claude", "--quiet"])
        with self.assertRaises(ValueError):
            tmux.command_start("codex", LOCAL)  # a Claude launcher can't take Codex's words

    def test_a_new_chat_from_a_launcher_gets_the_agents_permission_words_and_no_model(self):
        with mock.patch.object(tmux, "_start_window", return_value=Tab()) as window:
            tmux.start("claude", Path.home(), launcher=LOCAL)
            tmux.start("claude", Path.home())
        (_, name, argv, launcher), kept = window.call_args_list[0].args, window.call_args_list[0].kwargs["kept"]
        self.assertEqual(argv, ["my-local-claude", "--quiet", "--permission-mode", "auto"])
        self.assertEqual((name, launcher, kept), (f"my-local:{Path.home().name}", LOCAL, True))
        self.assertFalse(window.call_args_list[1].kwargs["kept"])  # an agent's own window closes as before
        with self.assertRaises(ValueError):
            tmux.start("claude", Path.home(), "opus", launcher=LOCAL)

    def test_a_launcher_with_its_own_permission_words_gets_none_of_henchlines(self):
        own = Launcher("my-local", ("my-local-claude", "--permission-mode", "default"), "claude")
        with mock.patch.object(tmux, "_start_window", return_value=Tab()) as window:
            tmux.start("claude", Path.home(), launcher=own)
            tmux.start("claude", Path.home(), flags=["--permission-mode", "acceptEdits"], launcher=own)
        self.assertEqual([c.args[2] for c in window.call_args_list],
                         [["my-local-claude", "--permission-mode", "default"]] * 2)
        with mock.patch("voice.permissions.resume_flags", return_value=["--permission-mode", "auto"]), \
                mock.patch.object(tmux, "start_window", return_value=Tab()) as window:
            tmux.resume("claude", Path.home(), CHAT, own)
        self.assertEqual(window.call_args.args[2], ["my-local-claude", "--permission-mode", "default", "--resume", CHAT])

    def test_resume_goes_through_the_launcher(self):
        with mock.patch("voice.permissions.resume_flags", return_value=["--permission-mode", "default"]), \
                mock.patch.object(tmux, "start_window", return_value=Tab()) as window:
            tmux.resume("claude", Path.home(), CHAT, LOCAL)
            tmux.resume("claude", Path.home(), CHAT)
        with_launcher, own = window.call_args_list
        self.assertEqual(with_launcher.args[2],
                         ["my-local-claude", "--quiet", "--permission-mode", "default", "--resume", CHAT])
        self.assertEqual(with_launcher.args[3], LOCAL)
        self.assertEqual(own.args[2], ["claude", "--permission-mode", "default", "--resume", CHAT])
        self.assertIsNone(own.args[3])

    def test_a_launchers_window_carries_its_mark_and_others_drop_an_inherited_one(self):
        sent = []

        def fake_out(*args):  # a server runs, with a stale mark in its own environment
            if args[0] == "show-environment":
                return "HENCHLINE_LAUNCHER=stale\n"
            sent.append(args)
            return "%7"

        running = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(tmux, "tmux", lambda *a, **k: running), mock.patch.object(tmux, "out", fake_out), \
                mock.patch.object(tmux.shutil, "which", lambda p: f"/usr/bin/{p}"), \
                mock.patch.dict(os.environ, {"HOME": sandbox.HOME}, clear=True):  # no agent's marks of our own
            self.assertEqual(tmux.start_window(Path.home(), "my-local:x", ["my-local-claude"], LOCAL), Tab("tmux", "%7"))
            tmux.start_window(Path.home(), "claude:x", ["claude"])
            tmux._start_window(Path.home(), "my-local:x", ["my-local-claude"], LOCAL, kept=True)
        mine, plain, kept = sent[-3], sent[-2], sent[-1]
        # remain-on-exit in the same tmux command that makes the window: a launcher that dies at once is still read
        self.assertEqual(list(kept[-7:]), [";", "set-option", "-p", "-t", "henchline:{end}", "remain-on-exit", "on"])
        # made after the last window, so {end} is this one even with gaps in the window numbers
        self.assertEqual(list(kept[2:5]), ["-a", "-t", "henchline:{end}"])
        self.assertEqual(list(plain[2:4]), ["-t", "henchline:"])
        tail = list(mine[mine.index("#{pane_id}") + 1:])
        self.assertEqual(tail, ["/usr/bin/env", "-uHENCHLINE_LAUNCHER", "HENCHLINE_LAUNCHER=my-local",
                                "/usr/bin/my-local-claude"])
        self.assertEqual(list(plain[plain.index("#{pane_id}") + 1:]),
                         ["/usr/bin/env", "-uHENCHLINE_LAUNCHER", "/usr/bin/claude"])


class Failure(unittest.TestCase):
    """tmux.launcher_failure: why a launcher's agent isn't there, read off its kept pane."""

    def check(self, up: bool, dead: str, screen: str = "", there: bool = True) -> tuple[str, list]:
        sent = []

        def fake_out(*args):
            return dead if args[0] == "display-message" else screen
        with mock.patch.object(tmux, "out", fake_out), \
                mock.patch.object(tmux, "tmux", lambda *a, **k: sent.append(a)), \
                mock.patch.object(tmux, "end", lambda tab: sent.append(("kill",))), \
                mock.patch.object(tmux, "pane_there", lambda tab: there):
            return tmux.launcher_failure(Tab("tmux", "%5"), LOCAL, up), sent

    def test_up_is_fine_and_the_pane_closes_normally_again(self):
        self.assertEqual(self.check(True, "0"), ("", [("set-option", "-p", "-t", "%5", "remain-on-exit", "off")]))

    def test_dead_is_quoted_without_tmuxs_own_line_and_closed(self):
        note, sent = self.check(False, "1", "a\n\nb\nc\nd\n\nPane is dead (status 1, now)\n")
        self.assertEqual(note, "my-local exited before Claude came up: b / c / d")
        self.assertEqual(sent, [("kill",)])
        self.assertEqual(self.check(False, "1", "")[0], "my-local exited before Claude came up, saying nothing.")

    def test_gone_and_alive_without_the_agent(self):
        self.assertEqual(self.check(False, "", there=False)[0], "my-local exited before Claude came up.")
        note, sent = self.check(False, "0")
        self.assertEqual(note, "my-local started, but no Claude came up in it: does it exec claude?")
        self.assertEqual(sent, [("set-option", "-p", "-t", "%5", "remain-on-exit", "off")])


class Mark(unittest.TestCase):
    """HENCHLINE_LAUNCHER is read from the chat's own process once, and kept."""

    def setUp(self):
        env = {**os.environ, "HENCHLINE_LAUNCHER": "my-local"}
        self.marked = subprocess.Popen(["sleep", "30"], env=env)
        env.pop("HENCHLINE_LAUNCHER")
        self.plain = subprocess.Popen(["sleep", "30"], env=env)
        for process in (self.marked, self.plain):
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)

    def pin(self, speaker: Speaker, pid: int) -> bool:
        terminals = mock.Mock(**{"agent_pid.return_value": pid})
        with mock.patch("voice.desktop.current", return_value=mock.Mock(terminals=terminals)), \
                mock.patch("voice.agents.process", return_value=Process(pid, ["claude"])):
            return speaker.pin()

    def test_a_speaker_first_pinned_reads_the_mark_and_keeps_it(self):
        speaker = Speaker("claude-" + CHAT, "claude", "proj", Tab("tmux", "%3"))
        self.assertTrue(self.pin(speaker, self.marked.pid))
        self.assertEqual(speaker.launcher, "my-local")
        self.marked.kill()
        self.marked.wait()
        self.assertTrue(self.pin(speaker, self.plain.pid))  # resumed by hand without its mark: still the launcher's
        self.assertEqual(speaker.launcher, "my-local")

    def test_a_launchers_chat_is_named_after_it(self):
        self.assertEqual(Speaker("claude-x", "claude", "kite_designer", launcher="my-local").spoken(),
                         "my-local, in kite designer")
        self.assertEqual(Speaker("claude-x", "claude", "kite_designer").spoken(), "Claude, in kite designer")

    def test_load_and_save_keep_it(self):
        path = Path(tempfile.mkdtemp(dir=sandbox.HOME)) / "s.json"
        Speaker("claude-" + CHAT, "claude", "proj", Tab("tmux", "%3"), launcher="my-local").save(path)
        self.assertEqual(Speaker.load(path).launcher, "my-local")
        path.write_text(json.dumps({"session": "claude-" + CHAT, "agent": "claude"}))  # from before launchers
        self.assertEqual(Speaker.load(path).launcher, "")

    def test_discover_reads_it(self):
        tabs = [(Tab("tmux", "%3"), self.marked.pid), (Tab("tmux", "%4"), self.plain.pid)]
        with mock.patch.object(routing, "process", lambda pid: Process(pid, ["claude"])), \
                mock.patch("voice.resume.claude_record", return_value=None):
            found = routing.discover("claude", None, tabs, [])
        self.assertEqual([s.launcher for s in found], ["my-local", ""])


class Resuming(unittest.TestCase):
    """place(): a launcher's chat comes back through its launcher, or not at all."""

    def setUp(self):
        routing._RESUMING.mkdir(parents=True, exist_ok=True)
        for path in routing._RESUMING.glob("*"):
            path.unlink()
        self.speaker = Speaker("claude-" + CHAT, "claude", "proj", launcher="my-local")
        for patch in (mock.patch("voice.desktop.tmux.server_started", return_value=0.0),
                      mock.patch("voice.resume.newest_running", return_value=None),
                      mock.patch("voice.resume.folder_of", return_value=Path("/tmp/henchline-place")),
                      mock.patch.object(routing, "say"),
                      mock.patch.object(routing.Speaker, "save")):
            patch.start()
            self.addCleanup(patch.stop)

    def test_its_launcher_starts_it(self):
        with mock.patch.object(routing, "read_launchers", return_value=([LOCAL], {})), \
                mock.patch("voice.desktop.tmux.resume", return_value=Tab("tmux", "%9")) as resume, \
                mock.patch.object(routing.Speaker, "pin", return_value=True):
            self.assertEqual(routing.place(self.speaker), "")
        resume.assert_called_once_with("claude", Path("/tmp/henchline-place"), CHAT, LOCAL)

    def test_a_launcher_gone_or_changed_is_refused_never_the_agents_own(self):
        codex_now = Launcher("my-local", ("my-local-claude",), "codex")
        for offered in ([], [codex_now]):
            with mock.patch.object(routing, "read_launchers", return_value=(offered, {})), \
                    mock.patch("voice.desktop.tmux.resume") as resume:
                note = routing.place(self.speaker)
            resume.assert_not_called()
            self.assertEqual(note, "That chat ran on my-local, which isn't a launcher for Claude any more, "
                                   "so I didn't reopen it: resume it by hand.")


if __name__ == "__main__":
    unittest.main()
