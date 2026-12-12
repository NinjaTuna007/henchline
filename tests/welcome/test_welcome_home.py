"""welcome/welcome_home.py with a simulated phone and simulated greeters: Tailscale's ping output is made up, and
nothing is played, spoken, rung or typed (talkback, aplay and the terminals are fakes). Addresses and names here are
made up (documentation ranges)."""

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox  # first: a throwaway HOME
import routing
from voice.desktop import Tab
from voice.state import AWAY, LAST, LISTEN, Speaker

spec = importlib.util.spec_from_file_location("welcome_home", sandbox.REPO / "welcome/welcome_home.py")
welcome = importlib.util.module_from_spec(spec)
sys.modules["welcome_home"] = welcome  # its dataclasses look their module up
spec.loader.exec_module(welcome)

HOME_LAN = "192.168.77."
AT_HOME = "pong from phone (100.64.0.20) via 192.168.77.23:41641 in 4ms"
RELAYED = "pong from phone (100.64.0.20) via DERP(ams) in 40ms"
ELSEWHERE = "pong from phone (100.64.0.20) via 203.0.113.5:41641 in 30ms"
SILENT = "timeout waiting for ping reply"
PERIOD = 30.0
HOME_CHAT = "claude-77777777-7777-4777-8777-777777777777"


quiet_log = mock.patch.object(welcome, "log")  # the service's journal lines, not the test run's output


def setUpModule() -> None:
    quiet_log.start()


def tearDownModule() -> None:
    quiet_log.stop()


def settings(**changed) -> "welcome.Settings":
    base = dict(phone="100.64.0.20", home_lan_prefix=HOME_LAN, greeters=("laptop", "homeserver"))
    return welcome.Settings(**{**base, **changed})


class WhereThePhoneIs(unittest.TestCase):
    def test_one_ping_answer(self):
        self.assertIs(welcome.path_seen(AT_HOME, HOME_LAN), welcome.Seen.HOME)
        self.assertIs(welcome.path_seen(RELAYED, HOME_LAN), welcome.Seen.OUT)
        self.assertIs(welcome.path_seen(ELSEWHERE, HOME_LAN), welcome.Seen.OUT)
        self.assertIs(welcome.path_seen(SILENT, HOME_LAN), welcome.Seen.NO_ANSWER)
        self.assertIs(welcome.path_seen("", HOME_LAN), welcome.Seen.NO_ANSWER)
        # Another LAN that starts with the same digits is not home
        self.assertIs(welcome.path_seen("pong via 192.168.70.9:41641", "192.168.7."), welcome.Seen.OUT)

    def looks(self, answers: list[str], start: float = 1000.0, watch=None) -> tuple[list, "welcome.Watch"]:
        watch = watch or welcome.Watch()
        got = []
        for n, answer in enumerate(answers):
            got.append(watch.look(welcome.path_seen(answer, HOME_LAN), start + n * PERIOD, False))
        return got, watch

    def test_an_outing_is_two_out_answers_and_an_arrival_two_home_answers(self):
        outing = [AT_HOME, RELAYED, RELAYED] + [SILENT] * 2 + [ELSEWHERE] * 50 + [AT_HOME, AT_HOME]
        got, _ = self.looks(outing)
        self.assertEqual([g for g in got if g is not None], [(len(outing) - 1 - 1) * PERIOD])  # since the first out
        self.assertIsNone(got[-2])  # one home answer is not an arrival yet

    def test_a_single_relay_answer_at_home_is_not_an_outing(self):
        got, watch = self.looks([AT_HOME, RELAYED, AT_HOME, AT_HOME, AT_HOME])
        self.assertEqual(got, [None] * 5)
        self.assertEqual(watch.out_since, 0.0)

    def test_a_silent_phone_changes_nothing(self):
        got, _ = self.looks([RELAYED, RELAYED] + [SILENT] * 3 + [AT_HOME, SILENT, AT_HOME])
        self.assertEqual(got[-1], 7 * PERIOD)

    def test_a_node_that_slept_through_the_arrival_forgets_the_outing(self):
        _, watch = self.looks([RELAYED, RELAYED])
        later = watch.looked_at + 3600  # woken up at home: the server greeted meanwhile
        self.assertIsNone(watch.look(welcome.Seen.NO_ANSWER, later, True))  # silence decides nothing yet
        self.assertIsNone(watch.look(welcome.Seen.HOME, later + PERIOD, False))
        self.assertIsNone(watch.look(welcome.Seen.HOME, later + 2 * PERIOD, False))
        self.assertEqual(watch.out_since, 0.0)

    def test_a_node_that_slept_while_the_phone_was_still_out_keeps_the_outing(self):
        _, watch = self.looks([RELAYED, RELAYED])
        since = watch.out_since
        later = watch.looked_at + 3600
        self.assertIsNone(watch.look(welcome.Seen.OUT, later, True))
        watch.look(welcome.Seen.HOME, later + PERIOD, False)
        self.assertEqual(watch.look(welcome.Seen.HOME, later + 2 * PERIOD, False), later + 2 * PERIOD - since)

    def test_quiet_hours(self):
        self.assertTrue(all(welcome.in_quiet_hours(h, (23, 7)) for h in (23, 0, 6)))
        self.assertFalse(any(welcome.in_quiet_hours(h, (23, 7)) for h in (7, 12, 22)))
        self.assertTrue(welcome.in_quiet_hours(13, (13, 14)))
        self.assertFalse(welcome.in_quiet_hours(14, (13, 14)))

    def test_spoken_time(self):
        self.assertEqual(welcome.spoken_time(40 * 60), "40 minutes")
        self.assertEqual(welcome.spoken_time(2 * 3600), "2 hours")
        self.assertEqual(welcome.spoken_time(3600 + 60), "1 hour 1 minute")


