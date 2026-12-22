"""handsfree/core/routing.py: what a transcribed turn asks for, before any agent sees it."""

import os
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox  # first: a throwaway HOME
import choices
import routing
from routing import Meaning
from voice.desktop import Tab
from voice.state import write_json

assert sandbox.HOME  # imported for its effect


class Switching(unittest.TestCase):
    def test_the_fixed_phrases(self):
        self.assertEqual(routing.switch_request("Switch me to Cursor"), ("cursor", None, False))
        self.assertEqual(routing.switch_request("just switch me to Cursor in pc diagnostics"),
                         ("cursor", "pc diagnostics", False))
        self.assertEqual(routing.switch_request("send that to Codex"), ("codex", None, True))
        self.assertEqual(routing.switch_request("Scratch that, hand this to Claude")[0], "claude")
        self.assertEqual(routing.switch_request("Yeah, I'm here now. Please switch me to Cursor.")[0], "cursor")

    def test_messages_that_merely_mention_an_agent_are_messages(self):
        self.assertIsNone(routing.switch_request("don't switch me to Claude"))
        self.assertIsNone(routing.switch_request("I wonder whether Cursor would handle this better than Claude"))
        long_lead = "This is a long message about the parser and the tests and the build. Switch me to Cursor."
        self.assertIsNone(routing.switch_request(long_lead))


class HangingUp(unittest.TestCase):
    def test_short_requests_only(self):
        self.assertTrue(routing.hangup_request("hang up"))
        self.assertTrue(routing.hangup_request("Okay, hang up now"))
        self.assertTrue(routing.hangup_request("I'm in, hang up"))
        self.assertFalse(routing.hangup_request("how do I hang up?"))
        self.assertFalse(routing.hangup_request("don't hang up"))

    def test_only_on_a_call(self):
        with mock.patch.object(routing, "in_call", return_value=True):
            self.assertEqual(routing.meaning("hang up"), Meaning.HANGUP)
        with mock.patch.object(routing, "in_call", return_value=False):
            self.assertEqual(routing.meaning("hang up"), Meaning.MESSAGE)


class Meanings(unittest.TestCase):
    def test_each_kind(self):
        self.assertEqual(routing.meaning("give me a minute"), Meaning.TIME)
        self.assertEqual(routing.meaning("who am I talking to?"), Meaning.ROUTING)
        self.assertEqual(routing.meaning("hands-free off"), Meaning.OFF)
        self.assertEqual(routing.meaning("never mind"), Meaning.CANCEL)
        self.assertEqual(routing.meaning("um"), Meaning.NOTHING)
        self.assertEqual(routing.meaning("   "), Meaning.NOTHING)
        self.assertEqual(routing.meaning("run the tests again please"), Meaning.MESSAGE)
        self.assertEqual(routing.meaning("yes"), Meaning.MESSAGE)


class OnACall(unittest.TestCase):
    """The first words an agent gets in a call carry how to be on a call, once per call."""

    def test_once_per_call_and_only_on_a_call(self):
        speaker = routing.Speaker("claude-1234", "claude", "x")
        with mock.patch.object(routing, "in_call", return_value=True):
            self.assertIn("stay responsive", routing.on_a_call(speaker, routing.Heard.CALL))
            self.assertEqual(routing.on_a_call(speaker, routing.Heard.TEXTED), "")  # a text isn't the call
            routing.told_on_call(speaker, routing.Heard.CALL)
            self.assertEqual(routing.on_a_call(speaker, routing.Heard.CALL), "")
        with mock.patch.object(routing, "in_call", return_value=False):
            self.assertEqual(routing.on_a_call(routing.Speaker("claude-5678", "claude", "x"), routing.Heard.CALL), "")


class RingNote(unittest.TestCase):
    """A ring no agent placed: its reason goes before the user's first delivered turn of the call, once."""

    def setUp(self):
        for left in routing.CALL_RING_NOTE.parent.glob(routing.CALL_RING_NOTE.name + "*"):
            left.unlink()
        write_json(routing.CALL_RING_NOTE, {"why": "Class in 30 minutes"})

    def tearDown(self):
        for left in routing.CALL_RING_NOTE.parent.glob(routing.CALL_RING_NOTE.name + "*"):
            left.unlink()

    def deliver(self, result, text="what's up?", heard=routing.Heard.CALL, command=False):
        speaker = routing.Speaker("claude-ring", "claude", "henchline")
        with mock.patch.object(routing, "in_call", return_value=True), \
                mock.patch.object(routing, "is_command", return_value=command), \
                mock.patch.object(routing, "deliver_words", return_value=result) as words:
            routing.deliver(text, heard, to=speaker)
        return words.call_args.kwargs.get("before", "")

    def test_the_first_turn_carries_it_then_no_more(self):
        before = self.deliver(routing.Delivery.done())
        self.assertEqual(before, '(This call began as a ring from a reminder: "Class in 30 minutes") ')
        self.assertFalse(routing.CALL_RING_NOTE.exists())
        self.assertEqual(self.deliver(routing.Delivery.done()), "")

    def test_kept_for_the_next_turn_when_this_one_did_not_arrive(self):
        self.assertTrue(self.deliver(routing.Delivery.refused(routing.Refusal.NOBODY, "x")))
        self.assertTrue(routing.CALL_RING_NOTE.exists())
        self.assertEqual(list(routing.CALL_RING_NOTE.parent.glob(routing.CALL_RING_NOTE.name + ".*")), [])

    def test_two_turns_at_once_only_one_carries_it(self):
        speaker = routing.Speaker("claude-ring", "claude", "henchline")
        started, go, befores = threading.Barrier(2), threading.Event(), []

        def words(*args, before="", **kwargs):
            befores.append(before)
            started.wait(timeout=5)  # both turns are past the claim before either finishes
            go.wait(timeout=5)
            return routing.Delivery.done()

        with mock.patch.object(routing, "in_call", return_value=True), \
                mock.patch.object(routing, "is_command", return_value=False), \
                mock.patch.object(routing, "deliver_words", side_effect=words):
            turns = [threading.Thread(target=routing.deliver, args=(t, routing.Heard.CALL), kwargs={"to": speaker})
                     for t in ("one", "two")]
            for turn in turns:
                turn.start()
            time.sleep(0.2)
            go.set()
            for turn in turns:
                turn.join(timeout=5)
        self.assertEqual(sorted(bool(b) for b in befores), [False, True])
        self.assertFalse(routing.CALL_RING_NOTE.exists())

    def test_a_slash_command_goes_without_it_and_leaves_it(self):
        self.assertEqual(self.deliver(routing.Delivery.done(), text="/compact", command=True), "")
        self.assertTrue(routing.CALL_RING_NOTE.exists())

    def test_a_text_or_share_during_a_call_goes_without_it(self):
        for heard in routing.PHONE:
            self.assertEqual(self.deliver(routing.Delivery.done(), text="dryer done", heard=heard), "", heard)
        self.assertTrue(routing.CALL_RING_NOTE.exists())

    def test_not_outside_a_call(self):
        with mock.patch.object(routing, "in_call", return_value=False), \
                mock.patch.object(routing, "deliver_words", return_value=routing.Delivery.done()) as words:
            routing.deliver("hi", routing.Heard.WOKE, to=routing.Speaker("claude-ring", "claude", "x"))
        self.assertNotIn("before", words.call_args.kwargs)
        self.assertTrue(routing.CALL_RING_NOTE.exists())

    def test_typed_after_the_call_note_and_before_the_words(self):
        speaker = routing.Speaker("claude-ringtyped", "claude", "henchline", Tab("tmux", "%1"))
        terms = mock.Mock()
        terms.agent_running.return_value = True
        terms.type_line.return_value = True
        with mock.patch.object(routing, "in_call", return_value=True), \
                mock.patch.object(routing, "place", return_value=""), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch.object(routing, "is_command", return_value=False):
            self.assertTrue(routing.deliver("what's up?", routing.Heard.CALL, to=speaker))
        typed = terms.type_line.call_args.args[1]
        call_note = typed.index(routing.CALL_NOTE)
        ring = typed.index('(This call began as a ring from a reminder: "Class in 30 minutes") ')
        self.assertLess(call_note, ring)
        self.assertEqual(typed[ring:], '(This call began as a ring from a reminder: "Class in 30 minutes") '
                                       "what's up?")
        self.assertFalse(routing.CALL_RING_NOTE.exists())


