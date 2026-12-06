"""voice/state.py: whole-or-nothing writes, private files, and the words a call may keep."""

import json
import os
import stat
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox  # noqa: F401  (first: a throwaway HOME)
from voice import state


class WriteJson(unittest.TestCase):
    def setUp(self):
        self.folder = Path(sandbox.HOME) / f"writes-{self._testMethodName}"
        self.folder.mkdir()

    def test_private_is_owner_only_and_leaves_no_temp_file(self):
        path = self.folder / "secret.json"
        state.write_json(path, {"a": 1}, private=True)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text()), {"a": 1})
        self.assertEqual([p.name for p in self.folder.iterdir()], ["secret.json"])

    def test_a_rewrite_replaces_it_whole(self):
        path = self.folder / "plain.json"
        state.write_json(path, {"a": 1})
        state.write_json(path, {"b": 2})
        self.assertEqual(json.loads(path.read_text()), {"b": 2})
        self.assertFalse(any(p.name.endswith(".tmp") for p in self.folder.iterdir()))


class SentWords(unittest.TestCase):
    def setUp(self):
        state.STATE.mkdir(parents=True, exist_ok=True)

    def test_words_only_during_a_call(self):
        state.Sent("claude", "call", session="claude-1", words="hello there").save()
        with mock.patch.object(state, "in_call", return_value=True):
            self.assertEqual(state.Sent.last().words, "hello there")
        with mock.patch.object(state, "in_call", return_value=False):
            self.assertEqual(state.Sent.last().words, "")
        self.assertEqual(stat.S_IMODE(os.stat(state.SENT).st_mode), 0o600)

    def test_newer_fields_are_ignored(self):
        state.SENT.write_text(json.dumps({"agent": "claude", "heard": "reply", "at": 1.0, "from_the_future": 1}))
        self.assertEqual(state.Sent.last().agent, "claude")


if __name__ == "__main__":
    unittest.main()


class LastLines(unittest.TestCase):
    """Hands-free / talkback lines kept for the phone's chat-list row."""

    def setUp(self):
        state.LAST_LINES.mkdir(parents=True, exist_ok=True)
        for path in state.LAST_LINES.glob("*.json"):
            path.unlink()

    def test_keeps_the_last_few_and_skips_the_switchboard(self):
        state.record_last("cursor-abc", "one", mine=True, agent="cursor")
        state.record_last("cursor-abc", "two", mine=False, agent="cursor")
        state.record_last("cursor-abc", "three", mine=True, agent="cursor")
        state.record_last("cursor-abc", "four", mine=False, agent="cursor")
        state.record_last("handsfree", "ignore me", mine=False, agent="handsfree")
        lines = state.recent_lines("cursor-abc")
        self.assertEqual([line.text for line in lines], ["two", "three", "four"])
        self.assertEqual(state.last_line("cursor-abc").text, "four")
        self.assertFalse(state.last_line("cursor-abc").mine)
        self.assertEqual(set(state.last_line("cursor-abc").to_json()), {"from", "text", "mine", "at"})
        self.assertIsNone(state.last_line("handsfree"))

    def test_an_expired_chats_lines_go_with_the_next_line_written(self):
        state.record_last("cursor-old", "long ago", mine=True, agent="cursor")
        kept, leftover = state.LAST_LINES / "cursor-old.json", state.LAST_LINES / "cursor-old.lock"
        leftover.touch()  # a per-chat lock file, as earlier versions left one
        expired = time.time() - state.SPEAKER_MEMORY - 60
        for path in (kept, leftover):
            os.utime(path, (expired, expired))
        state.record_last("cursor-abc", "now", mine=True, agent="cursor")
        self.assertFalse(kept.exists())
        self.assertFalse(leftover.exists())
        self.assertEqual(state.last_line("cursor-abc").text, "now")
        self.assertEqual(state.recent_lines("cursor-old"), [])


