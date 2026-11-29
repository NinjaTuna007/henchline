#!/usr/bin/env -S sh -c 'exec "$HOME/.local/share/henchline/venv/bin/python3" -E -s "$0" "$@"'
"""Say "welcome home" when the user's phone comes home, then (if set) hand them over to a standing Home chat.

    welcome_home.py            the watch itself (welcome-home.service runs it)

Settings: ~/.config/henchline/welcome-home.json (welcome/README.md shows every key).

Detection. Every period_seconds this node asks Tailscale how it reaches the phone: a path via the home LAN
(home_lan_prefix, an address prefix) means home; via a relay (DERP) or another address means out; no answer (a phone
asleep on the Wi-Fi) changes nothing. Out needs two out answers in a row (a phone on the home Wi-Fi answers through a
relay now and then); an arrival is two home answers in a row after that, and is greeted only after out_minutes out
and outside quiet_hours. The last greeter in the list is the one that stays at home; any other node counts a home
answer only while that one answers it over the home LAN too (a laptop on another network with the same addresses,
the phone beside it, is not at home; that answer then counts as none). A node that was suspended or off and then
finds the phone home forgets the outing: another node may already have greeted it.

Which node greets. `greeters` lists tailnet names in order. When the phone goes out, each node notes which greeters
up to itself are at home; at the arrival a node greets only if it was itself at home then, and no node before it
that was at home then is awake at home now (it answers a ping straight over the home LAN). So the laptop left at
home greets, and when it went out with the user, or comes home asleep in the bag, the home server does. The nodes
share nothing but Tailscale: a node asleep when the phone left that wakes before it comes back may greet as well.

Greeting. With Henchline's voice installed (the Kokoro model) and no phone call up (talkback would play it into the
call), a live line in hands-free's own voice, which never takes the user's replies; otherwise, or when talkback
fails, a random clip from `clips_dir` with aplay. asleep-*.wav clips (or the live line's "<node> is still asleep") when
a node before this one is clearly asleep: no answer, and Tailscale lists it offline.

Handover (`handover`, needs hands-free on this node): `room` types an arrival message, tagged [henchline · arrival],
into the Home chat (`home_chat`, "AGENT in WORKSPACE" as `handsfree remind --to` names one, the workspace matched
whole), asking it to brief the user out loud. When its briefing is said, hands-free's replies go to it and its reply
window opens, as after any agent's clip (no window before it: talk in the room meant for nobody would be typed in).
`phone`: the same message asks it to ring the user and brief them on the call (its own `handsfree ring`, once its
briefing is ready), or text them. A Home chat that isn't running, or a phone call already up, leaves the greeting
alone. Any confirmed arrival (out for out_minutes, then home) switches Away off on this node first: the user is
home, and the Home chat's talkback would otherwise stay quiet.
"""

from __future__ import annotations

import datetime
import json
import random
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "handsfree/core"), str(REPO)]  # routing (hands-free's core/), and voice/ and call/

from call.host_config import machine_name  # noqa: E402
from voice.state import AWAY, KOKORO_MODELS, STATE, in_call, read_json, set_away, write_json  # noqa: E402

SETTINGS = Path.home() / ".config/henchline/welcome-home.json"
WATCH = STATE / "welcome-home.json"  # when the phone went out, who was home then, when this node last looked
OUT = re.compile(r"via (DERP|\d+\.\d+\.\d+\.\d+:)")  # a relay, or a direct path; the home LAN is checked first
CONFIRM_LOOKS = 2  # answers in a row that make an outing or an arrival: one relay answer from a phone at home is
                   # not out, one home answer could be a phone dozing on the Wi-Fi
MAX_MISSED_LOOKS = 4  # more periods than this since the last look, at start: this node was off
PHONE_PING = (1, 5)  # count, seconds: one ping, as the home server's script always did
GREETER_PING = (3, 3)  # count, seconds: a few, as the first pong to a just-woken peer often goes through a relay
STATUS_WAIT_S = 10  # `tailscale status --json`, local: anything slower means tailscaled is stuck
SAY_WAIT_S = 30  # talkback only queues the line; it returns well within this
CLIP_PLAY_S = 60  # the longest a welcome clip may play
EXIT_NO_RESTART = 2  # a settings mistake, or no tailscale: the unit doesn't restart on it (RestartPreventExitStatus)