class Discovery(unittest.TestCase):
    CHAT = "7b3719bf-a63d-4a7f-88f8-352cd40f069f"
    OTHER = "09bfad58-870c-46a7-8a42-a311084a0c4d"

    def setUp(self):
        self.speakers = Path(sandbox.HOME) / f"speakers-{self._testMethodName}"
        self.speakers.mkdir()
        self.tab = Tab("cursor-term", "236518@827091")

    def discovered(self, *found):
        terms = mock.Mock()
        terms.agent_tabs.return_value = []
        desk = mock.Mock(terminals=terms)
        desk.windows.return_value = []
        by_agent = {"claude": list(found)}
        return (mock.patch.object(routing, "SPEAKERS", self.speakers),
                mock.patch.object(routing, "desktop", return_value=desk),
                mock.patch.object(routing, "discover", side_effect=lambda agent, *_args: by_agent.get(agent, [])),
                mock.patch.object(routing, "log"))

    def test_claudes_live_record_names_a_continued_chat(self):
        process = mock.Mock(agent="claude", folder=Path("/work/driver_pkg"))
        with mock.patch.object(routing, "process", return_value=process), \
                mock.patch.object(routing, "started", return_value=55), \
                mock.patch("voice.resume.claude_record", return_value=self.CHAT):
            found = routing.discover("claude", None, [(self.tab, 44)], [])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].session, "claude-" + self.CHAT)
        self.assertEqual((found[0].tab, found[0].pid, found[0].born), (self.tab, 44, 55))

    def test_a_tabless_known_chat_is_reattached_to_its_live_terminal(self):
        session = "claude-" + self.CHAT
        routing.Speaker(session, "claude", "driver_pkg", at=1).save(self.speakers / f"{session}.json")
        live = routing.Speaker(session, "claude", "driver_pkg", self.tab, pid=44, born=55)
        patches = self.discovered(live)
        with patches[0], patches[1], patches[2], patches[3]:
            self.assertEqual(routing.discover_all(), 0)
        saved = routing.Speaker.load(self.speakers / f"{session}.json")
        self.assertEqual((saved.tab, saved.pid, saved.born), (self.tab, 44, 55))
        self.assertGreater(saved.at, 1)

    def test_an_older_chat_in_the_folder_does_not_hide_the_live_chat(self):
        old = "claude-" + self.OTHER
        new = "claude-" + self.CHAT
        routing.Speaker(old, "claude", "driver_pkg", at=1).save(self.speakers / f"{old}.json")
        live = routing.Speaker(new, "claude", "driver_pkg", self.tab, pid=44, born=55)
        patches = self.discovered(live)
        with patches[0], patches[1], patches[2], patches[3]:
            self.assertEqual(routing.discover_all(), 1)
        self.assertTrue((self.speakers / f"{old}.json").exists())
        self.assertEqual(routing.Speaker.load(self.speakers / f"{new}.json").tab, self.tab)

    def test_a_folder_placeholder_in_the_tab_is_replaced_by_the_live_chat(self):
        placeholder = "claude-_work_driver_pkg"
        session = "claude-" + self.CHAT
        routing.Speaker(placeholder, "claude", "driver_pkg", self.tab).save(
            self.speakers / f"{placeholder}.json")
        live = routing.Speaker(session, "claude", "driver_pkg", self.tab, pid=44, born=55)
        patches = self.discovered(live)
        with patches[0], patches[1], patches[2], patches[3]:
            self.assertEqual(routing.discover_all(), 1)
        self.assertFalse((self.speakers / f"{placeholder}.json").exists())
        self.assertEqual(routing.Speaker.load(self.speakers / f"{session}.json").tab, self.tab)

    def test_two_live_copies_of_one_chat_go_to_the_one_started_last(self):
        session = "claude-" + self.CHAT
        routing.Speaker(session, "claude", "driver_pkg", at=1).save(self.speakers / f"{session}.json")
        one = routing.Speaker(session, "claude", "driver_pkg", Tab("tmux", "%8"), pid=66, born=77)
        two = routing.Speaker(session, "claude", "driver_pkg", self.tab, pid=44, born=55)
        patches = self.discovered(one, two)
        with patches[0], patches[1], patches[2], patches[3], \
                mock.patch("voice.state.SPEAKERS", self.speakers), \
                mock.patch("voice.resume.newest_running", return_value=(66, Tab("tmux", "%8"), 77, 2)):
            self.assertEqual(routing.discover_all(), 0)
        saved = routing.Speaker.load(self.speakers / f"{session}.json")
        self.assertEqual((saved.tab, saved.pid, saved.born), (Tab("tmux", "%8"), 66, 77))

    def test_a_quiet_chat_open_twice_comes_back_with_its_launcher(self):
        session = "claude-" + self.CHAT
        known = routing.Speaker(session, "claude", "driver_pkg", Tab("tmux", "%8"), at=1, pid=66, born=77)
        known.save(self.speakers / f"{session}.json")
        one = routing.Speaker(session, "claude", "driver_pkg", Tab("tmux", "%8"), pid=66, born=77)
        two = routing.Speaker(session, "claude", "driver_pkg", self.tab, pid=44, born=55, launcher="my-local")
        patches = self.discovered(one, two)
        with patches[0], patches[1], patches[2], patches[3], \
                mock.patch("voice.state.SPEAKERS", self.speakers), \
                mock.patch("voice.resume.newest_running", return_value=(66, Tab("tmux", "%8"), 77, 2)):
            routing.discover_all()
        saved = routing.Speaker.load(self.speakers / f"{session}.json")
        self.assertEqual((saved.tab, saved.pid, saved.launcher), (Tab("tmux", "%8"), 66, "my-local"))
        self.assertGreater(saved.at, 1)


