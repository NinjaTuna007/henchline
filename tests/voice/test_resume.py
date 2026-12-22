"""A chat is recognised by its id."""

import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox  # noqa: F401
from voice import resume
from voice.desktop import Tab


class Identity(unittest.TestCase):
    def test_a_session_key_is_the_chat_id(self):
        chat = "2ed6eebc-f2ce-43e5-8730-fc126b9f6794"
        self.assertEqual(resume.chat_id("cursor-" + chat), chat)
        self.assertEqual(resume.chat_id("claude-" + chat), chat)
        self.assertEqual(resume.chat_id("cursor-_henchline"), "")

    def test_the_environment_names_the_chat_and_its_terminal(self):
        chat = "2ed6eebc-f2ce-43e5-8730-fc126b9f6794"
        raw = b"\0".join([
            b"CURSOR_CONVERSATION_ID=" + chat.encode(),
            b"KONSOLE_DBUS_SERVICE=:1.110",
            b"KONSOLE_DBUS_SESSION=/Sessions/5",
            b"OTHER=1",
        ])
        self.assertTrue(resume.carries("cursor", chat, raw))
        self.assertFalse(resume.carries("claude", chat, raw))
        self.assertEqual(resume.tab_of(raw), Tab(":1.110", "/Sessions/5"))
        pane = b"TMUX_PANE=%12\0CURSOR_CONVERSATION_ID=" + chat.encode()
        self.assertEqual(resume.tab_of(pane), Tab("tmux", "%12"))

    def test_a_resume_on_the_command_line_is_that_chat(self):
        chat = "2ed6eebc-f2ce-43e5-8730-fc126b9f6794"
        command = b"\0".join([b"cursor-agent", b"--force", b"--resume", chat.encode()])
        self.assertTrue(resume.resumed(command, chat))
        self.assertTrue(resume.resumed(b"cursor-agent\0--resume=" + chat.encode(), chat))
        self.assertFalse(resume.resumed(command, "521b6ab2-0692-4903-aef2-de675cd6e972"))
        self.assertFalse(resume.resumed(b"cursor-agent\0--resume\0", chat))
        self.assertFalse(resume.resumed(b"--resume=" + chat.encode() + b"-extra", chat))


class InheritedTab(unittest.TestCase):
    """An agent in an editor's terminal carries the Konsole tab the editor was started from (2026-11-23)."""

    def test_a_tab_whose_agent_is_another_process_is_not_this_ones(self):
        import os
        from unittest import mock
        me = os.getpid()
        terms = mock.Mock()
        terms.agent_pid.return_value = me + 1  # another Claude is that tab's foreground
        agent = mock.Mock(agent="claude", is_editor=False)
        with mock.patch.object(resume, "_is_chat", side_effect=lambda a, c, pid, e, cmd: pid == me), \
                mock.patch.object(resume, "tab_of", return_value=Tab(":1.83", "/Sessions/1")), \
                mock.patch.object(resume, "_tmux_pane", return_value=Tab()), \
                mock.patch("voice.agents.process", return_value=agent), \
                mock.patch("voice.desktop.current", return_value=mock.Mock(terminals=terms)):
            self.assertEqual(resume.find_running("claude", "7f867b40-b715-4c23-92d6-66484e6c3381"), [(me, Tab())])
            terms.agent_pid.return_value = me
            self.assertEqual(resume.find_running("claude", "7f867b40-b715-4c23-92d6-66484e6c3381"),
                             [(me, Tab(":1.83", "/Sessions/1"))])


