"""The files push-to-talk, talkback and hands-free share, and what is in them.

Every name under ~/.local/state/ptt, and every shared data path, lives here
and is read from here; no tool spells a path of its own. The state files
carry state, never the user's words. Standard library only: doctor.py,
running on the system Python, reads these names too.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import time
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path

from voice.desktop import Tab

STATE = Path.home() / ".local/state/ptt"

# Push-to-talk (and hands-free, which records the same way)
PHASE = STATE / "phase"  # recording / transcribing / idle, and who wrote it
TARGET = STATE / "target"  # whether the last paste went to an agent window
PTT_LOG = STATE / "ptt.log"
PTT_WAV = STATE / "utterance.wav"  # the recording, deleted once transcribed
VOICE_BASELINE = STATE / "voice.json"  # the user's usual loudness and pitch, for tone marks

# Talkback
TALKBACK_ON = STATE / "talkback"  # agents speak while this exists
SPOOL = STATE / "talkback.queue"  # one JSON clip per file, oldest first
HOLDS = STATE / "talkback.holds"  # one file per session whose clips wait
LOCK = STATE / "talkback.lock"  # the one worker holds it
WORKER_PID = STATE / "talkback.pid"
PLAYING = STATE / "talkback.playing"
SOUNDING = STATE / "talkback.sounding"  # {"clip", "at"}: kept apart so older readers of PLAYING never see a new key
LAST = STATE / "talkback.last"  # the agent a hands-free reply goes to
SPEAKERS = STATE / "talkback.speakers"  # every agent heard lately, one file each
RENAMED = STATE / "talkback.renamed.json"  # {old key: new key}: an agent found running, then heard under its own
TALKBACK_LOG = STATE / "talkback.log"

# Hands-free
HANDSFREE_ON = STATE / "handsfree"
ANNOUNCE = STATE / "handsfree.announce"  # set by `handsfree on`: say so once
PAUSE = STATE / "handsfree.pause"  # e.g. while wake-word samples are recorded
LISTEN = STATE / "handsfree.listen"  # keep the reply window open until this time
CLOSE = STATE / "handsfree.close"  # end the reply window now
HANDSFREE_LOG = STATE / "handsfree.log"
HANDSFREE_WAV = STATE / "handsfree.wav"  # a turn being transcribed, deleted after

# A phone call (call/): while CALL exists, hands-free hears PHONE_MIC and talkback plays into PHONE_SPEAKER
CALL = STATE / "call"
CALL_PUSH = STATE / "call.push"  # exists while the call page's talk button is held
CALL_INTERRUPT = STATE / "call.interrupt"  # the call's send button was held: the next spoken turn cuts in
CALL_CUT_IN = STATE / "call.cut-in"  # "1" or "0" when chosen on the call; absent: Cursor cuts in, others wait
CALL_BUTTON_ONLY = STATE / "call.button-only"  # in a noisy place: only the talk button gets in, nothing else
CALL_STAY_ON = STATE / "call.stay-on"  # an open line kept as long as the user likes: no "are you still there?"
CALL_CHECK = STATE / "call.check"  # the next call starts on check-on-me (a wake-up, or an answer is needed)
# Away (the user's wish, 2026-11-17): on another call, or with other people. Hands-free stops listening and talkback
# texts the phone instead of speaking at the laptop; push-to-talk works as ever. A call ends it
AWAY = STATE / "away"
VOICE_CHOICE = STATE / "voices.json"  # how the agents sound: each its own, one voice, or a surprise pick
CLAUDE_MODE = STATE / "claude-mode"  # a plan-chip press, until Claude's own log catches up
CALL_SOUND = STATE / "call.sound"  # the phone's sound on a call: {"sound": clear/call, "out": speaker/..., "aec": bool}
CALL_SILENT = STATE / "call.no-audio"  # the phone's mic stopped arriving mid-call (a dropped line): talkback waits
# The phone's connection broke mid-call (not a hang-up): {"since": when its mic last arrived, "until": the end of the
# phone's reconnect window}. Talkback keeps what the drop cut and says it again when the line is back, or texts it
# once the window passes (the user's catch in a lift, 2026-11-22)
CALL_DROPPED = STATE / "call.dropped"
REJOIN = 35.0  # seconds a dropped call may come back: the phone retries for 30 s
# The phone's own speech-to-text on a call (when the line is bad): which Ears hear the user, as its value. The call
# server writes it from the phone's {"ear"}, only for a phone that can listen itself. Hands-free opens no turns while
# it says Ears.PHONE
CALL_EAR = STATE / "call.ear"
# When the phone last took the ears, and from when it has the words (the earliest audio it decodes): "<took> <from>",
# both time.monotonic() (one clock here). One number alone is both: the phone has nothing from before it took them
CALL_EAR_SINCE = STATE / "call.ear.since"
# When the laptop's last call turn that it keeps (delivers) finished recording (time.monotonic()): a phone taking the
# ears is told to start hearing after it, so that turn isn't delivered twice
CALL_LAPTOP_HEARD = STATE / "call.laptop-heard"
# When the phone's audio paused (time.monotonic()) while the phone was ready to take the turn over: a laptop turn
# that saw it waits a moment before it is delivered, and is dropped if the phone takes the ears meanwhile
CALL_GAP = STATE / "call.gap"
LINE_DOWN_HOLD = 180.0  # seconds a phone that listens itself stays on a call with no connection at all, then hangs up


def phone_listens(calling: bool | None = None) -> bool:
    """On a call, the phone hears the user itself (its speech-to-text), not the laptop. `calling`: in_call(),
    when the caller knows it already."""
    try:
        said = CALL_EAR.read_text().strip()
    except OSError:
        return False
    return said == Ears.PHONE.value and (in_call() if calling is None else calling)


# Seconds at most the phone's audio spends here between the call server handing it to pacat and the null sink
# playing it (pacat's own buffer at --latency-msec=60, and the sound server's): a bound, with room to spare
LAPTOP_AUDIO_PATH = 0.3


def gap_since(started: float) -> bool:
    """The phone's audio paused for a takeover at or after `started` (time.monotonic(), when the turn's first audio
    played here). The pause is stamped as the phone's last audio *arrived* (the call server), which plays up to
    LAPTOP_AUDIO_PATH later: a turn that began on the very last audio before the pause still saw it."""
    found = _read_float(CALL_GAP)
    return found is not None and found >= started - LAPTOP_AUDIO_PATH


def ears_taken() -> tuple[float, float] | None:
    """(when the phone last took the ears, from when it has the words), time.monotonic(); None if it never did."""
    try:
        numbers = [float(part) for part in CALL_EAR_SINCE.read_text().split()]
    except (OSError, ValueError):
        return None
    if not numbers or len(numbers) > 2:
        return None
    return numbers[0], numbers[-1]  # one number alone: the words from when it took them


def note_laptop_heard(until: float) -> None:
    """A call turn the laptop keeps finished recording at `until` (time.monotonic(), when the last audio it heard
    played on the null sink, not when it was read: hands-free may read behind)."""
    try:
        CALL_LAPTOP_HEARD.write_text(f"{until:.6f}")
    except OSError:  # the phone may then hear that turn again: a duplicate, never words lost
        pass


def laptop_heard_until() -> float | None:
    """When the laptop's last kept call turn finished recording (time.monotonic()); None if none, or from before a
    reboot."""
    found = _read_float(CALL_LAPTOP_HEARD)
    return found if found is not None and found <= time.monotonic() + 0.01 else None


def phone_took_ears_since(started: float, calling: bool | None = None) -> bool:
    """The phone has the words of a turn that began at `started` (time.monotonic()): it took the ears at or after
    then (and may have handed them back since), or hears the user now, AND it has the audio from at or before then.
    A takeover whose words start after the turn did leaves the turn to the laptop: a duplicate beats words lost."""
    found = ears_taken()
    if found is None:
        return False
    took, words_from = found
    # Not past now (give or take its last written decimal): one from before a reboot (the clock started again)
    # says nothing about this turn
    if took > time.monotonic() + 0.01:
        return False
    return words_from <= started and (started <= took or phone_listens(calling))


def line_dropped(now: float | None = None) -> dict | None:
    """The dropped call's marker while its reconnect window is open, else None."""
    found = read_json(CALL_DROPPED)
    try:
        return found if float(found["until"]) > (time.time() if now is None else now) else None
    except (KeyError, TypeError, ValueError):
        return None