class Placing(unittest.TestCase):
    """A dead chat is resumed once. Of two live copies the one started last gets the words, and a resume that never
    pins is not started again."""

    CHAT = "2ed6eebc-f2ce-43e5-8730-fc126b9f6794"

    def setUp(self):
        routing._RESUMING.mkdir(parents=True, exist_ok=True)
        for path in routing._RESUMING.glob("*"):
            path.unlink()
        self.speaker = routing.Speaker("claude-" + self.CHAT, "claude", "henchline")
        server = mock.patch("voice.desktop.tmux.server_started", return_value=0.0)  # never the real tmux
        server.start()
        self.addCleanup(server.stop)

    def tearDown(self):
        for path in routing._RESUMING.glob("*"):
            path.unlink()

    def test_a_copy_outside_any_terminal_is_not_started_again(self):
        with mock.patch("voice.resume.newest_running", return_value=(12, Tab(), 120, 2)) as found, \
                mock.patch("voice.desktop.tmux.resume") as resume, \
                mock.patch.object(routing, "say") as say:
            note = routing.place(self.speaker)
        self.assertEqual(note, "That chat is running, but not in a terminal I can type into.")
        found.assert_called_once_with("claude", self.CHAT, born={})  # no copy has a record in the test's HOME
        resume.assert_not_called()
        say.assert_not_called()
        self.assertEqual(self.speaker.pid, 0)

    def test_a_newer_copy_in_another_terminal_gets_the_words(self):
        self.speaker.tab, self.speaker.pid, self.speaker.born = Tab("tmux", "%1"), 11, 110
        terminals = mock.Mock(**{"agent_pid.return_value": 12})
        with mock.patch("voice.resume.newest_running", return_value=(12, Tab("tmux", "%2"), 120, 2)), \
                mock.patch("voice.agents.started", side_effect={11: 110, 12: 120}.get), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terminals)), \
                mock.patch.object(routing.Speaker, "save") as save:
            note = routing.place(self.speaker)
        self.assertEqual(note, "")
        self.assertEqual((self.speaker.tab, self.speaker.pid, self.speaker.born), (Tab("tmux", "%2"), 12, 120))
        save.assert_called_once()

    def test_the_pinned_copy_started_last_is_not_looked_up_again(self):
        self.speaker.tab, self.speaker.pid, self.speaker.born = Tab("tmux", "%2"), 12, 120
        with mock.patch("voice.resume.copies_of", return_value=[11, 12]), \
                mock.patch("voice.agents.started", side_effect={11: 110, 12: 120}.get), \
                mock.patch("voice.resume.newest_running") as newest, \
                mock.patch("voice.resume.terminal_of") as terminal, \
                mock.patch.object(routing.Speaker, "save") as save:
            found = self.speaker.follow_newest()
        self.assertEqual(found, (12, Tab("tmux", "%2"), 120, 2))
        newest.assert_not_called()
        terminal.assert_not_called()
        save.assert_not_called()

    def test_a_record_whose_tab_closed_follows_the_copy_still_running(self):
        session = "claude-" + self.CHAT
        path = routing.SPEAKERS / f"{session}.json"
        routing.SPEAKERS.mkdir(parents=True, exist_ok=True)
        routing.Speaker(session, "claude", "henchline", Tab("tmux", "%1"), pid=11, born=110).save(path)
        self.addCleanup(path.unlink, missing_ok=True)
        terminals = mock.Mock(**{"agent_running.return_value": True})
        listed = [(Tab("cursor-term", "7"), 12)]
        with mock.patch("voice.resume.newest_running", return_value=(12, Tab("cursor-term", "7"), 120, 1)), \
                mock.patch("voice.agents.started", side_effect={11: 0, 12: 120}.get), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terminals)), \
                mock.patch.object(routing, "_tabs", (routing.time.monotonic(), listed)):
            self.assertTrue(routing.reachable(routing.Speaker.load(path)))
        self.assertEqual(routing.Speaker.load(path).tab, Tab("cursor-term", "7"))

    def test_a_resume_that_pins_is_announced(self):
        with mock.patch("voice.resume.newest_running", return_value=None), \
                mock.patch("voice.resume.folder_of", return_value=Path("/tmp/henchline-place")), \
                mock.patch("voice.desktop.tmux.resume", return_value=Tab("tmux", "%9")) as resume, \
                mock.patch.object(routing, "say") as say, \
                mock.patch.object(routing.Speaker, "pin", return_value=True), \
                mock.patch.object(routing.Speaker, "save") as save:
            note = routing.place(self.speaker)
        self.assertEqual(note, "")
        resume.assert_called_once()
        save.assert_called_once()
        say.assert_called_once()
        self.assertIn("I started that chat.", say.call_args.args[0])

    def test_a_resume_that_never_pins_is_not_started_again(self):
        clock = {"t": 100_000.0}

        def monotonic():
            clock["t"] += 0.35
            return clock["t"]

        with mock.patch("voice.resume.newest_running", return_value=None), \
                mock.patch("voice.resume.folder_of", return_value=Path("/tmp/henchline-place")), \
                mock.patch("voice.desktop.tmux.resume", return_value=Tab("tmux", "%9")) as resume, \
                mock.patch.object(routing, "say") as say, \
                mock.patch.object(routing.time, "monotonic", monotonic), \
                mock.patch.object(routing.time, "sleep"), \
                mock.patch.object(routing.Speaker, "pin", return_value=False), \
                mock.patch.object(routing.Speaker, "save") as save, \
                mock.patch("voice.desktop.tmux.pane_there", return_value=True):
            note = routing.place(self.speaker)
            self.assertEqual(note, "That chat didn't come up in tmux.")
            say.assert_not_called()
            save.assert_not_called()
            self.assertFalse(self.speaker.tab)  # the new pane is not remembered until it is pinned
            again = routing.place(self.speaker)
        self.assertEqual(again, "")  # the pane is still there: the words go to it
        self.assertEqual(self.speaker.tab, Tab("tmux", "%9"))
        self.assertEqual(resume.call_count, 1)

    def test_a_live_pane_is_not_started_again_after_the_wait(self):
        clock = {"t": 100_000.0}

        def monotonic():
            clock["t"] += 0.35
            return clock["t"]

        desk = mock.Mock()
        desk.terminals.agent_running.return_value = True
        with mock.patch("voice.resume.newest_running", return_value=None), \
                mock.patch("voice.resume.folder_of", return_value=Path("/tmp/henchline-place")), \
                mock.patch("voice.desktop.tmux.resume", return_value=Tab("tmux", "%9")) as resume, \
                mock.patch.object(routing, "say"), \
                mock.patch.object(routing.time, "monotonic", monotonic), \
                mock.patch.object(routing.time, "sleep"), \
                mock.patch.object(routing.Speaker, "pin", return_value=False), \
                mock.patch.object(routing.Speaker, "save"), \
                mock.patch("voice.desktop.tmux.pane_there", return_value=True):
            self.assertEqual(routing.place(self.speaker), "That chat didn't come up in tmux.")
            clock["t"] += 40
            self.assertEqual(routing.place(self.speaker), "")
        self.assertEqual(resume.call_count, 1)

    def test_a_dead_pane_can_be_started_again_after_the_wait(self):
        clock = {"t": 100_000.0}

        def monotonic():
            clock["t"] += 0.35
            return clock["t"]

        desk = mock.Mock()
        with mock.patch("voice.resume.newest_running", return_value=None), \
                mock.patch("voice.resume.folder_of", return_value=Path("/tmp/henchline-place")), \
                mock.patch("voice.desktop.tmux.resume", return_value=Tab("tmux", "%9")) as resume, \
                mock.patch.object(routing, "say"), \
                mock.patch.object(routing.time, "monotonic", monotonic), \
                mock.patch.object(routing.time, "sleep"), \
                mock.patch.object(routing.Speaker, "pin", return_value=False), \
                mock.patch.object(routing.Speaker, "save"), \
                mock.patch("voice.desktop.tmux.pane_there", return_value=False):
            routing.place(self.speaker)
            clock["t"] += 40
            routing.place(self.speaker)
        self.assertEqual(resume.call_count, 2)

    def test_a_second_call_while_resume_is_running_does_not_start_another(self):
        gate = threading.Event()
        entered = threading.Event()

        def resume(*_args, **_kwargs):
            entered.set()
            gate.wait(2)
            return Tab("tmux", "%9")

        ticks = {"n": 0}

        def monotonic():
            # The worker's 12 s pin wait ends on its first look: left spinning past this test, it would call the
            # real tmux into the next tests' mocks (a stray list-panes failed one on a CI runner, 2026-12-13)
            ticks["n"] += 1
            return 0 if ticks["n"] < 2 else 100

        other = routing.Speaker("claude-" + self.CHAT, "claude", "henchline")
        with mock.patch("voice.resume.newest_running", return_value=None), \
                mock.patch("voice.resume.folder_of", return_value=Path("/tmp/henchline-place")), \
                mock.patch("voice.desktop.tmux.resume", side_effect=resume) as resumed, \
                mock.patch("voice.desktop.tmux.pane_there", return_value=True), \
                mock.patch.object(routing, "say"), \
                mock.patch.object(routing.time, "monotonic", monotonic), \
                mock.patch.object(routing.time, "sleep"), \
                mock.patch.object(routing.Speaker, "pin", return_value=False), \
                mock.patch.object(routing.Speaker, "save"), \
                mock.patch.object(routing, "desktop") as desk:
            desk.return_value.terminals.agent_running.return_value = False
            worker = threading.Thread(target=lambda: routing.place(other))
            worker.start()
            self.assertTrue(entered.wait(2))
            note = routing.place(self.speaker)
            gate.set()
            worker.join(3)
            self.assertFalse(worker.is_alive())
        self.assertEqual(note, "That chat is still starting.")
        self.assertEqual(resumed.call_count, 1)

    def test_a_second_call_during_the_pin_wait_does_not_start_another(self):
        """The pane is recorded and the agent is not up yet: that is the whole wait, and it must hold."""
        hold = threading.Event()
        waiting = threading.Event()

        calls = {"n": 0}
        ticks = {"n": 0}

        def monotonic():
            ticks["n"] += 1
            return 0 if ticks["n"] < 3 else 100

        def pin(self):
            calls["n"] += 1
            if calls["n"] == 1:
                waiting.set()
                hold.wait(2)
            return False

        other = routing.Speaker("claude-" + self.CHAT, "claude", "henchline")
        with mock.patch("voice.resume.newest_running", return_value=None), \
                mock.patch("voice.resume.folder_of", return_value=Path("/tmp/henchline-place")), \
                mock.patch("voice.desktop.tmux.resume", return_value=Tab("tmux", "%9")) as resume, \
                mock.patch("voice.desktop.tmux.pane_there", return_value=True), \
                mock.patch.object(routing, "say"), \
                mock.patch.object(routing.time, "monotonic", monotonic), \
                mock.patch.object(routing.time, "sleep"), \
                mock.patch.object(routing.Speaker, "pin", pin), \
                mock.patch.object(routing.Speaker, "save"):
            worker = threading.Thread(target=lambda: routing.place(other))
            worker.start()
            self.assertTrue(waiting.wait(2))
            note = routing.place(self.speaker)
            hold.set()
            worker.join(3)
            self.assertFalse(worker.is_alive())
        self.assertEqual(note, "")
        self.assertEqual(self.speaker.tab, Tab("tmux", "%9"))
        self.assertEqual(resume.call_count, 1)

    def test_a_tmux_query_that_fails_does_not_start_another(self):
        routing._RESUMING.mkdir(parents=True, exist_ok=True)
        (routing._RESUMING / self.CHAT).write_text(
            '{"pid": 1, "token": "held", "phase": "up", "owner": "tmux", "address": "%9"}')
        with mock.patch("voice.resume.newest_running", return_value=None), \
                mock.patch("voice.resume.folder_of", return_value=Path("/tmp/henchline-place")), \
                mock.patch("voice.desktop.tmux.resume") as resume, \
                mock.patch("voice.desktop.tmux.pane_there", return_value=None), \
                mock.patch.object(routing, "say"):
            note = routing.place(self.speaker)
        self.assertEqual(note, "That chat is still starting.")
        resume.assert_not_called()

    def _old_reservation(self, data: str, age: float) -> float:
        routing._RESUMING.mkdir(parents=True, exist_ok=True)
        path = routing._RESUMING / self.CHAT
        path.write_text(data)
        written = time.time() - age
        os.utime(path, (written, written))
        return written

    def _resumed_with(self, *patches) -> tuple[str, mock.Mock]:
        with mock.patch("voice.resume.newest_running", return_value=None), \
                mock.patch("voice.resume.folder_of", return_value=Path("/tmp/henchline-place")), \
                mock.patch("voice.desktop.tmux.resume", return_value=Tab("tmux", "%9")) as resume, \
                mock.patch.object(routing, "say"), \
                mock.patch.object(routing.time, "sleep"), \
                mock.patch.object(routing.Speaker, "pin", return_value=True), \
                mock.patch.object(routing.Speaker, "save"):
            for patch in patches:
                patch.start()
            try:
                note = routing.place(self.speaker)
            finally:
                for patch in patches:
                    patch.stop()
        return note, resume

    def test_a_pane_recorded_under_an_earlier_tmux_server_is_not_this_chat(self):
        # After a reboot the new server counts pane ids from %0 again: %15 may now be another chat
        written = self._old_reservation(
            '{"pid": 1, "token": "old", "phase": "up", "owner": "tmux", "address": "%15"}', 60)
        note, resume = self._resumed_with(
            mock.patch("voice.desktop.tmux.server_started", return_value=written + 30),
            mock.patch("voice.desktop.tmux.pane_there", return_value=True))
        self.assertEqual(note, "")
        self.assertEqual(resume.call_count, 1)
        self.assertEqual(self.speaker.tab, Tab("tmux", "%9"))

    def test_a_pane_recorded_under_this_server_still_blocks(self):
        written = self._old_reservation(
            '{"pid": 1, "token": "old", "phase": "up", "owner": "tmux", "address": "%15"}', 60)
        note, resume = self._resumed_with(
            mock.patch("voice.desktop.tmux.server_started", return_value=written - 30),
            mock.patch("voice.desktop.tmux.pane_there", return_value=True),
            mock.patch.object(routing.Speaker, "pin", return_value=False))
        self.assertEqual(note, "")
        resume.assert_not_called()
        self.assertEqual(self.speaker.tab, Tab("tmux", "%15"))  # typed into the pane already reserved

    def test_a_holder_from_before_the_boot_does_not_block(self):
        # Its pid may now be any process: pid 1 always exists
        written = self._old_reservation(
            '{"pid": 1, "token": "old", "phase": "wait", "owner": "", "address": ""}', 60)
        note, resume = self._resumed_with(mock.patch.object(routing, "_booted", return_value=written + 30))
        self.assertEqual(note, "")
        self.assertEqual(resume.call_count, 1)

    def test_a_live_holder_from_this_boot_still_blocks(self):
        written = self._old_reservation(
            '{"pid": 1, "token": "old", "phase": "wait", "owner": "", "address": ""}', 60)
        note, resume = self._resumed_with(mock.patch.object(routing, "_booted", return_value=written - 30))
        self.assertEqual(note, "That chat is still starting.")
        resume.assert_not_called()

    def test_an_earlier_clear_does_not_erase_a_later_claim(self):
        routing._RESUMING.mkdir(parents=True, exist_ok=True)
        path = routing._RESUMING / self.CHAT
        path.write_text('{"pid": 1, "token": "first", "phase": "wait", "owner": "", "address": ""}')
        routing._clear_reservation(self.CHAT, "first")
        path.write_text('{"pid": 1, "token": "second", "phase": "wait", "owner": "tmux", "address": "%2"}')
        routing._clear_reservation(self.CHAT, "first")
        self.assertIn("second", path.read_text())



