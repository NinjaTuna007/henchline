"""call/hooks/claude_hooks.py: Henchline's Claude Code hooks added beside the user's own, and taken out again."""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox

spec = importlib.util.spec_from_file_location("claude_hooks", sandbox.REPO / "call/hooks/claude_hooks.py")
hooks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hooks)

THEIRS = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/their/own.sh"}]}]}


class AddAndRemove(unittest.TestCase):
    def run_it(self, settings: Path, how: str) -> dict:
        with mock.patch.object(hooks, "SETTINGS", settings), mock.patch.object(sys, "argv", ["x", how]):
            self.assertEqual(hooks.main(), 0)
        return json.loads(settings.read_text())

    def test_the_choices_hook_beside_the_users_own(self):
        settings = Path(tempfile.mkdtemp()) / "settings.json"
        settings.write_text(json.dumps({"hooks": THEIRS, "note": "— kept as written"}, ensure_ascii=False))
        added = self.run_it(settings, "add")
        self.assertEqual(added["hooks"]["PreToolUse"][1],
                         {"matcher": "AskUserQuestion",
                          "hooks": [{"type": "command", "command": hooks.CHOICES, "timeout": 5}]})
        self.assertEqual(added["hooks"]["PreToolUse"][0], THEIRS["PreToolUse"][0])
        self.assertIn("— kept as written", settings.read_text())
        self.assertEqual(self.run_it(settings, "add")["hooks"]["PreToolUse"], added["hooks"]["PreToolUse"])  # once
        self.assertEqual(self.run_it(settings, "remove")["hooks"], THEIRS)

    def test_the_permission_hook_for_every_tool(self):
        settings = Path(tempfile.mkdtemp()) / "settings.json"
        settings.write_text(json.dumps({"hooks": THEIRS}))
        added = self.run_it(settings, "add")
        self.assertEqual(added["hooks"]["PermissionRequest"],
                         [{"hooks": [{"type": "command", "command": hooks.PERMISSION, "timeout": 5}]}])  # no matcher
        self.assertEqual(self.run_it(settings, "add")["hooks"]["PermissionRequest"],
                         added["hooks"]["PermissionRequest"])  # once
        self.assertNotIn("PermissionRequest", self.run_it(settings, "remove")["hooks"])


if __name__ == "__main__":
    unittest.main()