class SettingsFile(unittest.TestCase):
    def load(self, **raw) -> "welcome.Settings":
        path = Path(sandbox.HOME) / "welcome-home.json"
        path.write_text(json.dumps(raw))
        return welcome.load_settings(path)

    def test_a_full_file(self):
        got = self.load(phone="100.64.0.20", home_lan_prefix=HOME_LAN, greeters=["Laptop", "homeserver"],
                        out_minutes=15, quiet_hours=[22, 6], period_seconds=20, clips_dir="~/clips", handover="room",
                        home_chat="claude in home")
        self.assertEqual(got.greeters, ("laptop", "homeserver"))
        self.assertEqual((got.out_minutes, got.quiet_hours, got.period_seconds), (15.0, (22, 6), 20.0))
        self.assertEqual(got.clips_dir, Path(sandbox.HOME) / "clips")
        self.assertIs(got.handover, welcome.Handover.ROOM)

    def test_defaults(self):
        got = self.load(phone="phone", home_lan_prefix=HOME_LAN, greeters=["homeserver"])
        self.assertEqual((got.out_minutes, got.quiet_hours, got.handover), (20, (23, 7), welcome.Handover.NONE))

    def test_mistakes_name_the_key(self):
        good = dict(phone="phone", home_lan_prefix=HOME_LAN, greeters=["laptop"])
        for wrong, key in ((dict(phone=""), "phone"), (dict(home_lan_prefix="192.168.77"), "home_lan_prefix"),
                           (dict(greeters=[]), "greeters"), (dict(quiet_hours=[23]), "quiet_hours"),
                           (dict(handover="shout"), "handover"), (dict(handover="room"), "home_chat"),
                           (dict(period_seconds=0), "period_seconds"), (dict(volume=3), "volume")):
            with self.assertRaisesRegex(ValueError, key):
                self.load(**{**good, **wrong})
        with self.assertRaisesRegex(ValueError, "no settings"):
            welcome.load_settings(Path(sandbox.HOME) / "missing.json")