class Refusals(unittest.TestCase):
    """deliver() answers why it didn't deliver, per call: no module or thread global to read back."""

    def test_a_refusal_comes_back_with_its_reason_and_is_said_unless_quiet(self):
        from voice.delivery import Refusal
        with mock.patch.object(routing, "last_speaker", return_value=None), \
                mock.patch.object(routing, "say") as said:
            got = routing.deliver_words("hello", routing.Heard.TEXTED)
            self.assertFalse(got)
            self.assertIs(got.refusal, Refusal.NOBODY)
            self.assertIn("no agent has spoken", got.why)
            said.assert_called_once_with(got.why)
            said.reset_mock()
            quiet = routing.deliver_words("hello", routing.Heard.SCHEDULED)
            self.assertIs(quiet.refusal, Refusal.NOBODY)
            said.assert_not_called()

    def test_a_cursor_window_key_is_not_typed_into_whichever_composer_is_focused(self):
        # Phone chat cursor-_robot_Workspace_ has no composer id; typing the window would dump into the focused
        # chat and the reply would come back under that chat's id.
        from voice.delivery import Refusal
        from voice.state import Speaker
        window = Speaker("cursor-_robot_Workspace_", "cursor", "robot (Workspace)")
        with mock.patch.object(routing, "place", return_value=""), \
                mock.patch.object(routing, "say") as said, \
                mock.patch.object(routing.subprocess, "run") as typed:
            got = routing.deliver_words("How far along?", routing.Heard.TEXTED, to=window)
        self.assertFalse(got)
        self.assertIs(got.refusal, Refusal.CURSOR_NO_CHAT_ID)
        self.assertIn("Cursor window", got.why)
        typed.assert_not_called()
        said.assert_called_once_with(got.why)

    def test_a_cursor_chat_goes_by_the_keyless_route_and_is_never_also_typed_with_keys(self):
        from voice.delivery import Delivery, Refusal
        from voice.state import Speaker
        chat = "12345678-1234-1234-1234-123456789abc"
        speaker = Speaker(f"cursor-{chat}", "cursor", "ws")
        for answer, refusal in (("", None), ("the words didn't land in that chat's box", Refusal.CURSOR_REFUSED)):
            route = mock.Mock(ROUTE="accessibility bus")
            route.send.return_value = answer
            with mock.patch.object(routing, "place", return_value=""), \
                    mock.patch.object(routing, "say"), \
                    mock.patch.object(routing.cursor_bridge, "keyless_route", return_value=route), \
                    mock.patch.object(routing.cursor_bridge, "open_chat", return_value=Delivery.done()), \
                    mock.patch.object(routing.subprocess, "run") as typed:
                got = routing.deliver_words("hello", routing.Heard.TEXTED, to=speaker, urgent=True)
            self.assertIs(got.refusal, refusal)
            self.assertEqual(route.send.call_args.args[:2], ("ws", chat))
            self.assertIs(route.send.call_args.kwargs["urgent"], True)
            typed.assert_not_called()

    def test_two_threads_each_get_their_own_reason(self):
        from voice.state import Speaker
        gone = Speaker("claude-gone", "claude", "job", Tab("tmux", "%1"))
        answers = {}
        terms = mock.Mock()
        terms.agent_running.return_value = False
        with mock.patch.object(routing, "last_speaker", return_value=None), \
                mock.patch.object(routing, "place", return_value=""), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch.object(routing, "say"):
            one = threading.Thread(target=lambda: answers.update(
                one=routing.deliver_words("a", routing.Heard.TEXTED, to=gone)))
            two = threading.Thread(target=lambda: answers.update(two=routing.deliver_words("b", routing.Heard.TEXTED)))
            one.start(), two.start()
            one.join(5), two.join(5)
        self.assertEqual((answers["one"].refusal.name, answers["two"].refusal.name), ("AGENT_GONE", "NOBODY"))

    def test_words_are_not_typed_into_a_tab_another_agent_runs(self):
        from voice.agents import started
        from voice.state import Speaker
        me = os.getpid()
        boss = Speaker("claude-boss", "claude", "job", Tab(":1.83", "/Sessions/1"), pid=me, born=started(me))
        terms = mock.Mock()
        terms.agent_running.return_value = True
        terms.agent_pid.return_value = me + 1  # another Claude is in that tab
        with mock.patch.object(routing, "last_speaker", return_value=None), \
                mock.patch.object(routing, "place", return_value=""), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch.object(routing, "say"):
            got = routing.deliver_words("[henchline · report] done", routing.Heard.SCHEDULED, to=boss)
        self.assertEqual(got.refusal.name, "AGENT_GONE")
        terms.type_line.assert_not_called()

    def test_pin_does_not_adopt_another_agent_while_its_own_runs(self):
        from voice.agents import started
        from voice.state import Speaker
        me = os.getpid()
        boss = Speaker("claude-boss", "claude", "job", Tab(":1.83", "/Sessions/1"), pid=me, born=started(me))
        terms = mock.Mock()
        terms.agent_pid.return_value = me + 1
        with mock.patch("voice.desktop.current", return_value=mock.Mock(terminals=terms)), \
                mock.patch("voice.agents.process", return_value=mock.Mock(agent="claude")), \
                mock.patch("voice.agents.started", side_effect=lambda pid: 7 if pid == me + 1 else started(pid)):
            self.assertFalse(boss.pin())
        self.assertEqual(boss.pid, me)


