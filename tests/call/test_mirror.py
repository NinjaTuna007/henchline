"""call/hooks/mirror.py: what may reach the phone from the terminal."""

import json
import unittest
from pathlib import Path

from tests import sandbox  # noqa: F401  (first: a throwaway HOME)
import mirror


class Secrets(unittest.TestCase):
    def test_hidden_before_the_phone(self):  # its shapes: tests/voice/test_secret_shapes.py
        self.assertEqual(mirror.hidden("my token=abc123xyz ok"), "my token=[hidden] ok")


class Reply(unittest.TestCase):
    def test_the_written_reply_since_the_last_prompt(self):
        lines = [
            {"type": "user", "message": {"content": "first prompt"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "old answer"}]}},
            {"type": "user", "message": {"content": [{"type": "text", "text": "second prompt"}]}},
            {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hm"},
                                                          {"type": "tool_use", "name": "Bash"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "output"}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Part one."}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Part two."}]}},
        ]
        path = Path(sandbox.HOME) / "transcript.jsonl"
        path.write_text("\n".join(json.dumps(line) for line in lines))
        self.assertEqual(mirror.reply(path), "Part one.\n\nPart two.")


if __name__ == "__main__":
    unittest.main()