def silent_since() -> float | None:
    """When the call's line went quiet (the phone's mic last arrived), for a drop or a silence; None if unknown."""
    dropped = read_json(CALL_DROPPED)
    for value in (dropped.get("since"), _read_float(CALL_SILENT)):
        try:
            if value is not None:
                return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _read_float(path: Path) -> float | None:
    try:
        return float(path.read_text().strip())
    except (OSError, ValueError):
        return None
CALL_RING = STATE / "call.ring-endpoint"  # where Henchline can be rung (its UnifiedPush address): private, never logged
# That same address again once the app said it answers call probes (an older app would ring for one): private
CALL_RING_PROBES = STATE / "call.ring-probes"
CALL_RINGER = STATE / "call.ringer"  # who rang the user last (session, when): the call server routes the answer there
CALL_RING_NOTE = STATE / "call.ring-note"  # why a ring no agent placed rang: goes with the call's first turn
CALL_RANG_BACK = STATE / "call.rang_back"  # a quiet call last rung back then: one per chain
CALL_SNAPS = STATE / "call.snaps.json"  # photos from the call screen's camera, waiting to go with the next turn
CALL_HANGUP = STATE / "call.hangup"  # end the phone call once talkback is done: the user said so, or an agent
VOICE_NOTES = STATE / "voicenotes"
CALL_TOLD = STATE / "call.told"  # a file per agent session already reminded, in this call, how to be on a call
INTRODUCED = STATE / "introduced"  # a file per agent session already told, once, how phone messages work
SPAWNED = STATE / "spawned.json"  # tmux panes of agents started from the phone: only these can be ended from it
CHAINS = STATE / "chains"  # one append-only jsonl per deploy job (voice/chains.py): corrections and reports, never a secret
CHAT_KEY = re.compile(r"-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")  # a Cursor chat's own key
CALL_PINNED = STATE / "call.pinned"  # the agent picked on this call: another speaking doesn't take the call over
# A voice message not yet typed after this long is dropped, never typed late: the phone stops waiting at 180 s
VOICE_NOTE_STALE = 150  # voice messages from the phone, waiting for hands-free to transcribe them
TEXTS = STATE / "texts"  # each text an agent sent the phone (`handsfree text`): its id, who, and how far it got
# Last few lines per chat (hands-free / PTT / talkback), for the phone's chat-list row — not a full mirror
LAST_LINES = STATE / "chat.last"
LAST_LINES_KEEP = 3  # how many lines each chat keeps
_LAST_LINES_LOCK = ".lock"  # in LAST_LINES: held for each read-change-write of a chat's lines, and for the sweep
CALL_MIRROR = STATE / "call.mirror"  # a Claude Code session's terminal side, for the call's chat (call/hooks/mirror.py)
# Claude's multiple-choice questions as its AskUserQuestion tool was given them, one file per Claude session
# (call/hooks/choices.sh): its own log holds that call only once it is answered
CLAUDE_CHOICES = STATE / "claude-choices"
# The call each Claude session's permission prompt asks about, as its PermissionRequest hook was given it, one file
# per session (call/hooks/permission.sh): its own log may hold that call only much later
CLAUDE_PERMISSIONS = STATE / "claude-permissions"
CALL_ORIGIN = STATE / "call.origin"  # the call page's https address, as the phone reached it: links to files
CALL_PORT = 8790
HANDSFREE_MODE = STATE / "handsfree.mode"  # waiting / listening / recording / transcribing: the tray's colours
PHONE_MIC = "phone_mic"  # a virtual sink the call page writes the phone's mic into; listened to as its monitor
PHONE_SPEAKER = "phone_speaker"  # a virtual sink talkback plays into during a call; streamed to the phone
PHONE_MIC_MONITOR, PHONE_SPEAKER_MONITOR = f"{PHONE_MIC}.monitor", f"{PHONE_SPEAKER}.monitor"  # PipeWire's names
DEFAULT_SINK, DEFAULT_MONITOR = "@DEFAULT_SINK@", "@DEFAULT_MONITOR@"