class SeenOutOfItsBox(unittest.TestCase):
    """Words typed into a tmux pane are seen to leave its prompt box, and said plainly when they didn't."""

    def deliver(self, in_box, agent: str = "codex", urgent: bool = False, limit: str = ""):
        from voice.desktop import tmux
        speaker = routing.Speaker(f"{agent}-_work_project", agent, "project", Tab("tmux", "%1"), pid=4242, born=7)
        terms = mock.Mock()
        terms.agent_running.return_value = True
        terms.agent_pid.return_value = 4242
        terms.type_line.return_value = True
        order: list[str] = []
        terms.type_line.side_effect = lambda *a, **k: order.append("typed") or True

        class Locked:
            def __enter__(self): order.append("locked")
            def __exit__(self, *_): order.append("let go")

        def seen(tab, words, may_press):
            order.append("looked")
            self.may_press = may_press
            return in_box() if callable(in_box) else in_box
        with mock.patch.object(routing, "place", return_value=""), \
                mock.patch.object(routing, "in_call", return_value=False), \
                mock.patch("voice.agents.started", return_value=7), \
                mock.patch.object(routing, "say") as said, \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch.object(tmux, "locked_pane", return_value=Locked()), \
                mock.patch.object(tmux, "press_enter_while_in_box", side_effect=seen), \
                mock.patch("voice.usage.exhausted_note", return_value=limit), \
                mock.patch("voice.cursor_cli.clear_picker"):
            got = routing.deliver_words("carry on", routing.Heard.TEXTED, to=speaker, urgent=urgent)
        return got, said, order

    def test_words_that_left_the_box_are_just_sent(self):
        from voice.desktop.tmux import InBox
        got, said, order = self.deliver(InBox.LEFT)
        self.assertEqual((bool(got), got.why), (True, ""))
        said.assert_not_called()
        self.assertEqual(order, ["locked", "typed", "looked", "let go"])  # one typist until they are out

    def test_words_still_in_the_box_are_said_with_the_reason_the_agent_reports(self):
        from voice.desktop.tmux import InBox
        limit = "Codex reports Weekly limit at 100%, so this chat may not answer until the limit resets."
        got, said, _ = self.deliver(InBox.STILL_THERE, limit=limit)
        self.assertTrue(got)  # typed: not to be sent again blindly
        self.assertIn("still sitting in its box", got.why)
        self.assertIn(limit, got.why)
        self.assertIn("before sending it again", got.why)
        said.assert_called_once_with(got.why)

    def test_a_question_that_came_up_while_typing_is_said(self):
        from voice.desktop.tmux import InBox
        got, said, _ = self.deliver(InBox.QUESTION_UP)
        self.assertIn("a question is on its screen, and my Enter may have answered it", got.why)
        said.assert_called_once()

    def test_enter_may_be_pressed_again_only_while_a_claudes_own_record_says_it_isnt_asking(self):
        from voice.desktop.tmux import InBox
        asked: list[bool] = []

        def look():  # the look asks before each press: once with Claude asking nothing, once with it asking
            with mock.patch.object(routing, "claude_question", return_value=""):
                asked.append(self.may_press())
            with mock.patch.object(routing, "claude_question", return_value="Claude is asking your permission"):
                asked.append(self.may_press())
            return InBox.LEFT
        with mock.patch.object(routing, "claude_asking", return_value=""):
            self.deliver(look, agent="claude")
        self.assertEqual(asked, [True, False])

    def test_a_pane_another_message_is_still_being_typed_into_is_refused_not_typed_over(self):
        from voice.delivery import Refusal
        from voice.desktop import tmux
        from voice.desktop.tmux import InBox
        with mock.patch.object(tmux, "locked_pane", side_effect=TimeoutError("still held")) as locked:
            speaker = routing.Speaker("codex-_work_project", "codex", "project", Tab("tmux", "%1"), pid=4242, born=7)
            terms = mock.Mock()
            terms.agent_running.return_value = True
            terms.agent_pid.return_value = 4242
            with mock.patch.object(routing, "place", return_value=""), \
                    mock.patch.object(routing, "in_call", return_value=False), \
                    mock.patch("voice.agents.started", return_value=7), \
                    mock.patch.object(routing, "say") as said, \
                    mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                    mock.patch.object(tmux, "press_enter_while_in_box", return_value=InBox.LEFT):
                got = routing.deliver_words("carry on", routing.Heard.TEXTED, to=speaker)
        locked.assert_called_once_with("%1")
        self.assertIs(got.refusal, Refusal.PANE_BUSY)
        terms.type_line.assert_not_called()
        said.assert_called_once_with(got.why)

    def test_a_pane_with_no_box_is_not_claimed_either_way(self):
        from voice.desktop.tmux import InBox
        got, said, _ = self.deliver(InBox.NO_BOX)
        self.assertEqual((bool(got), got.why), (True, ""))
        said.assert_not_called()

    def test_a_cut_in_presses_its_own_enters_and_is_not_looked_at_here(self):
        from voice.desktop.tmux import InBox
        with mock.patch("voice.pickup.cursor_log", return_value=None):
            _, _, order = self.deliver(InBox.STILL_THERE, agent="cursor", urgent=True)
        self.assertEqual(order, ["locked", "typed", "let go"])


