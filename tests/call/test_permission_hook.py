"""call/hooks/permission.sh: the call Claude's permission prompt asks about, kept for the phone's card, run as Claude
Code runs it (the payload on stdin, the venv's python under HOME)."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from tests import sandbox
from voice.state import CLAUDE_PERMISSIONS

HOOK = sandbox.REPO / "call/hooks/permission.sh"
SESSION = "7f86caba-a2d9-417a-91f5-45adb577dd55"


def run(payload: str) -> subprocess.CompletedProcess:
    venv = Path(sandbox.HOME) / ".local/share/henchline/venv/bin"
    venv.mkdir(parents=True, exist_ok=True)
    if not (venv / "python3").exists():
        (venv / "python3").symlink_to(sys.executable)
    return subprocess.run([str(HOOK)], input=payload, capture_output=True, text=True, timeout=20,
                          env={**os.environ, "HOME": sandbox.HOME})


def asked(**more) -> str:  # the shape Claude Code 2.1.345 sends (measured), trimmed
    return json.dumps({"session_id": SESSION, "hook_event_name": "PermissionRequest", "tool_name": "Bash",
                       "tool_input": {"command": "mkdir -p d1", "description": "Make d1"},
                       "permission_suggestions": [{"type": "setMode", "mode": "acceptEdits"}], **more})


class Kept(unittest.TestCase):
    def setUp(self):
        (CLAUDE_PERMISSIONS / f"{SESSION}.json").unlink(missing_ok=True)

    def kept(self) -> dict | None:
        path = CLAUDE_PERMISSIONS / f"{SESSION}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def test_the_call_and_when_silently(self):
        done = run(asked())
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))  # decides nothing, says nothing
        kept = self.kept()
        self.assertEqual({k: kept[k] for k in ("tool_name", "tool_input", "agent_id", "agent_type")},
                         {"tool_name": "Bash", "tool_input": {"command": "mkdir -p d1", "description": "Make d1"},
                          "agent_id": "", "agent_type": ""})
        self.assertIsInstance(kept["at"], int)
        self.assertEqual(oct((CLAUDE_PERMISSIONS / f"{SESSION}.json").stat().st_mode & 0o777), "0o600")
        self.assertEqual(list(CLAUDE_PERMISSIONS.glob(".*")), [])  # the file aside was moved into place

    def test_a_helpers_call_names_the_helper(self):
        run(asked(tool_name="WebFetch", tool_input={"url": "https://example.com"}, agent_id="ace5",
                  agent_type="web-fetch"))
        self.assertEqual((self.kept()["agent_id"], self.kept()["agent_type"]), ("ace5", "web-fetch"))

    def test_anything_else_is_left_alone_and_never_fails(self):
        for payload in (asked(hook_event_name="PreToolUse"), asked(session_id="../x"), "{cut", ""):
            done = run(payload)
            self.assertEqual((done.returncode, done.stdout), (0, ""))
        self.assertIsNone(self.kept())


if __name__ == "__main__":
    unittest.main()
