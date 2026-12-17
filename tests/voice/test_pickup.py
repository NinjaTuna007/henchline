"""voice/pickup.py: whether an agent has taken in a message the phone sent (two ticks)."""

import json
import tempfile
import time
import unittest
from pathlib import Path

from tests import sandbox  # noqa: F401  (first: a throwaway HOME)
from voice import pickup
from voice.state import CLAUDE_PERMISSIONS


def stamp(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


class ClaudeLastTool(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.log = self.home / ".claude/projects/-x/abc.jsonl"
        self.log.parent.mkdir(parents=True)

    def write(self, *entries):
        self.log.write_text("".join(json.dumps(e) + "\n" for e in entries))

    @staticmethod
    def use(ident, name, given):
        return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": ident, "name": name,
                                                              "input": given}]}}

    @staticmethod
    def result(ident):
        return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": ident}]}}

    def test_the_oldest_call_of_the_turn_still_without_a_result(self):
        prompt = {"type": "user", "message": {"content": "go"}}
        self.write(prompt, self.use("a", "Read", {"file_path": "/home/u/secret/a.md"}), self.result("a"),
                   self.use("b", "Edit", {"file_path": "/home/u/secret/routing.py"}),
                   self.use("c", "Bash", {"command": "rm -rf x", "description": "Run  tests"}))
        self.assertEqual(pickup.claude_last_tool("abc", self.home), "editing routing.py")  # no folders
        self.write(prompt, self.use("c", "Bash", {"command": "rm -rf x"}))
        self.assertEqual(pickup.claude_last_tool("abc", self.home), "running a command")  # never the command
        self.write(self.use("old", "Bash", {"description": "Old"}), prompt)  # an earlier turn's call
        self.assertEqual(pickup.claude_last_tool("abc", self.home), "")
        self.assertEqual(pickup.claude_last_tool("nope", self.home), "")


class ToolAsked(unittest.TestCase):
    def asked(self, name, **given):
        return pickup.tool_asked({"type": "tool_use", "name": name, "input": given})

    def test_a_command_in_full_with_its_secrets_hidden(self):
        command = "export GH=ghp_abcdefghijklmnopqrstuvwxyz0123\ncurl -d token=s3cr3t https://x.org\nls"
        self.assertEqual(self.asked("Bash", command=command, description="Upload"),
                         "export GH=[hidden]\ncurl -d token=[hidden] https://x.org\nls")
        self.assertEqual(self.asked("PowerShell", command="Remove-Item x"), "Remove-Item x")

    def test_files_by_their_whole_path_and_how_much_changes(self):
        home = Path.home()
        self.assertEqual(self.asked("Edit", file_path=f"{home}/p/a.py", old_string="a\nb\nc",
                                    new_string="1\n2\n3\n4\n5"), "~/p/a.py: 3 lines -> 5 lines")
        self.assertEqual(self.asked("MultiEdit", file_path="/etc/x.conf", edits=[{}, {}]),
                         "/etc/x.conf: 2 edits")
        self.assertEqual(self.asked("MultiEdit", file_path="/etc/x.conf", edits=[{}]), "/etc/x.conf: 1 edit")
        there = home / "there.txt"
        there.write_text("old")
        self.assertEqual(self.asked("Write", file_path=str(there), content="a\nb"),
                         "~/there.txt: replaces file, 2 lines")
        self.assertEqual(self.asked("Write", file_path=f"{home}/new.txt", content="a"),
                         "~/new.txt: new file, 1 line")
        self.assertEqual(self.asked("NotebookEdit", notebook_path=f"{home}/n.ipynb", cell_id="c3", edit_mode="insert",
                                    new_source="x"), "~/n.ipynb: cell c3, insert")
        self.assertEqual(self.asked("NotebookEdit", notebook_path="/tmp/n.ipynb", cell_number=0),
                         "/tmp/n.ipynb: cell 0, replace")  # the first cell, not a new one
        self.assertEqual(self.asked("NotebookEdit", notebook_path="/tmp/n.ipynb", edit_mode="insert"),
                         "/tmp/n.ipynb: cell new, insert")
        self.assertEqual(self.asked("Edit", file_path=f"{home}x/a.py", old_string="", new_string="a"),
                         f"{home}x/a.py: 0 lines -> 1 line")  # only the home folder itself becomes ~

    def test_a_helpers_call_is_not_worded(self):  # its own calls, the ones it asks about, aren't in this log
        self.assertEqual(self.asked("Agent", prompt="x", description="Look"), "")
        self.assertEqual(self.asked("Task", prompt="x"), "")

    def test_what_the_prompt_shows_of_a_call(self):
        shown = pickup.tool_shown
        self.assertEqual(shown({"name": "Bash", "input": {"command": "\n  mkdir -p out && cd out\nls -la"}}),
                         "mkdir -p out && cd out")
        self.assertEqual(shown({"name": "Write", "input": {"file_path": "/tmp/a/hello.txt"}}), "hello.txt")
        self.assertEqual(shown({"name": "NotebookEdit", "input": {"notebook_path": "/tmp/n.ipynb"}}), "n.ipynb")
        self.assertEqual(shown({"name": "WebFetch", "input": {"url": "https://Example.com/a?b=1"}}), "example.com")
        self.assertEqual(shown({"name": "WebFetch", "input": {"url": "not a url"}}), "")
        self.assertEqual(shown({"name": "WebSearch", "input": {"query": "x"}}), "")
        self.assertEqual(shown({"name": "Bash", "input": "not an object"}), "")

    def test_what_the_agent_said_a_command_does(self):
        self.assertEqual(pickup.tool_said({"name": "Bash", "input": {"command": "x", "description": "Run\n  tests"}}),
                         "Run tests")
        self.assertEqual(pickup.tool_said({"name": "Bash", "input": {"description": "use token=abc"}}),
                         "use token=[hidden]")
        self.assertEqual(pickup.tool_said({"name": "Bash", "input": {"command": "ls"}}), "")
        self.assertEqual(pickup.tool_said({"name": "Edit", "input": {"description": "x"}}), "")

    def test_the_web_and_other_tools(self):
        self.assertEqual(self.asked("WebFetch", url="https://bob:pw@x.org/a", prompt="sum"),
                         "https://bob:[hidden]@x.org/a")
        self.assertEqual(self.asked("WebSearch", query="weather"), "weather")
        self.assertEqual(self.asked("mcp__db__query", sql="select 1", api_key="k1"),
                         '{"sql":"select 1","api_key":[hidden]}')