class NewestCopy(unittest.TestCase):
    """A chat opened again in another terminal runs twice with one id: the copy started last is the one followed."""

    CHAT = "7f867b40-b715-4c23-92d6-66484e6c3381"
    # Above the kernel's highest pid (2**22), so no real process is ever read in their place
    OLD, NEW, OTHER = 5_000_001, 5_000_002, 5_000_003

    def setUp(self):
        self.records = Path.home() / ".claude/sessions"
        self.records.mkdir(parents=True, exist_ok=True)
        for pid in (self.OLD, self.NEW, self.OTHER):
            (self.records / f"{pid}.json").write_text("{}")
            self.addCleanup((self.records / f"{pid}.json").unlink)

    def newest(self, tabs: dict[int, Tab]):
        """newest_running for CHAT, with OLD and NEW its copies (NEW started later), OTHER another chat, and each
        process in the terminal `tabs` gives it."""
        chats = {self.OLD: self.CHAT, self.NEW: self.CHAT, self.OTHER: "another"}
        born = {self.OLD: 100, self.NEW: 200, self.OTHER: 300}
        with mock.patch.object(resume, "claude_record", side_effect=chats.get), \
                mock.patch("voice.agents.started", side_effect=born.get), \
                mock.patch.object(resume, "terminal_of", side_effect=lambda pid, environ: tabs.get(pid, Tab())):
            return resume.newest_running("claude", self.CHAT)

    def test_the_copies_are_the_processes_whose_record_names_the_chat(self):
        chats = {self.OLD: self.CHAT, self.NEW: self.CHAT, self.OTHER: "another"}
        with mock.patch.object(resume, "claude_record", side_effect=chats.get), \
                mock.patch.object(resume, "terminal_of") as terminal:
            self.assertEqual(sorted(resume.copies_of("claude", self.CHAT)), [self.OLD, self.NEW])
        terminal.assert_not_called()

    def test_the_copy_started_last_wins(self):
        found = self.newest({self.OLD: Tab("tmux", "%1"), self.NEW: Tab("tmux", "%2"), self.OTHER: Tab("tmux", "%3")})
        self.assertEqual(found, (self.NEW, Tab("tmux", "%2"), 200, 2))

    def test_a_newer_copy_outside_any_terminal_leaves_the_older_one(self):
        self.assertEqual(self.newest({self.OLD: Tab("tmux", "%1")}), (self.OLD, Tab("tmux", "%1"), 100, 2))

    def test_with_no_copy_in_a_terminal_the_newest_has_no_tab(self):
        self.assertEqual(self.newest({self.OTHER: Tab("tmux", "%3")}), (self.NEW, Tab(), 200, 2))

    def test_a_copy_that_exited_meanwhile_is_not_counted(self):
        from_tabs = {self.OLD: Tab("tmux", "%1"), self.NEW: Tab("tmux", "%2")}
        with mock.patch.object(resume, "claude_record", side_effect={self.OLD: self.CHAT, self.NEW: self.CHAT}.get), \
                mock.patch("voice.agents.started", side_effect={self.OLD: 100, self.NEW: 0}.get), \
                mock.patch.object(resume, "terminal_of", side_effect=lambda pid, environ: from_tabs[pid]):
            self.assertEqual(resume.newest_running("claude", self.CHAT), (self.OLD, Tab("tmux", "%1"), 100, 1))


class KonsoleTitle(unittest.TestCase):
    """The tab found by its "<folder> : claude" title must run the calling agent itself."""

    def caller_tab(self, tab_agent: int, daemon: bool = False, records: dict[int, dict] | None = None):
        """tab_agent: the pid in the titled tab's foreground. daemon: the caller runs in Claude's background
        daemon. records: Claude's own record of each pid."""
        import os
        from pathlib import Path
        from unittest import mock
        from voice.desktop import kde_x11
        me = mock.Mock(pid=4242, is_editor=False, folder=Path("/home/u/henchline/call"))

        def qdbus(*args):
            if args[-1:] == ("foregroundProcessId",):
                return "999"  # the tab named in the environment runs something else
            if args[-2:] == ("title", "1"):
                return "henchline : claude" if args[1] == "/Sessions/3" else "zsh"
            if len(args) == 1:
                return "/Sessions/1\n/Sessions/3"
            return ""
        with mock.patch.dict(os.environ, {"KONSOLE_DBUS_SERVICE": ":1.83", "KONSOLE_DBUS_SESSION": "/Sessions/1"}), \
                mock.patch.object(kde_x11, "nearest_agent", return_value=me), \
                mock.patch.object(kde_x11, "ancestors", return_value=[me]), \
                mock.patch.object(kde_x11, "cmdline_has", return_value=daemon), \
                mock.patch.object(kde_x11, "qdbus", side_effect=qdbus), \
                mock.patch.object(kde_x11.resume, "claude_session", side_effect=(records or {}).get), \
                mock.patch.object(kde_x11.Konsole, "agent_pid", return_value=tab_agent):
            return kde_x11.Konsole.__new__(kde_x11.Konsole).tab_of_caller()

    def test_a_title_match_running_another_claude_is_not_the_callers(self):
        self.assertEqual(self.caller_tab(tab_agent=15211), Tab())

    def test_a_title_match_running_the_caller_is_its_tab(self):
        self.assertEqual(self.caller_tab(tab_agent=4242), Tab(":1.83", "/Sessions/3"))

    def test_a_background_conversation_is_typed_to_through_the_tab_that_has_it_parked(self):
        # the phone's replies to a background conversation reach it through this tab (2.1.345)
        records = {4242: {"sessionId": "1f3c2a90-4b7e-4d1a-9c55-0e8d7b6a2f41", "jobId": "1f3c2a90"},
                   15211: {"sessionId": "8a4e7c12-d93b-4f60-b2a8-5c1e9f0d3b77", "parkedJobId": "1f3c2a90"}}
        self.assertEqual(self.caller_tab(tab_agent=15211, daemon=True, records=records), Tab(":1.83", "/Sessions/3"))

    def test_a_background_conversation_does_not_take_another_chats_tab_in_its_folder(self):
        records = {4242: {"sessionId": "1f3c2a90-4b7e-4d1a-9c55-0e8d7b6a2f41", "jobId": "1f3c2a90"},
                   15211: {"sessionId": "8a4e7c12-d93b-4f60-b2a8-5c1e9f0d3b77"}}
        self.assertEqual(self.caller_tab(tab_agent=15211, daemon=True, records=records), Tab())