class Handover(str, Enum):
    NONE = "none"  # greet only
    ROOM = "room"  # the Home chat briefs out loud here, the user answers hands-free
    PHONE = "phone"  # the Home chat rings (or texts) the user's phone


class Seen(Enum):
    HOME = "home"
    OUT = "out"
    NO_ANSWER = "no answer"


class Peer(Enum):
    AT_HOME = "awake at home"
    ASLEEP = "asleep"
    ELSEWHERE = "elsewhere or unclear"


@dataclass(frozen=True)
class Settings:
    phone: str  # the phone's tailnet address or name
    home_lan_prefix: str  # the home LAN's address prefix, as Tailscale shows a direct path: "192.168.1."
    greeters: tuple[str, ...]  # tailnet names, first choice first, lower case
    out_minutes: float = 20
    quiet_hours: tuple[int, int] = (23, 7)  # no greeting from the first hour until the second
    period_seconds: float = 30
    clips_dir: Path = Path.home() / ".local/share/welcome-home"
    handover: Handover = Handover.NONE
    home_chat: str = ""


def load_settings(path: Path = SETTINGS) -> Settings:
    """The settings file, checked: a missing or wrong key raises ValueError naming it and what it wants."""
    try:
        raw = json.loads(path.read_text())
    except OSError:
        raise ValueError(f"no settings in {path}: see welcome/README.md") from None
    except ValueError as error:
        raise ValueError(f"{path} isn't JSON: {error}") from None
    unknown = set(raw) - set(Settings.__dataclass_fields__)
    if unknown:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
    for key in ("phone", "home_lan_prefix"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise ValueError(f"{path}: {key} must be a non-empty string")
    if not raw["home_lan_prefix"].strip().endswith("."):  # "192.168.1" would also match 192.168.10.x
        raise ValueError(f'{path}: home_lan_prefix must be an address prefix ending in a dot, like "192.168.1."')
    greeters = raw.get("greeters")
    if not isinstance(greeters, list) or not greeters or not all(isinstance(g, str) and g.strip() for g in greeters):
        raise ValueError(f"{path}: greeters must be a list of tailnet names, first choice first")
    quiet = raw.get("quiet_hours", list(Settings.quiet_hours))
    if not (isinstance(quiet, list) and len(quiet) == 2 and all(isinstance(h, int) and 0 <= h <= 23 for h in quiet)
            and quiet[0] != quiet[1]):
        raise ValueError(f"{path}: quiet_hours must be two different hours, [23, 7]")
    try:
        handover = Handover(raw.get("handover", Handover.NONE.value))
    except ValueError:
        raise ValueError(f"{path}: handover must be one of {[h.value for h in Handover]}") from None
    home_chat = str(raw.get("home_chat", "")).strip()
    if handover is not Handover.NONE:
        import routing  # also the check that this node has hands-free, at start rather than at an arrival
        if len(routing.AGENT_IN.split(home_chat, maxsplit=1)) != 2:
            raise ValueError(f'{path}: handover {handover.value} needs home_chat as "AGENT in WORKSPACE", '
                             'e.g. "claude in home"')
    numbers = {}
    for key in ("out_minutes", "period_seconds"):
        value = raw.get(key, getattr(Settings, key))
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"{path}: {key} must be a positive number")
        numbers[key] = float(value)
    return Settings(
        phone=raw["phone"].strip(),
        home_lan_prefix=raw["home_lan_prefix"].strip(),
        greeters=tuple(g.strip().lower() for g in greeters),
        out_minutes=numbers["out_minutes"],
        quiet_hours=(quiet[0], quiet[1]),
        period_seconds=numbers["period_seconds"],
        clips_dir=Path(str(raw.get("clips_dir", Settings.clips_dir))).expanduser(),
        handover=handover,
        home_chat=home_chat,
    )


def log(message: str) -> None:
    print(f"{datetime.datetime.now():%F %T} {message}", flush=True)  # the journal of welcome-home.service