class GrokDelivery(unittest.TestCase):
    """One agent, two ways in: a chat in a tab is typed into, a helper gets a prompt on its driver's socket."""

    def deliver(self, helper: bool):
        speaker = routing.Speaker("grok-_work_project", "grok", "project", Tab("tmux", "%1"), pid=4242, born=7)
        terms = mock.Mock()
        terms.agent_running.return_value = True
        terms.agent_pid.return_value = 4242
        terms.type_line.return_value = True
        with mock.patch.object(routing, "place", return_value=""), \
                mock.patch.object(routing, "in_call", return_value=False), \
                mock.patch("voice.agents.started", return_value=7), \
                mock.patch.object(routing, "say"), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch("voice.grok_acp.is_driver_pane", return_value=helper), \
                mock.patch("voice.cursor_cli.clear_picker"), \
                mock.patch("voice.grok_acp.send_prompt", return_value="") as sent:
            got = routing.deliver_words("carry on", routing.Heard.TEXTED, to=speaker)
        return got, terms, sent

    def test_a_chat_in_a_tab_is_typed_into(self):
        got, terms, sent = self.deliver(helper=False)
        self.assertTrue(got)
        terms.type_line.assert_called_once()
        sent.assert_not_called()

    def test_a_helper_gets_a_prompt_on_its_socket(self):
        got, terms, sent = self.deliver(helper=True)
        self.assertTrue(got)
        sent.assert_called_once()
        self.assertEqual(sent.call_args.args[0], "%1")
        terms.type_line.assert_not_called()