class ClaudeHookedCall(unittest.TestCase):
    def keep(self, session, **kept):
        CLAUDE_PERMISSIONS.mkdir(parents=True, exist_ok=True)
        (CLAUDE_PERMISSIONS / f"{session}.json").write_text(json.dumps(kept))

    def test_the_call_its_hook_kept_for_this_prompt(self):
        self.keep("s1", tool_name="Bash", tool_input={"command": "ls"}, agent_id="", agent_type="", at=10_000)
        self.assertEqual(pickup.claude_hooked_call("s1", 10_500),  # the hook runs a moment before the record changes
                         {"name": "Bash", "input": {"command": "ls"}, "agent_id": "", "agent_type": ""})
        self.assertIsNone(pickup.claude_hooked_call("s1", 10_000 + pickup._HOOK_LEAD_MS + 1))  # an earlier prompt's
        self.assertIsNotNone(pickup.claude_hooked_call("s1", 0))  # a later write is taken: the screen check judges it
        self.assertIsNone(pickup.claude_hooked_call("nope", 0))

    def test_a_helpers_and_odd_records(self):
        self.keep("s2", tool_name="WebFetch", tool_input={"url": "https://x.org"}, agent_id="a1",
                  agent_type="web-fetch", at=5)
        self.assertEqual(pickup.claude_hooked_call("s2", 0)["agent_type"], "web-fetch")
        self.keep("s3", tool_name="Bash", tool_input="not an object", at=5)
        self.assertEqual(pickup.claude_hooked_call("s3", 0)["input"], {})
        self.keep("s4", tool_name="Bash", at="soon")
        self.assertIsNone(pickup.claude_hooked_call("s4", 0))
        (CLAUDE_PERMISSIONS / "s5.json").write_text("{cut")
        self.assertIsNone(pickup.claude_hooked_call("s5", 0))


class ClaudeTook(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.log = self.home / ".claude/projects/-x/abc.jsonl"
        self.log.parent.mkdir(parents=True)
        self.now = time.time()

    def write(self, *entries):
        self.log.write_text("".join(json.dumps(e) + "\n" for e in entries))

    def took(self, words):
        return pickup.claude_took("abc", pickup.key(words), self.now - 10, self.home)

    def test_waiting_in_the_queue_is_not_taken(self):
        self.write({"type": "queue-operation", "operation": "enqueue", "timestamp": stamp(self.now),
                    "content": "[phone · text] Check the logs please, then tell me"})
        self.assertFalse(self.took("Check the logs please, then tell me"))

    def test_handed_in_mid_turn_is_taken(self):
        self.write({"type": "attachment", "timestamp": stamp(self.now),
                    "attachment": {"type": "queued_command", "prompt": "[phone · text] Check the logs, please!"}})
        self.assertTrue(self.took("check the logs please"))

    def test_a_turn_of_its_own_is_taken(self):
        self.write({"type": "user", "timestamp": stamp(self.now),
                    "message": {"content": [{"type": "text", "text": "[hands-free · call] Check the logs please"}]}})
        self.assertTrue(self.took("Check the logs please"))

    def test_an_older_same_message_does_not_count(self):
        self.write({"type": "user", "timestamp": stamp(self.now - 600), "message": {"content": "Check the logs please"}})
        self.assertFalse(self.took("Check the logs please"))


class Words(unittest.TestCase):
    def test_whole_words_only(self):
        self.assertFalse(pickup.says("[phone · text] look at that", pickup.key("ok")))
        self.assertTrue(pickup.says("[phone · text] ok", pickup.key("Ok!")))

    def test_nothing_to_know_it_by(self):
        self.assertIsNone(pickup.took("claude", "claude-x", "👍"))


class Others(unittest.TestCase):
    def test_cursor_cannot_say(self):
        self.assertIsNone(pickup.took("cursor", "cursor-x", "hello"))


if __name__ == "__main__":
    unittest.main()