def path_seen(ping_output: str, home_lan_prefix: str) -> Seen:
    """What one `tailscale ping` says about where the pinged node is, from this node."""
    if f"via {home_lan_prefix}" in ping_output:
        return Seen.HOME
    return Seen.OUT if OUT.search(ping_output) else Seen.NO_ANSWER


_ping_errors_told: set[str] = set()  # each tailscale complaint goes in the journal once, not every period


def ping(node: str, count: int, timeout_s: int) -> str:
    """`tailscale ping` output ('' when it hangs). With count > 1 it stops at the first direct pong."""
    try:
        done = subprocess.run(["tailscale", "ping", "-c", str(count), "--timeout", f"{timeout_s}s", node],
                              capture_output=True, text=True, timeout=count * timeout_s + STATUS_WAIT_S)
    except subprocess.TimeoutExpired:
        return ""
    complaint = done.stderr.strip().splitlines()[:1]  # tailscaled down says so here; a silent phone too, once
    if complaint and complaint[0] not in _ping_errors_told:
        _ping_errors_told.add(complaint[0])
        log(f"tailscale ping {node}: {complaint[0]}")
    return done.stdout


def offline(node: str) -> bool:
    """Tailscale lists exactly one peer by that name (as machine_name spells it: MagicDNS, else its host name), and it
    is offline."""
    try:
        status = json.loads(subprocess.run(["tailscale", "status", "--json"],
                                           capture_output=True, text=True, timeout=STATUS_WAIT_S).stdout)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return False
    peers = [p for p in (status.get("Peer") or {}).values()
             if node in (str(p.get("DNSName") or "").split(".")[0].lower(), str(p.get("HostName") or "").lower())]
    return len(peers) == 1 and peers[0].get("Online") is False


def locate_greeter(node: str, home_lan_prefix: str) -> Peer:
    """Pings another greeter: asleep only when it is clearly so (no pong, and Tailscale lists it offline)."""
    output = ping(node, *GREETER_PING)
    if path_seen(output, home_lan_prefix) is Seen.HOME:
        return Peer.AT_HOME
    return Peer.ASLEEP if "pong" not in output and offline(node) else Peer.ELSEWHERE


@dataclass
class Watch:
    """Where the phone has been, from this node's looks. out_since is 0 while the phone is home (or unknown)."""

    out_since: float = 0.0
    home_at_out: tuple[str, ...] = ()  # the greeters (up to this node) at home when the phone went out
    looked_at: float = 0.0  # the last look, answered or not (wall clock, kept across a restart)
    slept: bool = False  # this node was suspended or off during the outing: the next answer decides whether it holds
    out_streak: int = 0
    home_streak: int = 0
    first_out: float = 0.0

    def look(self, seen: Seen, now: float, slept: bool) -> float | None:
        """One look's answer; slept: this node was suspended or off since the last look. Returns the seconds the
        phone was out when this look confirms it is home again."""
        if slept:
            self.slept, self.out_streak, self.home_streak = bool(self.out_since), 0, 0
        self.looked_at = now
        if seen is Seen.NO_ANSWER:  # an asleep phone says nothing about where it is
            return None
        if self.slept:
            self.slept = False
            if seen is Seen.HOME:
                # Back while this node slept: another node may have greeted it already, so it is not greeted again
                self.out_since = 0.0
                return None
        if seen is Seen.OUT:
            self.home_streak, self.out_streak = 0, self.out_streak + 1
            if self.out_streak == 1:
                self.first_out = now
            if self.out_streak >= CONFIRM_LOOKS and not self.out_since:
                self.out_since = self.first_out
                log("phone out")
            return None
        self.out_streak, self.home_streak = 0, self.home_streak + 1
        if self.home_streak < CONFIRM_LOOKS or not self.out_since:
            return None
        gone, self.out_since = now - self.out_since, 0.0
        return gone


def in_quiet_hours(hour: int, quiet_hours: tuple[int, int]) -> bool:
    start, end = quiet_hours
    return start <= hour < end if start < end else hour >= start or hour < end


def spoken_time(seconds: float) -> str:
    """"40 minutes", "2 hours", "1 hour 20 minutes"."""
    hours, minutes = divmod(round(seconds / 60), 60)
    parts = ([f"{hours} hour{'s' * (hours != 1)}"] if hours else []) \
        + ([f"{minutes} minute{'s' * (minutes != 1)}"] if minutes else [])
    return " ".join(parts) or "a minute"