class FoundThenHeard(unittest.TestCase):
    """An agent started from a new chat is found running under one key, then speaks or texts under its own."""

    def setUp(self):
        state.SPEAKERS.mkdir(parents=True, exist_ok=True)
        for path in state.SPEAKERS.glob("*.json"):
            path.unlink()
        state.RENAMED.unlink(missing_ok=True)

    def test_the_found_record_goes_and_the_phone_is_told(self):
        tab = state.Tab("tmux", "%1")
        state.Speaker("claude-_home_me_sonar_rig", "claude", "sonar_rig", tab).save(state.SPEAKERS / "claude-_home_me_sonar_rig.json")
        heard = state.Speaker("claude-0c84", "claude", "sonar_rig", tab)
        heard.save(state.SPEAKERS / "claude-0c84.json")
        heard.replaces_found()
        self.assertEqual(sorted(p.stem for p in state.SPEAKERS.glob("*.json")), ["claude-0c84"])
        self.assertEqual(state.read_json(state.RENAMED), {"claude-_home_me_sonar_rig": "claude-0c84"})

    def test_a_chain_of_renames_points_at_the_newest(self):
        state.renamed("a", "b")
        state.renamed("b", "c")
        self.assertEqual(state.read_json(state.RENAMED), {"a": "c", "b": "c"})

    def test_a_new_session_in_that_tab_is_not_a_rename(self):
        tab = state.Tab("tmux", "%1")
        state.Speaker("claude-11111111-2222-3333-4444-555555555555", "claude", "x", tab).save(
            state.SPEAKERS / "claude-11111111-2222-3333-4444-555555555555.json")
        heard = state.Speaker("claude-0c84", "claude", "x", tab)
        heard.save(state.SPEAKERS / "claude-0c84.json")
        heard.replaces_found()
        self.assertEqual(state.read_json(state.RENAMED), {})  # the old record goes, its chat stays its own

    def test_a_found_key_in_use_again_is_no_longer_renamed(self):
        state.renamed("claude-_home_me_sonar_rig", "claude-0c84")
        state.Speaker("claude-_home_me_sonar_rig", "claude", "sonar_rig").save(
            state.SPEAKERS / "claude-_home_me_sonar_rig.json")
        self.assertEqual(state.read_json(state.RENAMED), {})

    def test_another_tab_stays(self):
        state.Speaker("claude-other", "claude", "x", state.Tab("tmux", "%2")).save(state.SPEAKERS / "claude-other.json")
        heard = state.Speaker("claude-0c84", "claude", "y", state.Tab("tmux", "%1"))
        heard.save(state.SPEAKERS / "claude-0c84.json")
        heard.replaces_found()
        self.assertTrue((state.SPEAKERS / "claude-other.json").exists())
        self.assertEqual(state.read_json(state.RENAMED), {})

    def test_a_cursor_window_placeholder_follows_the_composer_chat(self):
        # Discover names the window; the composer texts under its chat id. Same where: phone moves with it.
        state.Speaker("cursor-_robot_Workspace_", "cursor", "robot (Workspace)").save(
            state.SPEAKERS / "cursor-_robot_Workspace_.json")
        heard = state.Speaker("cursor-412a70d3-1045-4d95-93db-1c1ab77e8272", "cursor", "robot (Workspace)")
        heard.save(state.SPEAKERS / "cursor-412a70d3-1045-4d95-93db-1c1ab77e8272.json")
        heard.replaces_found()
        self.assertEqual(sorted(p.stem for p in state.SPEAKERS.glob("*.json")),
                         ["cursor-412a70d3-1045-4d95-93db-1c1ab77e8272"])
        self.assertEqual(state.read_json(state.RENAMED),
                         {"cursor-_robot_Workspace_": "cursor-412a70d3-1045-4d95-93db-1c1ab77e8272"})

    def test_a_cursor_window_placeholder_follows_when_the_bridge_ties_the_folder_to_that_window(self):
        # Where diverged (folder name vs multi-root window label): bridge says the chat lives in that window.
        state.Speaker("cursor-_robot_Workspace_", "cursor", "robot (Workspace)").save(
            state.SPEAKERS / "cursor-_robot_Workspace_.json")
        heard = state.Speaker("cursor-412a70d3-1045-4d95-93db-1c1ab77e8272", "cursor", "driver_pkg")
        heard.save(state.SPEAKERS / "cursor-412a70d3-1045-4d95-93db-1c1ab77e8272.json")
        with mock.patch("voice.desktop.cursor_bridge.workspace_of", return_value="robot (Workspace)"):
            heard.replaces_found()
        self.assertEqual(sorted(p.stem for p in state.SPEAKERS.glob("*.json")),
                         ["cursor-412a70d3-1045-4d95-93db-1c1ab77e8272"])
        self.assertEqual(state.read_json(state.RENAMED),
                         {"cursor-_robot_Workspace_": "cursor-412a70d3-1045-4d95-93db-1c1ab77e8272"})

    def test_another_composer_chat_in_the_same_window_stays(self):
        other = "cursor-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        state.Speaker(other, "cursor", "robot (Workspace)").save(state.SPEAKERS / f"{other}.json")
        heard = state.Speaker("cursor-412a70d3-1045-4d95-93db-1c1ab77e8272", "cursor", "robot (Workspace)")
        heard.save(state.SPEAKERS / "cursor-412a70d3-1045-4d95-93db-1c1ab77e8272.json")
        heard.replaces_found()
        self.assertTrue((state.SPEAKERS / f"{other}.json").exists())
        self.assertEqual(state.read_json(state.RENAMED), {})
