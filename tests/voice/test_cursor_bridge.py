import unittest

from voice.desktop import cursor_bridge


class ProjectNames(unittest.TestCase):
    """Cursor's project folder names, as seen under ~/.cursor/projects (2026-11-16): a change in its scheme must
    show up as a refused delivery, so these pin the assumption."""

    def test_dashed_path(self):
        self.assertEqual(cursor_bridge.project_of("/home/me/ws/src/robot"),
                         "home-me-ws-src-robot")

    def test_dots_and_doubled_separators(self):
        self.assertEqual(cursor_bridge.project_of("//home/u/my.project__x/"), "home-u-my-project-x")

    def test_chat_of(self):
        chat = "1e6e96a3-90f8-476a-9fe9-d2be71fc2053"
        self.assertEqual(cursor_bridge.chat_of("cursor-" + chat), chat)
        self.assertEqual(cursor_bridge.chat_of("cursor-_robotproj"), "")


class AgentWhere(unittest.TestCase):
    """Editor chats without CURSOR_WORKSPACE_LABEL still name the window, so placeholders can fold."""

    def test_bridge_workspace_when_the_label_is_missing(self):
        import os
        from pathlib import Path
        from unittest.mock import patch
        from voice import agents
        chat = "412a70d3-1045-4d95-93db-1c1ab77e8272"
        env = {"CURSOR_CONVERSATION_ID": chat}
        with patch.dict(os.environ, env, clear=False), \
                patch.object(agents, "in_cursor_sandbox", return_value=True), \
                patch.object(cursor_bridge, "workspace_of", return_value="robot (Workspace)"), \
                patch.object(agents, "agent_folder", return_value=Path("/x/driver_pkg")):
            os.environ.pop("CURSOR_WORKSPACE_LABEL", None)
            self.assertEqual(agents.agent_where(), "robot (Workspace)")