SENT = STATE / "handsfree.sent"  # the last message hands-free delivered: to whom and how heard; the words only during a call


@dataclass
class Sent:
    """A message hands-free delivered (the call page's chat and status read it)."""

    agent: str
    heard: str  # routing.Heard's value: "reply", "call, typed", …
    at: float = field(default_factory=time.time)
    session: str = ""  # which of the agent's sessions: two Claudes are both "claude"
    # The words as transcribed, only while a call is up, for the phone's chat to show what was heard (the
    # user's wish, 2026-11-15); the file is then private, and the call server blanks them when the call ends
    words: str = ""

    @classmethod
    def last(cls) -> Sent | None:
        data = read_json(SENT)
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}  # newer fields: left out
        if not in_call():  # words left by a delivery racing the call's end are never read as said on a call
            known.pop("words", None)
        return cls(**known) if known.keys() >= {"agent", "heard", "at"} else None

    def save(self) -> None:
        write_json(SENT, asdict(self), private=True)
        if self.session and self.heard not in HEARD_FROM_SCRIPTS:  # a reminder or an arrival isn't the user answering
            mark_replied(self.session)  # whatever way it came (desk, phone, call): an answer to its texts


def mark_replied(session: str) -> None:
    """The user wrote to that agent: its texts so far are answered (`handsfree text --until-replied`)."""
    for path in TEXTS.glob("*.json"):
        text = read_json(path)
        if text.get("session") == session and not text.get("replied"):
            write_json(path, {**text, "replied": True, "replied_at": time.time()}, private=True)


