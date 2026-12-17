"""call/hooks/choices.sh: Claude's multiple-choice questions kept for the phone, run as Claude Code runs it (the
payload on stdin, the venv's python under HOME)."""

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from tests import sandbox
from voice.state import CLAUDE_CHOICES

HOOK = sandbox.REPO / "call/hooks/choices.sh"
SESSION = "7f86caba-a2d9-417a-91f5-45adb577dd55"


def run(payload: str) -> subprocess.CompletedProcess:
    venv = Path(sandbox.HOME) / ".local/share/henchline/venv/bin"
    venv.mkdir(parents=True, exist_ok=True)
    if not (venv / "python3").exists():
        (venv / "python3").symlink_to(sys.executable)
    return subprocess.run([str(HOOK)], input=payload, capture_output=True, text=True, timeout=20,
                          env={**os.environ, "HOME": sandbox.HOME})


class Kept(unittest.TestCase):
    def test_the_questions_privately_and_a_day_old_file_gone(self):
        CLAUDE_CHOICES.mkdir(parents=True, exist_ok=True)
        old = CLAUDE_CHOICES / "old.json"
        old.write_text("{}")
        os.utime(old, (time.time() - 3 * 86400,) * 2)
        done = run(json.dumps({"session_id": SESSION, "tool_name": "AskUserQuestion",
                               "tool_input": {"questions": [{"question": "Q?"}]}}))
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))
        kept = CLAUDE_CHOICES / f"{SESSION}.json"
        self.assertEqual(json.loads(kept.read_text())["questions"], [{"question": "Q?"}])
        self.assertEqual(oct(kept.stat().st_mode & 0o777), "0o600")  # never readable by others, not even briefly
        self.assertFalse(old.exists())


if __name__ == "__main__":
    unittest.main()