class WhoGreets(unittest.TestCase):
    """The other greeters answer made-up pings; greet and hand_over are recorded, not run."""

    def arrive(self, me: str, peers: dict[str, str], offline: set[str] = frozenset(),
               home_at_out: tuple[str, ...] = ("laptop", "homeserver")):
        pinged = []

        def ping(node, count, timeout_s):
            pinged.append(node)
            return peers[node]

        with mock.patch.object(welcome, "ping", side_effect=ping), \
                mock.patch.object(welcome, "offline", side_effect=lambda node: node in offline), \
                mock.patch.object(welcome, "greet") as greet, mock.patch.object(welcome, "hand_over") as hand_over:
            welcome.greet_if_mine(settings(), me, 3600, home_at_out)
        return pinged, greet, hand_over

    def test_the_first_greeter_greets_without_asking_anyone(self):
        pinged, greet, hand_over = self.arrive("laptop", {})
        self.assertEqual(pinged, [])
        greet.assert_called_once_with(settings(), 3600, "")
        hand_over.assert_called_once()

    def test_the_server_stays_quiet_while_the_laptop_is_awake_at_home(self):
        _, greet, hand_over = self.arrive("homeserver", {"laptop": "pong from laptop via 192.168.77.5:41641"})
        greet.assert_not_called()
        hand_over.assert_not_called()

    def test_the_server_greets_for_a_laptop_asleep_in_the_bag(self):
        _, greet, _ = self.arrive("homeserver", {"laptop": SILENT}, offline={"laptop"})
        greet.assert_called_once_with(settings(), 3600, "laptop")

    def test_a_laptop_that_went_out_with_the_user_leaves_it_to_the_server(self):
        # It joined the home Wi-Fi first, but it wasn't home when the phone left: the server greets, the laptop doesn't
        _, greet, _ = self.arrive("homeserver", {"laptop": "pong from laptop via 192.168.77.5:41641"},
                                  home_at_out=("homeserver",))
        greet.assert_called_once_with(settings(), 3600, "")
        pinged, greet, _ = self.arrive("laptop", {}, home_at_out=("homeserver",))
        greet.assert_not_called()

    def test_who_is_home_as_the_phone_goes_out(self):
        answers = {"homeserver": "pong from homeserver via 192.168.77.2:41641", "laptop": SILENT}
        with mock.patch.object(welcome, "ping", side_effect=lambda node, count, timeout_s: answers[node]), \
                mock.patch.object(welcome, "offline", return_value=True):
            # The laptop reaches the server at home; the server finds the laptop asleep
            self.assertEqual(welcome.greeters_at_home(settings(), "laptop"), ("laptop",))
            self.assertEqual(welcome.greeters_at_home(settings(), "homeserver"), ("homeserver",))
            answers["homeserver"] = "pong from homeserver via DERP(ams)"  # a laptop on another network
            self.assertFalse(welcome.at_home(settings(), "laptop"))
            self.assertTrue(welcome.at_home(settings(), "homeserver"))  # the last greeter stays home

    def test_a_laptop_awake_elsewhere_or_unclear_is_not_home(self):
        for answer in ("pong from laptop via DERP(fra)", SILENT):  # silent but listed online: unclear, not asleep
            _, greet, _ = self.arrive("homeserver", {"laptop": answer})
            greet.assert_called_once_with(settings(), 3600, "")