HANDSFREE_UNIT = "handsfree.service"


def turn_on_handsfree(announce: bool = True) -> int:
    """Hands-free on, and talkback with it (hands-free needs the agents to talk); `handsfree on` and a call."""
    STATE.mkdir(parents=True, exist_ok=True)
    HANDSFREE_ON.touch()
    TALKBACK_ON.touch()
    if announce:
        ANNOUNCE.touch()  # "Hands-free is on", once
    return subprocess.call(["systemctl", "--user", "start", HANDSFREE_UNIT])


def in_call() -> bool:
    """A call is up: its marker exists and the server that wrote it still runs (a killed one leaves it).

    The pid alone could be reused by another process: its command line must match the one written down too.
    """
    call = read_json(CALL)
    try:
        return Path(f"/proc/{call['pid']}/cmdline").read_text() == call["cmdline"]
    except (KeyError, OSError):
        return False


def mic_source() -> str:
    """Where hands-free listens: the phone during a call, the echo-cancelled laptop mic otherwise."""
    return PHONE_MIC_MONITOR if in_call() else EC_SOURCE


def speaker_sink() -> str:
    """Where talkback plays: the phone during a call, the default output otherwise."""
    return PHONE_SPEAKER if in_call() else DEFAULT_SINK


def speaker_monitor() -> str:
    """Where our voice can be heard: the phone's sink during a call, the default output's monitor otherwise."""
    return PHONE_SPEAKER_MONITOR if in_call() else DEFAULT_MONITOR

# Data, not state: models, settings and recordings
SHARE = Path.home() / ".local/share"
VENV = SHARE / "henchline/venv"  # the private Python every tool runs on (its path is also in each shebang)
KOKORO_MODELS = SHARE / "talkback"  # kokoro-v1.0.onnx and voices-v1.0.bin
HANDSFREE_DATA = SHARE / "handsfree"
WAKE_MODEL = HANDSFREE_DATA / "hey_claude_personal.pkl"  # the user's own "hey Claude"
JARVIS_MODEL = HANDSFREE_DATA / "hey_jarvis_v0.1.onnx"  # openWakeWord's published "hey Jarvis": a second wake word
JARVIS_PERSONAL = HANDSFREE_DATA / "hey_jarvis_personal.pkl"  # the user's own "hey Jarvis", preferred when there
WAKE_SAMPLES = HANDSFREE_DATA / "samples"  # "hey Claude" takes; other words' in a folder each (samples/jarvis)
ECHO_SET = HANDSFREE_DATA / "echo-set"  # talk-over recordings, one folder per session
# Speaker verification (handsfree/core/voiceprint.py): the user's recordings and their voiceprint stay private here
VOICE_ID = SHARE / "henchline/voice-id"
VOICEPRINT = VOICE_ID / "voiceprint.json"  # per-path centroids built by `handsfree voiceprint enrol` (0600)
VOICEPRINT_MODEL = Path.home() / ".cache/henchline-voiceid/nemo_en_titanet_small.onnx"  # sherpa-onnx's TitaNet-small
EC_SOURCE = "talkback_ec_source"  # the echo-cancelled mic hands-free listens to
EC_UNIT = "talkback-echo-cancel.service"
EC_CONF = Path.home() / ".config/pipewire/talkback-echo-cancel.conf"
OUTBOX = HANDSFREE_DATA / "outbox"  # files agents sent the phone (`handsfree send`): a folder each, named by its secret
INBOX = Path.home() / "Downloads/Henchline"  # files the user shared from the phone, a folder per day
CALL_TLS = SHARE / "henchline/call"  # cert.pem and key.pem: the call page's own certificate (install.sh call)

# Who wrote the phase, and the agent name hands-free's own notices speak as
BY_PTT = "ptt"
BY_HANDSFREE = "handsfree"
BY_PHONE_EAR = "phone-ear"  # on a call, the phone's own speech-to-text hearing a turn (call/server.py)
# How words a script or an agent typed are heard (routing.Heard's values), never the user's: a reminder, an arrival
HEARD_FROM_SCRIPTS = frozenset({"scheduled", "arrival"})