class AskingOnItsScreen(unittest.TestCase):
    """A Claude at a permission prompt gets nothing typed: the words' Enter would answer "1. Yes"."""

    def deliver(self, waiting: str, urgent: bool = False, agent: str = "claude", born: int = 7, hold: bool = True,
                tabs_agent: int = 4242):
        """The speaker is pid 4242, started at tick 7 (so born 7 means its process still runs); tabs_agent is the
        agent in its tab now."""
        speaker = routing.Speaker(f"{agent}-asking", agent, "henchline", Tab("tmux", "%1"), pid=4242, born=born)
        terms = mock.Mock()
        terms.agent_running.return_value = True
        terms.agent_pid.return_value = tabs_agent
        terms.type_line.return_value = True
        self.waiting = mock.Mock(return_value=waiting)
        with mock.patch.object(routing, "place", return_value=""), \
                mock.patch.object(routing, "in_call", return_value=False), \
                mock.patch("voice.agents.started", return_value=7), \
                mock.patch.object(routing, "say"), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch("voice.resume.claude_waiting", self.waiting), \
                mock.patch("voice.resume.claude_session", return_value={"sessionId": "abc"}), \
                mock.patch("voice.pickup.claude_last_tool", return_value="Run tests"):
            return routing.deliver_words("yes go on", routing.Heard.TEXTED, to=speaker, urgent=urgent,
                                         hold=hold), terms

    def test_held_with_what_it_asks(self):
        with mock.patch.object(routing, "held"):
            got, terms = self.deliver("permission prompt", urgent=True, hold=False)
        self.assertFalse(got)
        self.assertIs(got.refusal, routing.Refusal.AGENT_ASKING)
        self.assertIn("asking your permission on its screen (Run tests)", got.why)
        self.assertEqual(self.waiting.call_args.args[0], 4242)
        terms.type_line.assert_not_called()
        terms.interrupt.assert_not_called()  # "send now"'s Escape would answer it "no"

    def test_another_dialog_is_held_too(self):
        got, terms = self.deliver("dialog open", hold=False)
        self.assertIs(got.refusal, routing.Refusal.AGENT_ASKING)
        terms.type_line.assert_not_called()

    def test_the_tabs_agent_is_asked_when_the_speakers_process_is_gone(self):
        got, terms = self.deliver("permission prompt", born=3, tabs_agent=5151, hold=False)  # its pid is another's now
        self.assertIs(got.refusal, routing.Refusal.AGENT_ASKING)
        self.assertEqual(self.waiting.call_args.args[0], 5151)

    def test_a_speaker_never_pinned_is_the_tabs_agent(self):
        # born 0: the process was gone when it was looked up. A dead pid "started" at 0 too, which must not read as
        # "still runs elsewhere": the tab's agent is asked, as for any gone process.
        with mock.patch("voice.agents.started", return_value=0):
            got, terms = self.deliver("permission prompt", born=0, tabs_agent=5151, hold=False)
        self.assertIs(got.refusal, routing.Refusal.AGENT_ASKING)
        self.assertEqual(self.waiting.call_args.args[0], 5151)

    def test_another_agent_never_reads_a_claude_record(self):
        got, terms = self.deliver("permission prompt", agent="codex")
        self.assertTrue(got)
        self.waiting.assert_not_called()

    def test_typed_once_answered(self):
        got, terms = self.deliver("")
        self.assertTrue(got)
        terms.type_line.assert_called_once()

    def test_the_users_words_wait_and_say_so(self):
        with mock.patch.object(routing, "held") as held:
            got, terms = self.deliver("permission prompt", urgent=True)
        self.assertTrue(got)
        self.assertIn("go in once it's answered", got.why)
        terms.type_line.assert_not_called()
        kept = held.call_args.args[0]
        self.assertEqual(kept.words["text"], "yes go on")
        self.assertFalse(kept.words["urgent"])  # its Escape would stop the tool the user just allowed

    def test_a_reminder_or_report_never_waits(self):
        speaker = routing.Speaker("claude-asking", "claude", "henchline", Tab("tmux", "%1"), pid=4242, born=7)
        terms = mock.Mock()
        terms.agent_running.return_value = True
        terms.agent_pid.return_value = 4242
        with mock.patch.object(routing, "place", return_value=""), \
                mock.patch("voice.agents.started", return_value=7), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch.object(routing, "claude_asking", return_value="Claude is asking, so I didn't type that"), \
                mock.patch.object(routing, "held") as held:
            got = routing.deliver_words("dryer done", routing.Heard.SCHEDULED, to=speaker)
            report = routing.deliver_words("[henchline · report · from kid] done", routing.Heard.SCHEDULED, to=speaker)
        self.assertIs(got.refusal, routing.Refusal.AGENT_ASKING)
        self.assertIs(report.refusal, routing.Refusal.AGENT_ASKING)
        held.assert_not_called()
        terms.type_line.assert_not_called()