class Greeting(unittest.TestCase):
    def setUp(self):
        self.clips = Path(sandbox.HOME) / "clips"
        self.clips.mkdir(exist_ok=True)
        for name in ("welcome-1.wav", "welcome-2.wav", "asleep-1.wav"):
            (self.clips / name).write_bytes(b"")

    def played(self, asleep: str) -> str:
        with mock.patch.object(welcome, "KOKORO_MODELS", Path(sandbox.HOME) / "no-kokoro"), \
                mock.patch.object(welcome.subprocess, "run") as run:
            welcome.greet(settings(clips_dir=self.clips), 3600, asleep)
        return Path(run.call_args.args[0][-1]).name

    def test_a_node_without_the_voice_plays_a_clip(self):
        self.assertTrue(self.played("").startswith("welcome-"))
        self.assertEqual(self.played("laptop"), "asleep-1.wav")
        (self.clips / "asleep-1.wav").unlink()
        self.assertTrue(self.played("laptop").startswith("welcome-"))  # no asleep clips: a plain welcome

    def live(self, call: bool = False, said: int = 0):
        models = Path(sandbox.HOME) / "kokoro"
        models.mkdir(exist_ok=True)
        (models / "kokoro-v1.0.onnx").write_bytes(b"")
        with mock.patch.object(welcome, "KOKORO_MODELS", models), mock.patch.object(routing, "say") as say, \
                mock.patch.object(welcome, "in_call", return_value=call), \
                mock.patch.object(welcome.subprocess, "run") as run:
            say.return_value.wait.return_value = said
            welcome.greet(settings(clips_dir=self.clips), 2 * 3600, "laptop")
        return say, run

    def test_a_node_with_the_voice_speaks_live_as_hands_free(self):
        say, run = self.live()
        say.assert_called_once_with("Welcome home! You were out for 2 hours. laptop is still asleep.")
        run.assert_not_called()

    def test_on_a_call_or_when_talkback_fails_a_clip_plays_here(self):
        for case in (dict(call=True), dict(said=1)):
            _, run = self.live(**case)
            self.assertEqual(Path(run.call_args.args[0][-1]).name, "asleep-1.wav", case)


class Handover(unittest.TestCase):
    """The arrival message goes through routing.deliver into a fake terminal: what would be typed is checked."""

    def setUp(self):
        for path in (LAST, LISTEN, AWAY):
            path.unlink(missing_ok=True)
        self.chat = Speaker(HOME_CHAT, "claude", "home", Tab("tmux", "%9"))

    def tearDown(self):
        AWAY.unlink(missing_ok=True)

    def hand_over(self, handover: str, found: bool = True, running: bool = True, call: bool = False):
        terms = mock.Mock()
        terms.agent_running.return_value = True
        terms.type_line.return_value = True
        crew = [self.chat] if found else []
        with mock.patch.object(routing, "recent_speakers", return_value=crew) as find, \
                mock.patch.object(routing, "reachable", return_value=running), \
                mock.patch.object(routing, "place", return_value=""), \
                mock.patch.object(routing, "claude_asking", return_value=""), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch.object(routing, "say"), \
                mock.patch.object(welcome, "in_call", return_value=call):
            welcome.hand_over(settings(handover=welcome.Handover(handover), home_chat="claude in home"), 7200)
        return find, terms

    def test_room_types_the_arrival_message_and_leaves_routing_to_its_briefing(self):
        _, terms = self.hand_over("room")
        typed = terms.type_line.call_args.args[1]
        self.assertTrue(typed.startswith("[henchline · arrival] The user just came home after 2 hours out"), typed)
        self.assertIn("Brief them out loud with talkback", typed)
        # Replies follow the Home chat when its briefing speaks (Speaker.remember), no window opens before it
        self.assertFalse(LAST.exists() or LISTEN.exists())

    def test_an_arrival_switches_away_off_through_the_same_switch_as_the_phone(self):
        AWAY.parent.mkdir(parents=True, exist_ok=True)
        AWAY.touch()
        with mock.patch.object(welcome, "set_away", wraps=welcome.set_away) as switch:
            welcome.arrived()
            welcome.arrived()  # already off: nothing to switch
        switch.assert_called_once_with(False)
        self.assertFalse(AWAY.exists())

    def test_a_workspace_that_only_contains_the_name_is_not_the_home_chat(self):
        self.chat = Speaker(HOME_CHAT, "claude", "henchline-home", Tab("tmux", "%9"))
        _, terms = self.hand_over("room")
        terms.type_line.assert_not_called()

    def test_a_newer_agent_in_a_similar_workspace_does_not_hide_the_home_chat(self):
        newer = Speaker("claude-88888888-8888-4888-8888-888888888888", "claude", "henchline-home", Tab("tmux", "%8"))
        newer.at, self.chat.at = 2.0, 1.0
        with mock.patch.object(routing, "recent_speakers", return_value=[newer, self.chat]), \
                mock.patch.object(routing, "reachable", return_value=True):
            self.assertIs(routing.find_by_name("claude in home", exact=True), self.chat)
            self.assertIs(routing.find_by_name("claude in home"), newer)  # remind --to keeps its loose match

    def test_phone_asks_the_home_chat_to_ring_and_leaves_hands_free_alone(self):
        _, terms = self.hand_over("phone")
        typed = terms.type_line.call_args.args[1]
        self.assertTrue(typed.startswith("[henchline · arrival] "))
        self.assertIn("Ring them with handsfree ring", typed)
        self.assertFalse(LAST.exists())

    def test_no_home_chat_running_or_a_call_up_means_greet_only(self):
        for case in (dict(found=False), dict(running=False), dict(call=True)):
            _, terms = self.hand_over("room", **case)
            terms.type_line.assert_not_called()
            self.assertFalse(LAST.exists() or LISTEN.exists(), case)

    def test_none_does_nothing(self):
        find, terms = self.hand_over("none")  # find: who has spoken lately, never even asked
        find.assert_not_called()
        terms.type_line.assert_not_called()


