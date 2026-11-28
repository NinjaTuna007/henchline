"""voice/pickup.py: whether an agent has taken in a message the phone sent (two ticks)."""

import json
import tempfile
import time
import unittest
from pathlib import Path

from tests import sandbox  # noqa: F401  (first: a throwaway HOME)
from voice import pickup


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