STALE_PHASE = 300  # seconds after which a "recording" phase is a leftover from a crash
# How long an agent is remembered after it last spoke. Whether it is still there is asked of the desktop (its
# terminal tab, its Cursor window: routing.reachable), not of a clock: a quiet chat a day old fell off the crew list
# while its window was still open (the user's catch, 2026-11-17). This only bounds the list
SPEAKER_MEMORY = 30 * 86400


class Ears(str, Enum):
    """Which ears heard the user's words: the laptop's speech-to-text (the phone's mic streamed here, or the laptop's
    own mic), or the phone's, which then sends the words (on a call over a bad line)."""

    LAPTOP = "laptop"
    PHONE = "phone"


class Phase(str, Enum):
    IDLE = "idle"
    RECORDING = "recording"
    TRANSCRIBING = "transcribing"


# The tray icons of push-to-talk and hands-free, in the same colours
PHASE_COLOURS = {Phase.RECORDING: "#e24a4a", Phase.TRANSCRIBING: "#e0a100"}


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def write_json(path: Path, data: dict | list, private: bool = False) -> None:
    """Write whole or not at all: readers never see half a file. `private`: readable by this user only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Its own name: the call server and hands-free both write some files, and must not share one temp file
    tmp = path.parent / f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if private else 0o644), "w") as out:
            out.write(json.dumps(data))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)  # only left when the write or the replace failed


@contextmanager
def file_lock(path: Path, mode: str = "a", wait: float | None = None):
    """An exclusive flock on `path` for the block: one read-change-write at a time across processes, and across
    threads too (each opens the file anew). Mode "a" makes the lock file when missing; "r+" locks a file that holds
    its own data, read and written through the handle this yields (it must exist). wait: seconds to wait for a
    holder to let go before TimeoutError; None waits as long as it takes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode) as handle:
        until = None if wait is None else time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX if until is None else fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise TimeoutError(f"{path.name} is still held") from None
                time.sleep(0.05)
        try:
            yield handle
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def set_away(on: bool) -> None:
    """Away on or off: the one switch the phone's /away, the tray and an arrival home all use (see AWAY)."""
    if on:
        AWAY.parent.mkdir(parents=True, exist_ok=True)
        AWAY.touch()
    else:
        AWAY.unlink(missing_ok=True)


def log(path: Path, line: str, echo: bool = False) -> None:
    """Append a timestamped line; echo also prints it (to the journal, for a service)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stamped = f"{time.strftime('%F %T')} {line}"
    with open(path, "a") as out:
        out.write(stamped + "\n")
    if echo:
        print(stamped, flush=True)


def ptt_log(line: str) -> None:
    """Push-to-talk's log, also printed to its service journal."""
    log(PTT_LOG, line, echo=True)


def set_phase(phase: Phase, by: str = "") -> None:
    """What the mic is doing; talkback goes quiet and holds while it records."""
    write_json(PHASE, {"phase": phase.value, "by": by, "at": time.time()})


def phase_now() -> tuple[Phase, str]:
    """The current phase and who set it; a stale recording counts as idle."""
    data = read_json(PHASE)
    try:
        phase = Phase(data.get("phase", Phase.IDLE.value))
    except ValueError:
        phase = Phase.IDLE
    if phase is not Phase.IDLE and time.time() - data.get("at", 0) > STALE_PHASE:
        phase = Phase.IDLE
    return phase, data.get("by", "")


def release_phase(by: str) -> None:
    """Back to idle, unless someone else has the mic now."""
    if phase_now()[1] == by:
        set_phase(Phase.IDLE, by)


def ptt_busy() -> bool:
    """Push-to-talk itself has the mic (hands-free leaves it alone then)."""
    phase, by = phase_now()
    return phase is not Phase.IDLE and by not in (BY_HANDSFREE, BY_PHONE_EAR)


def mic_busy() -> bool:
    return phase_now()[0] is not Phase.IDLE


def set_target(to_agent: bool, session: str = "") -> None:
    """Whether the words just went into an agent's window (never the words), and which agent's when known."""
    write_json(TARGET, {"agent": to_agent, "session": session, "at": time.time()})


def target_session_since(since: float) -> str:
    """The agent session the words noted after `since` went to, when the one who sent them knew it (hands-free)."""
    data = read_json(TARGET)
    return str(data.get("session") or "") if data.get("at", 0) >= since else ""


def target_since(since: float) -> bool | None:
    """True/False if a paste was noted after `since` (to an agent or not), else None."""
    data = read_json(TARGET)
    return bool(data.get("agent")) if data.get("at", 0) >= since else None