class ClaudeRecord(unittest.TestCase):
    """A Claude chat picked with /resume is named only by Claude's own record of the process."""
    CHAT = "13388111-493f-41d1-9791-11259dab5a68"
    OTHER = "edb146cd-f9c9-463a-94e7-19c6818a1bed"

    def setUp(self):
        import json
        import os
        from pathlib import Path
        self.pid = os.getpid()
        self.started = Path(f"/proc/{self.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        folder = Path.home() / ".claude/sessions"
        folder.mkdir(parents=True, exist_ok=True)
        self.record = folder / f"{self.pid}.json"
        self.write = lambda **kw: self.record.write_text(json.dumps(
            {"pid": self.pid, "sessionId": self.CHAT, "procStart": self.started, **kw}))
        self.addCleanup(lambda: self.record.unlink(missing_ok=True))

    def test_the_record_names_the_chat_the_process_is_on(self):
        self.write()
        self.assertEqual(resume.claude_record(self.pid), self.CHAT)
        env = b"CLAUDE_CODE_SESSION_ID=" + self.OTHER.encode()  # the chat it started with, before /resume
        self.assertTrue(resume._is_chat("claude", self.CHAT, self.pid, env, b"claude"))
        self.assertFalse(resume._is_chat("claude", self.OTHER, self.pid, env, b"claude"))

    def test_a_record_left_by_an_earlier_process_with_this_pid_is_not_it(self):
        self.write(procStart="1")
        self.assertIsNone(resume.claude_record(self.pid))
        env = b"CLAUDE_CODE_SESSION_ID=" + self.OTHER.encode()
        self.assertFalse(resume._is_chat("claude", self.CHAT, self.pid, env, b"claude"))
        resumed = b"claude\0--resume\0" + self.OTHER.encode()
        self.assertTrue(resume._is_chat("claude", self.OTHER, self.pid, env, resumed))

    def test_a_permission_prompt_is_read_from_the_record_until_it_is_answered(self):
        self.write(status="waiting", waitingFor="permission prompt")
        self.assertEqual(resume.claude_waiting(self.pid), "permission prompt")
        self.write(status="busy")  # answered yes: the tool runs
        self.assertEqual(resume.claude_waiting(self.pid), "")
        self.write(status="waiting")  # another dialog, unnamed
        self.assertEqual(resume.claude_waiting(self.pid), "dialog open")
        self.write(status="waiting", waitingFor="permission prompt", procStart="1")  # an earlier process's record
        self.assertEqual(resume.claude_waiting(self.pid), "")

    def test_a_record_as_claude_writes_it(self):
        # Copied from a Claude Code 2.1.326 process at a permission prompt (2026-11-28), its pid and start ours
        self.write(cwd="/home/u/p", startedAt=1795896725718, version="2.1.326", peerProtocol=1,
                   peerFeatures=["notify_idle"], kind="interactive", entrypoint="cli", pidDomain="linux:x:pid:[1]",
                   asksForConvertedSkills=False, tmux="p:@0.%0", messagingSocketPath="/run/user/1000/cc-socks/1.sock",
                   name="perm-a5", nameSource="derived", nameSince=1795896725718, status="waiting",
                   updatedAt=1795897196079, statusUpdatedAt=1795897196079, waitingFor="permission prompt")
        self.assertEqual(resume.claude_waiting(self.pid), "permission prompt")
        self.assertEqual(resume.claude_record(self.pid), self.CHAT)

    def test_without_a_record_only_the_command_line_names_it(self):
        self.assertIsNone(resume.claude_record(self.pid))
        command = b"claude\0--resume\0" + self.CHAT.encode()
        self.assertTrue(resume._is_chat("claude", self.CHAT, self.pid, b"", command))
        self.assertFalse(resume._is_chat("claude", self.CHAT, self.pid, b"", b"claude"))

    def test_an_inherited_environment_without_a_record_is_not_this_chat(self):
        inherited = b"CLAUDE_CODE_SESSION_ID=" + self.CHAT.encode()  # the chat that opened the editor
        self.assertFalse(resume._is_chat("claude", self.CHAT, self.pid, inherited, b"claude"))


if __name__ == "__main__":
    unittest.main()