class ArrivalTag(unittest.TestCase):
    def test_a_script_message_is_never_a_slash_command_or_the_users(self):
        terms = mock.Mock()
        terms.agent_running.return_value = True
        terms.type_line.return_value = True
        chat = Speaker(HOME_CHAT, "claude", "home", Tab("tmux", "%9"))
        with mock.patch.object(routing, "place", return_value=""), \
                mock.patch.object(routing, "claude_asking", return_value=""), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch.object(routing, "is_command", return_value=True):
            self.assertTrue(routing.deliver("/compact", routing.Heard.ARRIVAL, to=chat, sender=""))
            self.assertTrue(routing.deliver("/compact", routing.Heard.ARRIVAL, to=chat, sender="someone"))
        self.assertEqual([c.args[1] for c in terms.type_line.call_args_list],
                         ["[henchline · arrival] /compact"] * 2)

    def test_a_refused_arrival_is_not_said_in_the_room(self):
        with mock.patch.object(routing, "last_speaker", return_value=None), mock.patch.object(routing, "say") as say:
            self.assertFalse(routing.deliver_words("hello", routing.Heard.ARRIVAL, sender=""))
        say.assert_not_called()

    def test_find_by_name_reads_agent_in_workspace(self):
        with mock.patch.object(routing, "find", return_value=None) as find:
            routing.find_by_name("cursor in physical health")
            routing.find_by_name("codex")
        self.assertEqual([c.args for c in find.call_args_list],
                         [("cursor", "physical health", False), ("codex", None, False)])