@dataclass
class Speaker:
    """An agent that spoke through talkback, and where its replies go."""

    session: str
    agent: str
    where: str = ""  # its workspace folder name
    tab: Tab = field(default_factory=Tab)  # its terminal tab, where hands-free types replies
    at: float = field(default_factory=time.time)
    # The agent's own process in that tab, and when it started: it is there exactly while that process runs in that
    # tab (the user's idea, 2026-11-17: know an agent by its identity, not by how long it's been quiet). 0: not known
    pid: int = 0
    born: int = 0
    # The launcher it was started from (voice/launchers.py), from HENCHLINE_LAUNCHER in its process's environment:
    # then it is only ever resumed with that launcher's command (a local chat must not reopen on the cloud). Once
    # known it is kept, even when a later process of the chat has no mark. "": the agent's own program
    launcher: str = ""

    @classmethod
    def load(cls, path: Path) -> Speaker | None:
        data = read_json(path)
        if not data.get("session") or not data.get("agent"):
            return None
        return cls(data["session"], data["agent"], data.get("where", ""), tab_from(data), data.get("at", 0.0),
                   int(data.get("pid") or 0), int(data.get("born") or 0), str(data.get("launcher") or ""))

    def process_runs(self) -> bool:
        """Its own process, the one pinned here, still runs: a later process given the same pid started at another
        tick. False when nothing was pinned (pid or born 0: the process was gone by the time it was looked up)."""
        from voice.agents import started
        return bool(self.pid) and bool(self.born) and started(self.pid) == self.born

    def pin(self) -> bool:
        """Notes the agent's process in its tab (it is running: it just spoke or called), again when it changed (the
        same session resumed in a new process). Only its own tab is asked: this runs before every talkback clip.
        Whether the record changed."""
        if not self.tab:
            return False
        from voice.agents import process, started
        from voice.desktop import current as desktop  # here: the desktop imports this module
        from voice.launchers import HENCHLINE_LAUNCHER
        from voice.resume import marked

        try:
            pid = desktop().terminals.agent_pid(self.tab)
        except Exception:  # noqa: BLE001 - only a better check later; the record is kept either way
            return False
        running = process(pid) if pid else None
        if not running or running.agent != self.agent:
            return False
        born = started(pid)
        if (pid, born) == (self.pid, self.born):
            return False
        if self.process_runs():
            return False  # its own process still runs elsewhere: the agent in this tab is another one
        self.pid, self.born = pid, born
        if not self.launcher:  # read once: a launcher's chat stays one
            with suppress(OSError):
                self.launcher = marked(Path(f"/proc/{pid}/environ").read_bytes()).get(HENCHLINE_LAUNCHER, "")
        return True

    def follow_newest(self) -> tuple[int, Tab, int, int] | None:
        """Points the record at the newest running copy of its chat that is in a terminal and saves it, without
        waiting for the chat to speak from there. Returns what resume.newest_running found: None when no copy runs,
        an empty tab when none is in a terminal (the record is then kept). When the pinned process is the newest
        copy, it is returned with its saved tab. A key with no chat id is left alone."""
        from voice.agents import started
        from voice.resume import chat_id, copies_of, newest_running

        chat = chat_id(self.session)
        if not chat:
            return None
        # Mostly the pinned process is the only copy, or the newest one: then its tab is not looked up again, which
        # costs a subprocess for each chat on every refresh of the phone's list
        born = {pid: started(pid) for pid in copies_of(self.agent, chat)}
        running = [pid for pid in born if born[pid]]  # 0: it has exited since
        if self.tab and self.born and born.get(self.pid) == self.born == max(born.values()):
            return self.pid, self.tab, self.born, len(running)
        found = newest_running(self.agent, chat)
        if found is None:
            return None
        pid, tab, born, _ = found
        if tab and (tab, pid, born) != (self.tab, self.pid, self.born):
            self.tab, self.pid, self.born = tab, pid, born
            self.save(SPEAKERS / f"{self.session}.json")
        return found

    def save(self, path: Path) -> None:
        write_json(path, {**asdict(self), "tab": [self.tab.owner, self.tab.address]})
        if path.parent == SPEAKERS:  # known under this key again (a found key comes back for the next agent there)
            forget_renamed(self.session)

    @property
    def in_editor(self) -> bool:
        """An agent in the Cursor editor: no tab, reached through its window instead."""
        return not self.tab and self.agent == "cursor" and bool(self.where)

    @property
    def in_cli_screen(self) -> bool:
        """An agent in a terminal tab that shows the Cursor CLI's screen: the Cursor CLI itself, or a Grok chat
        started in a tab (the same program). Words are typed there and its model is read off that screen. A Grok
        helper is not one: its pane is an ACP driver's transcript, and prompts go to the driver's socket."""
        if not self.tab or self.agent not in ("cursor", "grok"):
            return False
        if self.agent == "cursor":
            return True
        from voice import grok_acp  # here: it is also a script, run with this package on its path
        return not grok_acp.is_driver_pane(self.tab.address)

    def remember(self) -> None:
        """This agent spoke: replies go to it, and it can be switched to by name. A record of the same agent in the
        same tab (or, in the Cursor editor, the same workspace) under another key goes: hands-free may have found
        it running before it spoke (routing.discover), and it must not show up twice."""
        self.at = time.time()
        self.pin()
        # On a call where the user picked an agent, another one speaking doesn't take the call from it (Claude's
        # own clip moved a call opened from a Cursor chat back to Claude, 2026-11-16)
        pinned = CALL_PINNED.read_text().strip() if CALL_PINNED.exists() else ""
        if not (pinned and pinned != self.session and in_call()):
            self.save(LAST)
        self.save(SPEAKERS / f"{self.session}.json")
        self.replaces_found()

    def replaces_found(self) -> None:
        """A record of the same agent in the same tab (or, in the Cursor editor, the same workspace) under another
        key goes: found running before it spoke or texted (routing.discover)."""
        for path in SPEAKERS.glob("*.json"):
            other = Speaker.load(path)
            if not other or other.session == self.session:
                continue
            # A Grok chat in a tab was known as a Cursor one before Grok was an agent of its own: the record of
            # this very chat under Cursor's key goes too, and the phone's chat follows it
            was = f"cursor-{self.session.removeprefix('grok-')}"
            if (self.agent, other.agent) == ("grok", "cursor") and other.session == was:
                path.unlink(missing_ok=True)
                renamed(other.session, self.session)
                continue
            if other.agent != self.agent:
                continue
            in_tab = bool(self.tab) and other.tab == self.tab
            # In the Cursor editor, a window's record found before any of its chats spoke goes; another chat in that
            # window, with its own chat id, is another agent and stays. The phone follows the real chat: without
            # renamed(), a text sent to the window's key stays there while the reply lands in the composer chat.
            in_editor = (not self.tab and not other.tab and CHAT_KEY.search(self.session)
                         and not CHAT_KEY.search(other.session)
                         and (other.where == self.where or self._window_holds(other.where)))
            if in_tab or in_editor:
                path.unlink(missing_ok=True)
                # The phone's chat with it follows it to its own key: only from a key it was found under (its
                # folder, never another session's own id: a new session in that tab is another conversation), in
                # the same folder (a tmux pane id reused after a restart is someone else)
                if not CHAT_KEY.search(other.session) and (in_editor or (in_tab and other.where == self.where)):
                    renamed(other.session, self.session)

    def _window_holds(self, window_where: str) -> bool:
        """Is this editor chat in the Cursor window whose workspace label is `window_where`?"""
        if not window_where:
            return False
        from voice.desktop import cursor_bridge
        return cursor_bridge.workspace_of(cursor_bridge.chat_of(self.session)) == window_where

    def spoken(self) -> str:
        """How the agent is named out loud and on the phone: "Claude, in pc diagnostics"; a launcher's chat by the
        launcher's name, as New chat showed it: "claude-local, in pc diagnostics"."""
        who = self.launcher or self.agent.capitalize()
        where = self.where.replace("_", " ").replace("-", " ")
        return f"{who}, in {where}" if where else who