class HeldWords(unittest.TestCase):
    """Held words go in once the question is answered, in order; dropped when the agent stops or time runs out."""

    def setUp(self):
        self.speaker = self.speaker_for("claude-held")
        routing._held.clear()
        self.addCleanup(routing._held.clear)

    @staticmethod
    def speaker_for(session):
        return routing.Speaker(session, "claude", "henchline", Tab("tmux", "%1"), pid=4242, born=7)

    def item(self, text, at=None, speaker=None):
        speaker = speaker or self.speaker
        return routing.Held(speaker, at or time.time(), dict(text=text, heard=routing.Heard.TEXTED, to=speaker,
                                                             urgent=False))

    def look_once(self, asking=lambda speaker: "", pid=4242, delivery=None, rounds=1):
        """_hold's loop for `rounds` passes (its sleep raises to end it), with the world mocked."""
        typed = []

        def deliver(**kw):
            typed.append(kw["text"])
            return routing.Delivery.done() if delivery is None else delivery
        passes = iter(range(rounds))

        def sleep(_):
            if next(passes, None) is None:
                raise StopIteration
        with mock.patch.object(routing.time, "sleep", side_effect=sleep), \
                mock.patch.object(routing, "claude_pid", return_value=pid), \
                mock.patch.object(routing, "claude_question", side_effect=lambda speaker, tab: asking(speaker)), \
                mock.patch.object(routing, "deliver_words", side_effect=deliver), \
                mock.patch.object(routing, "_dropped") as dropped:
            try:
                routing._hold()
            except StopIteration:
                pass
        return typed, dropped

    def test_typed_in_order_once_answered(self):
        routing._held.extend([self.item("first"), self.item("second")])
        typed, dropped = self.look_once()
        self.assertEqual(typed, ["first", "second"])
        dropped.assert_not_called()
        self.assertEqual(routing._held, [])

    def test_a_session_still_asking_keeps_its_words_while_another_goes_in(self):
        other = self.speaker_for("claude-other")
        routing._held.extend([self.item("waits"), self.item("behind it"), self.item("free", speaker=other)])
        typed, _ = self.look_once(asking=lambda speaker: "asking" if speaker.session == "claude-held" else "")
        self.assertEqual(typed, ["free"])
        self.assertEqual([item.words["text"] for item in routing._held], ["waits", "behind it"])

    def test_dropped_when_the_agent_is_gone_or_too_late_or_not_typed(self):
        routing._held.append(self.item("gone"))
        typed, dropped = self.look_once(pid=0)
        self.assertEqual(typed, [])
        self.assertIn("stopped running", dropped.call_args.args[1])
        routing._held.append(self.item("late", at=time.time() - routing.HOLD_FOR - 1))
        typed, dropped = self.look_once()
        self.assertIn("wasn't answered", dropped.call_args.args[1])
        routing._held.append(self.item("refused"))
        typed, dropped = self.look_once(delivery=routing.Delivery.refused(routing.Refusal.TERMINAL_GONE, "gone"))
        self.assertIn("couldn't be typed", dropped.call_args.args[1])  # the phone was promised them: told
        self.assertEqual(routing._held, [])

    def test_survives_a_failing_look_and_drops_it_after_a_few(self):
        routing._held.append(self.item("cursed"))

        def asking(speaker):
            raise OSError("tmux went away")
        typed, dropped = self.look_once(asking=asking, rounds=routing.HOLD_TRIES)
        self.assertIn("went wrong", dropped.call_args.args[1])
        self.assertEqual(routing._held, [])
        self.assertIsNone(routing._holder)

    def test_new_words_queue_behind_held_ones(self):
        routing._held.append(self.item("first"))
        terms = mock.Mock()
        terms.agent_running.return_value = True
        terms.agent_pid.return_value = 4242
        with mock.patch.object(routing, "place", return_value=""), \
                mock.patch("voice.agents.started", return_value=7), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch.object(routing, "claude_asking", return_value=""), \
                mock.patch.object(routing, "held") as held:
            got = routing.deliver_words("second", routing.Heard.TEXTED, to=self.speaker)
        self.assertTrue(got)
        self.assertEqual(held.call_args.args[0].words["text"], "second")
        terms.type_line.assert_not_called()


class AnsweringFromThePhone(unittest.TestCase):
    """The phone's Yes or No presses its key only for the question it showed, still up in Claude's own record."""

    ASKING = {"status": "waiting", "waitingFor": "permission prompt", "statusUpdatedAt": 1}

    def answer(self, record, yes=True, in_tab=4242, asked=1):
        speaker = routing.Speaker("claude-q", "claude", "henchline", Tab("tmux", "%1"), pid=4242, born=7)
        terms = mock.Mock()
        terms.agent_pid.return_value = in_tab
        terms.press_keys.return_value = terms.interrupt.return_value = True
        records = iter([record, {"status": "busy"}])
        with mock.patch("voice.agents.started", return_value=7), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch("voice.resume.claude_session", side_effect=lambda pid: next(records, record)), \
                mock.patch.object(choices.time, "sleep"):
            return choices.answer_question(speaker, yes, asked), terms

    def test_yes_is_its_first_choice_and_no_is_escape(self):
        why, terms = self.answer(self.ASKING)
        self.assertEqual(why, "")
        terms.press_keys.assert_called_once()
        terms.interrupt.assert_not_called()
        why, terms = self.answer(self.ASKING, yes=False)
        self.assertEqual(why, "")
        terms.interrupt.assert_called_once()

    def test_nothing_pressed_for_another_question_an_answered_one_or_another_program(self):
        for record, in_tab, asked, words in ((self.ASKING, 4242, 0, "something else"),
                                             ({"status": "busy"}, 4242, 1, "isn't asking"),
                                             (self.ASKING, 999, 1, "Another program")):
            why, terms = self.answer(record, in_tab=in_tab, asked=asked)
            self.assertIn(words, why)
            terms.press_keys.assert_not_called()
            terms.interrupt.assert_not_called()


if __name__ == "__main__":
    unittest.main()