class Start(unittest.TestCase):
    def test_a_node_missing_from_greeters_refuses_to_start(self):
        with mock.patch.object(welcome, "load_settings", return_value=settings()), \
                mock.patch.object(welcome, "machine_name", return_value="Kitchen-Pi"), \
                mock.patch.object(welcome.shutil, "which", return_value="/usr/bin/tailscale"), \
                mock.patch.object(welcome.sys, "argv", ["welcome_home.py"]):
            with self.assertRaisesRegex(SystemExit, "kitchen-pi"):
                welcome.main()

    def run_loop(self, me: str, phone: list[str], laptop: str, suspend_after: int = -1,
                 quiet: bool = False) -> mock.Mock:
        """main()'s loop over a scripted phone, one answer per look, 30 s apart, until the script ends. suspend_after:
        the node is suspended for an hour after that look (the wall clock jumps, the monotonic one doesn't)."""
        from voice.state import STATE
        (STATE / "welcome-home.json").unlink(missing_ok=True)
        answers = iter(phone)
        clock = [1_000_000.0]
        asleep = [0.0]  # wall-clock time spent suspended
        looks = [0]

        def ping(node, count, timeout_s):
            if node == "100.64.0.20":
                return next(answers)
            return {"laptop": laptop, "homeserver": "pong from homeserver via 192.168.77.2:41641"}[node]

        def sleep(seconds):
            clock[0] += seconds
            looks[0] += 1
            if looks[0] - 1 == suspend_after:
                asleep[0] += 3600
            if looks[0] >= len(phone):
                raise StopIteration  # the script has run out

        with mock.patch.object(welcome, "load_settings", return_value=settings()), \
                mock.patch.object(welcome, "machine_name", return_value=me), \
                mock.patch.object(welcome.sys, "argv", ["welcome_home.py"]), \
                mock.patch.object(welcome, "ping", side_effect=ping), \
                mock.patch.object(welcome, "offline", side_effect=lambda node: laptop == SILENT), \
                mock.patch.object(welcome, "in_quiet_hours", return_value=quiet), \
                mock.patch.object(welcome.time, "time", side_effect=lambda: clock[0] + asleep[0]), \
                mock.patch.object(welcome.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(welcome.shutil, "which", return_value="/usr/bin/tailscale"), \
                mock.patch.object(welcome.time, "sleep", side_effect=sleep), \
                mock.patch.object(welcome, "greet") as greet, mock.patch.object(welcome, "hand_over"):
            with self.assertRaises(StopIteration):
                welcome.main()
        return greet

    def test_an_afternoon_out_end_to_end(self):
        afternoon = [AT_HOME, RELAYED, RELAYED] + [ELSEWHERE] * 60 + [AT_HOME, AT_HOME]  # out from look 1 to 64
        # The laptop left at home, awake: it greets, the server doesn't
        laptop_home = "pong from laptop via 192.168.77.5:41641"
        self.assertEqual(self.run_loop("laptop", afternoon, laptop_home).call_args.args[1:], (63 * PERIOD, ""))
        self.run_loop("homeserver", afternoon, laptop_home).assert_not_called()
        # The laptop asleep in the bag: the server greets and says so
        self.assertEqual(self.run_loop("homeserver", afternoon, SILENT).call_args.args[1:], (63 * PERIOD, "laptop"))
        # The laptop left at home, suspended for an hour: woken with the phone still out it greets, woken with the
        # phone already home (the server greeted meanwhile) it doesn't
        script = afternoon[:-2] + [ELSEWHERE] * 3 + [AT_HOME, AT_HOME]
        self.run_loop("laptop", script, laptop_home, suspend_after=62).assert_called_once()
        self.run_loop("laptop", script, laptop_home, suspend_after=65).assert_not_called()
        # Away (set on the phone on the way out) goes off at the arrival, in quiet hours too, but not for a short trip
        for script, quiet, stays in ((afternoon, False, False), (afternoon, True, False),
                                     ([RELAYED, RELAYED, AT_HOME, AT_HOME], False, True)):
            AWAY.parent.mkdir(parents=True, exist_ok=True)
            AWAY.touch()
            self.run_loop("homeserver", script, SILENT, quiet=quiet)
            self.assertEqual(AWAY.exists(), stays, (len(script), quiet))
        AWAY.unlink(missing_ok=True)
        # A short trip to the shop: nobody
        self.run_loop("homeserver", [RELAYED, RELAYED, AT_HOME, AT_HOME], SILENT).assert_not_called()

    def test_a_settings_mistake_exits_with_its_own_status(self):
        with mock.patch.object(welcome, "load_settings", side_effect=ValueError("phone must be a non-empty string")), \
                mock.patch.object(welcome.sys, "argv", ["welcome_home.py"]), mock.patch("sys.stderr"):
            self.assertEqual(welcome.main(), welcome.EXIT_NO_RESTART)


if __name__ == "__main__":
    unittest.main()