def canceller_mic() -> str:
    """The mic install.sh chose for the echo canceller (on the speakers' sound card); "" if none."""
    try:
        found = re.search(r'target\.object\s*=\s*"([^"@]+)"', EC_CONF.read_text())
    except OSError:
        return ""
    return found.group(1) if found else ""


def tab_from(data: dict) -> Tab:
    """A stored tab, as ["service", "session"] ("konsole" in files written before 2026-11-15)."""
    return Tab(*(data.get("tab") or data.get("konsole") or ("", "")))


@dataclass
class Playing:
    """The clip talkback is playing: hands-free checks what it hears over it against the words."""

    clip: str
    session: str
    agent: str
    text: str
    sounding: float = 0.0  # when its first audio went out (0 while the first sentence is still being made)

    @classmethod
    def now(cls) -> Playing | None:
        data = read_json(PLAYING)
        if not data.keys() >= {"clip", "session", "agent", "text"}:
            return None
        playing = cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        sounding = read_json(SOUNDING)
        if sounding.get("clip") == playing.clip and isinstance(sounding.get("at"), (int, float)):
            playing.sounding = float(sounding["at"])
        return playing

    def save(self) -> None:
        """PLAYING keeps its original four fields (a process started before `sounding` reads it with cls(**data));
        the first-audio time goes in SOUNDING."""
        data = asdict(self)
        sounding = data.pop("sounding")
        write_json(PLAYING, data)
        if sounding:
            write_json(SOUNDING, {"clip": self.clip, "at": sounding})