class DeadWindow(unittest.TestCase):
    def test_a_dead_note_is_not_a_second_window(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        folder = Path(tempfile.mkdtemp())
        (folder / "1.json").write_text('{"pid": 5, "folders": ["/home/me/ws/src/robot"]}')
        (folder / "2.json").write_text('{"pid": 9, "folders": ["/home/me/ws/src/robot"]}')
        (folder / "2.sock").write_bytes(b"")
        with patch.object(cursor_bridge, "DIR", folder), patch.object(cursor_bridge, "pid_alive", lambda pid: pid == 5):
            found = cursor_bridge.windows_of("home-me-ws-src-robot")
        self.assertEqual([note.name for note, _ in found], ["1.json"])
        self.assertFalse((folder / "2.json").exists())
        self.assertFalse((folder / "2.sock").exists())



class Answers(unittest.TestCase):
    """The bridge's answer comes back with the call, as a reason code can branch on (server.py's stop)."""

    def test_the_bridges_words_become_a_reason(self):
        from voice.delivery import Refusal
        self.assertIs(Refusal.from_bridge("not working"), Refusal.NOT_WORKING)
        self.assertIs(Refusal.from_bridge("another chat is selected"), Refusal.OTHER_CHAT_SELECTED)
        self.assertIs(Refusal.from_bridge("something new"), Refusal.BRIDGE_SAID)
        self.assertIs(Refusal.from_bridge(""), Refusal.NO_ANSWER)

    def test_a_chat_no_window_has_is_refused_with_why(self):
        from unittest import mock
        from voice.delivery import Refusal
        chat = "12345678-1234-1234-1234-123456789abc"
        with mock.patch.object(cursor_bridge, "owner_of", return_value="proj"), \
                mock.patch.object(cursor_bridge, "windows_of", return_value=[]):
            got = cursor_bridge.ask_window(chat, {"open": chat})
        self.assertFalse(got)
        self.assertIs(got.refusal, Refusal.NO_WINDOW)
        with mock.patch.object(cursor_bridge, "owner_of", return_value=""):
            self.assertIs(cursor_bridge.ask_window(chat, {"open": chat}).refusal, Refusal.UNKNOWN_CHAT)

    def test_a_stop_on_a_chat_that_just_finished_says_so(self):
        from unittest import mock
        from voice.delivery import Delivery, Refusal
        chat = "12345678-1234-1234-1234-123456789abc"
        cdp = cursor_bridge.cursor_cdp
        with mock.patch.object(cursor_bridge, "workspace_of", return_value="ws"), \
                mock.patch.object(cdp, "available", return_value=True), \
                mock.patch.object(cdp, "focus_chat", return_value=True), \
                mock.patch.object(cdp, "chat_status", return_value="idle"), \
                mock.patch.object(cursor_bridge, "ask_window", return_value=Delivery.done()) as asked:
            got = cursor_bridge.ask_selected(chat, {"stop": chat})
        self.assertIs(got.refusal, Refusal.NOT_WORKING)
        asked.assert_called_once()  # opened, never stopped

    def test_without_the_port_the_accessibility_bus_proves_the_selected_chat(self):
        from unittest import mock
        from voice.delivery import Delivery, Refusal
        chat = "12345678-1234-1234-1234-123456789abc"
        cdp, a11y = cursor_bridge.cursor_cdp, cursor_bridge.cursor_a11y
        for working, refusal in ((False, Refusal.NOT_WORKING), (True, None)):
            with mock.patch.object(cursor_bridge, "workspace_of", return_value="ws"), \
                    mock.patch.object(cdp, "available", return_value=False), \
                    mock.patch.object(a11y, "available", return_value=True), \
                    mock.patch.object(a11y, "focused_generating", return_value=working), \
                    mock.patch.object(cursor_bridge, "ask_window", return_value=Delivery.done()) as asked:
                got = cursor_bridge.ask_selected(chat, {"stop": chat})
                a11y.focused_generating.assert_called_once_with("ws", chat)  # it has the bridge focus that chat
            self.assertIs(got.refusal, refusal)
            self.assertEqual(asked.call_args_list[-1] == mock.call(chat, {"stop": chat, "focused": True}), working)

    def test_focus_that_cant_be_seen_falls_back_to_the_bridges_own_rule(self):
        from unittest import mock
        from voice.delivery import Delivery
        chat = "12345678-1234-1234-1234-123456789abc"
        cdp, a11y = cursor_bridge.cursor_cdp, cursor_bridge.cursor_a11y
        with mock.patch.object(cursor_bridge, "workspace_of", return_value="ws"), \
                mock.patch.object(cdp, "available", return_value=False), \
                mock.patch.object(a11y, "available", return_value=True), \
                mock.patch.object(a11y, "focused_generating", return_value=None), \
                mock.patch.object(cursor_bridge, "ask_window", return_value=Delivery.done()) as asked:
            cursor_bridge.ask_selected(chat, {"stop": chat})
        self.assertEqual(asked.call_args_list[-1], mock.call(chat, {"stop": chat}))  # not {"focused"}

    def test_the_keyless_route_is_the_port_when_it_answers_else_the_accessibility_bus(self):
        from unittest import mock
        cdp, a11y = cursor_bridge.cursor_cdp, cursor_bridge.cursor_a11y
        for port, bus, route in ((True, True, cdp), (False, True, a11y), (False, False, None)):
            with mock.patch.object(cdp, "available", return_value=port), \
                    mock.patch.object(a11y, "available", return_value=bus):
                self.assertIs(cursor_bridge.keyless_route("ws"), route)

    def test_a_rename_goes_by_the_route_that_can_see_cursors_name_box(self):
        from unittest import mock
        chat = "12345678-1234-1234-1234-123456789abc"
        cdp, a11y = cursor_bridge.cursor_cdp, cursor_bridge.cursor_a11y
        for port, bus, why in ((True, True, ""), (False, True, ""), (False, False, "can't see Cursor's name box")):
            with mock.patch.object(cursor_bridge, "all_chats", return_value=[{"chat": chat}]), \
                    mock.patch.object(cursor_bridge, "workspace_of", return_value="ws"), \
                    mock.patch.object(cdp, "available", return_value=port), \
                    mock.patch.object(a11y, "available", return_value=bus), \
                    mock.patch.object(cdp, "rename", return_value="") as by_port, \
                    mock.patch.object(a11y, "rename", return_value="") as by_bus, \
                    mock.patch.dict(cursor_bridge._titles, clear=True):
                self.assertIn(why, cursor_bridge.rename(chat, " new   name "))
                self.assertEqual((by_port.called, by_bus.called), (port, bus and not port))
                if bus and not port:
                    by_bus.assert_called_once_with("ws", chat, "new name")
                # Shown at once under the new name (Cursor's store has it later), and only when it was renamed
                self.assertEqual(chat in cursor_bridge._titles, not why)


if __name__ == "__main__":
    unittest.main()