def say_live(line: str) -> bool:
    """The line queued for talkback in hands-free's own voice; False when talkback didn't take it."""
    import routing
    try:
        speaking = routing.say(line)
    except OSError:  # talkback's command missing beside its model
        return False
    try:
        return speaking.wait(timeout=SAY_WAIT_S) == 0
    except subprocess.TimeoutExpired:
        speaking.kill()
        return False


def greet(settings: Settings, gone_s: float, asleep: str) -> None:
    """Live in hands-free's voice where Henchline's voice is installed, else a clip. asleep: a greeter before this
    one that is clearly asleep ('' if none)."""
    if (KOKORO_MODELS / "kokoro-v1.0.onnx").exists() and not in_call():
        line = f"Welcome home! You were out for {spoken_time(gone_s)}."
        line += f" {asleep} is still asleep." if asleep else ""
        if say_live(line):
            log(f"welcome: {line}")
            return
        log("talkback didn't take the greeting: a clip instead")
    clips = sorted(settings.clips_dir.glob("asleep-*.wav")) if asleep else []
    clips = clips or sorted(settings.clips_dir.glob("welcome-*.wav"))
    if not clips:
        log(f"no welcome-*.wav clips in {settings.clips_dir}: nothing said")
        return
    clip = random.choice(clips)
    log(f"welcome: {clip.name}" + (f" ({asleep} asleep)" if asleep else ""))
    try:
        subprocess.run(["aplay", "-q", str(clip)], timeout=CLIP_PLAY_S)
    except (subprocess.TimeoutExpired, OSError) as error:  # no aplay, or a stuck sound card: the watch goes on
        log(f"couldn't play {clip.name}: {error}")


def arrival_words(handover: Handover, gone_s: float) -> str:
    """What the Home chat is asked to do (the tag goes in front when it is typed)."""
    brief = ("a briefing of about a minute: what finished or failed while they were out, decisions waiting for them, "
             "open reminders, then ask if they want anything.")
    if handover is Handover.ROOM:
        return (f"The user just came home after {spoken_time(gone_s)} out and was greeted. Brief them out loud with "
                f"talkback, {brief} Their answer comes back hands-free.")
    return (f"The user just came home after {spoken_time(gone_s)} out and was greeted. Ring them with handsfree ring "
            f"once you're ready and give them {brief} If the ring says they're away or don't answer, text it instead.")


def hand_over(settings: Settings, gone_s: float) -> None:
    """The arrival message into the Home chat. Hands-free's replies follow it once its briefing is said (its clip
    points them there, as any agent's does, and keeps a call's pinned agent)."""
    if settings.handover is Handover.NONE:
        return
    if in_call():  # the user is already talking to an agent: the greeting is enough
        log("a phone call is up: no handover")
        return
    import routing
    # The workspace whole: "home" must not find a newer agent in henchline-home and ask it to brief the user
    home_chat = routing.find_by_name(settings.home_chat, exact=True)
    if home_chat is None or not routing.reachable(home_chat):
        log(f"the Home chat ({settings.home_chat}) isn't running: greeted only")
        return
    # A script's words (sender ""), never the user's: tagged [henchline · arrival], never typed as a slash command
    words = arrival_words(settings.handover, gone_s)
    delivery = routing.deliver(words, routing.Heard.ARRIVAL, to=home_chat, sender="")
    if not delivery:
        log(f"the arrival message didn't reach {home_chat.spoken()}: {delivery.why}")
        return
    log(f"arrival message to {home_chat.spoken()} ({settings.handover.value})")


def at_home(settings: Settings, me: str) -> bool:
    """This node is at home: it is the last greeter (the one that stays home), or that one answers it over the home
    LAN."""
    anchor = settings.greeters[-1]
    return me == anchor or locate_greeter(anchor, settings.home_lan_prefix) is Peer.AT_HOME


def greeters_at_home(settings: Settings, me: str) -> tuple[str, ...]:
    """The greeters up to this node that are at home now, noted when the phone goes out."""
    before = settings.greeters[:settings.greeters.index(me)]
    home = tuple(n for n in before if locate_greeter(n, settings.home_lan_prefix) is Peer.AT_HOME)
    return home + ((me,) if at_home(settings, me) else ())