def last_speaker() -> Speaker | None:
    return Speaker.load(LAST)


def renamed(old: str, new: str) -> None:
    """An agent known as `old` (found running, before it spoke) is `new` now: kept for the phone, which moves its
    chat across (the user's catch, 2026-11-16: a new chat's replies came in another chat). The newest 100."""
    data = {k: (new if v == old else v) for k, v in read_json(RENAMED).items() if k != new}
    data[old] = new
    write_json(RENAMED, dict(list(data.items())[-100:]))


def forget_renamed(key: str) -> None:
    """A key in use again: no longer a rename to follow (the next agent found in that folder gets the same key)."""
    data = read_json(RENAMED)
    if key in data:
        del data[key]
        write_json(RENAMED, data)


def recent_speakers() -> list[Speaker]:
    found = (Speaker.load(path) for path in SPEAKERS.glob("*.json"))
    return [s for s in found if s and time.time() - s.at < SPEAKER_MEMORY]


@dataclass
class ChatLine:
    """One line kept for a chat's row on the phone's list."""
    sender: str  # "you", or the agent's name as shown ("Claude")
    text: str
    mine: bool  # the user said it
    at_ms: int  # when, in ms since the epoch: as the app stores chat times

    def to_json(self) -> dict:
        """As the file and the phone hold it: keys from, text, mine, at."""
        return {"from": self.sender, "text": self.text, "mine": self.mine, "at": self.at_ms}

    @classmethod
    def from_json(cls, data: object) -> ChatLine | None:
        """The line a kept record holds, or None when it is not one (another shape, or no words)."""
        if not isinstance(data, dict) or not str(data.get("text") or "").strip():
            return None
        try:
            at_ms = int(data.get("at") or 0)
        except (TypeError, ValueError):
            return None
        return cls(str(data.get("from") or ""), str(data["text"]), bool(data.get("mine")), at_ms)


def record_last(session: str, text: str, *, mine: bool, agent: str = "") -> None:
    """Keep the last few lines for a chat on the phone's list (who said what, newest last). Skips the switchboard
    and empty words."""
    words = text.strip()
    if not session or not words or session.startswith(f"{BY_HANDSFREE}-") or session == BY_HANDSFREE:
        return
    path = LAST_LINES / f"{session}.json"
    who = "you" if mine else (agent.capitalize() if agent else session.split("-", 1)[0].capitalize())
    # One lock for the folder, not one per chat: the sweep below then never deletes a file another writer holds
    with file_lock(LAST_LINES / _LAST_LINES_LOCK):
        lines = [*recent_lines(session), ChatLine(who, words, mine, int(time.time() * 1000))]
        write_json(path, {"lines": [line.to_json() for line in lines[-LAST_LINES_KEEP:]]}, private=True)
        _prune_last_lines(time.time())


def _prune_last_lines(now: float) -> None:
    """Drop kept lines no line was added to for SPEAKER_MEMORY (as long as a silent speaker is remembered).
    Called with the folder's lock held."""
    for path in LAST_LINES.iterdir():
        if path.name == _LAST_LINES_LOCK:
            continue
        with suppress(OSError):  # gone already, or not ours to remove: the next sweep tries again
            if now - path.stat().st_mtime >= SPEAKER_MEMORY:
                path.unlink()


def last_line(session: str) -> ChatLine | None:
    """The newest kept line for that chat, or None."""
    lines = recent_lines(session)
    return lines[-1] if lines else None


def recent_lines(session: str) -> list[ChatLine]:
    """The kept lines for that chat, oldest first (at most LAST_LINES_KEEP)."""
    if not session:
        return []
    data = read_json(LAST_LINES / f"{session}.json")
    lines = data.get("lines") if isinstance(data, dict) else None
    if not isinstance(lines, list):
        return []
    return [line for line in map(ChatLine.from_json, lines) if line]