def greet_if_mine(settings: Settings, me: str, gone_s: float, home_at_out: tuple[str, ...]) -> None:
    """A greeted arrival, by this node if it stayed home and no greeter before it that stayed home is awake at home
    now. Every node judges the same two facts, so one greets: the laptop that went out with the user doesn't, the
    server doesn't wait for it."""
    if me not in home_at_out:
        log("this node wasn't at home when the phone went out: a greeter that was greets")
        return
    asleep = ""
    for node in settings.greeters[:settings.greeters.index(me)]:
        state = locate_greeter(node, settings.home_lan_prefix)
        if state is Peer.AT_HOME and node in home_at_out:
            log(f"{node} is awake at home and greets")
            return
        if state is Peer.ASLEEP and not asleep:
            asleep = node
    greet(settings, gone_s, asleep)
    hand_over(settings, gone_s)


def arrived() -> None:
    """The user is home, so not away: Away (set on the phone when they left) goes off on this node, as if they had
    switched it off, so the Home chat may speak and hands-free listens again. Also in quiet hours, greeted or not."""
    if AWAY.exists():
        set_away(False)
        log("home: Away is off")


def save(watch: Watch) -> None:
    write_json(WATCH, {"out_since": watch.out_since, "home_at_out": list(watch.home_at_out),
                       "looked_at": watch.looked_at})


def main() -> int:
    if {"-h", "--help"} & set(sys.argv[1:]):
        print(__doc__)
        return 0
    try:
        settings = load_settings()
    except ValueError as error:
        print(error, file=sys.stderr)
        return EXIT_NO_RESTART
    if shutil.which("tailscale") is None:
        print("welcome home needs tailscale on this node", file=sys.stderr)
        return EXIT_NO_RESTART
    me = machine_name().lower()
    if me not in settings.greeters:  # also while tailscale isn't up yet (the hostname then): tried again
        sys.exit(f"this node ({me}) isn't in greeters {list(settings.greeters)}: add it to {SETTINGS} where it "
                 "should come in the order")
    saved = read_json(WATCH)
    watch = Watch(
        out_since=float(saved.get("out_since", 0)),
        home_at_out=tuple(saved.get("home_at_out", ())),
        looked_at=float(saved.get("looked_at", 0)),
    )
    log(f"watching for the phone as {me} ({settings.greeters.index(me) + 1} of {len(settings.greeters)} greeters)")
    # Off for a while (a reboot, a stopped service) counts as asleep; a quick restart doesn't
    slept = bool(watch.looked_at) and time.time() - watch.looked_at > MAX_MISSED_LOOKS * settings.period_seconds
    while True:
        wall, steady = time.time(), time.monotonic()
        seen = path_seen(ping(settings.phone, *PHONE_PING), settings.home_lan_prefix)
        if seen is Seen.HOME and not at_home(settings, me):
            # The phone beside this node on some other network, or the home server down: unknown, not out (an outing
            # made up while the server reboots would end in a greeting for someone who never left)
            seen = Seen.NO_ANSWER
        was_out = watch.out_since
        gone = watch.look(seen, wall, slept)
        if watch.out_since and not was_out:
            watch.home_at_out = greeters_at_home(settings, me)
            log(f"at home as it went out: {', '.join(watch.home_at_out) or 'none of the greeters up to this one'}")
        save(watch)  # before greeting: a crash while greeting must not greet again at every restart
        if gone is not None:
            log(f"phone home after {gone / 60:.0f} min out")
            if gone >= settings.out_minutes * 60:
                arrived()
                if not in_quiet_hours(datetime.datetime.now().hour, settings.quiet_hours):
                    greet_if_mine(settings, me, gone, watch.home_at_out)
        time.sleep(settings.period_seconds)
        # The monotonic clock stops while suspended and the wall clock doesn't: their gap is time spent asleep, not
        # this loop's own slow pings
        slept = (time.time() - wall) - (time.monotonic() - steady) > settings.period_seconds


if __name__ == "__main__":
    sys.exit(main())
