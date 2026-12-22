#!/usr/bin/env -S sh -c 'exec "$HOME/.local/share/henchline/venv/bin/python3" -E -s "$0" "$@"'
"""A phone call with the agents: a web page that streams the phone's mic in and talkback out.

    call/server.py                       (host.json says where to listen and how: voice-call init)
    call/server.py [--port 8790] [--host serve|tailscale|ADDRESS] [--cert PEM --key PEM]
    call/server.py --behind-proxy [--listen 127.0.0.1:8790]
    call/server.py init | pair | devices list | devices revoke DEVICE_ID
    call/server.py backup --output FILE
    call/server.py directory enroll | status | heartbeat | withdraw   (and --directory-heartbeat)

With ~/.config/henchline/host.json (voice-call init; install.sh call writes it)
the signed host API is on and the server's own routes take only requests a
paired phone signed, unless host.json says "browser_page": true. Its "listen"
and "tls" say where the socket is and how https is done: "tailscale" (the
default: behind `tailscale serve` at https://<this machine's Tailscale name>/
with a real certificate, once Tailscale lets this user configure it, `sudo
tailscale set --operator=$USER`; until then its own certificate on the Tailscale
address, which lets nobody in unless host.json says browser_page: the app
refuses that certificate and the page takes only signed requests), "own" (its
own certificate: install.sh call makes one, or "cert" and "key"), or "proxy"
(plain http on loopback: whoever serves base_url does https, and owns that
route). Without host.json it is the browser call page alone, on the Tailscale
address, which your own devices (and programs on this machine) reach and
nothing else does.
`backup` copies the host database (the multi-host identity's device keys and
request ledger) to FILE, consistently, without stopping anything.

Open the address and tap Call. While a call is up, two virtual sinks exist: the
phone's mic is played into PHONE_MIC, whose monitor hands-free listens to, and
talkback plays into PHONE_SPEAKER, whose monitor is streamed back to the phone.
The phone's browser cancels its own echo. One call at a time.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import functools
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import termios
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import NamedTuple

from aiohttp import WSMsgType, web

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE.parent / "handsfree/core")]  # voice/, and hands-free's routing
import routing  # noqa: E402
import choices  # noqa: E402  (Claude's questions on its screen, answered from the phone)
from routing import Heard  # noqa: E402
from call.host_config import DEFAULT_CONFIG, LOOPBACK, HostConfig, Tls, listen_address, own_name, require_call_port, serve_target  # noqa: E402
from call import tailscale  # noqa: E402
from voice import phoneasr, phonevoice
from call.auth import SIGNED  # noqa: E402  (a name only: the signed API itself loads with host.json)
from voice import chains, commands, cursor_cli, files, grok_acp, minions, permissions, pickup, plans, reminders, resume, snaps, spool, screenshot, subagents, usage, voices, workflows  # noqa: E402
from voice.agents import AGENT_VOICES, DEFAULT_VOICE  # noqa: E402
from voice.delivery import Refusal  # noqa: E402
from voice.state import LAPTOP_AUDIO_PATH  # noqa: E402  (bound of the phone audio's path here, for ear_cut)
from voice.desktop import Tab, current as desktop, cursor_bridge, tmux  # noqa: E402
from voice.launchers import read_launchers  # noqa: E402
from voice.state import (AWAY, RENAMED, BY_HANDSFREE, CALL, CALL_BUTTON_ONLY, CALL_SILENT, CALL_STAY_ON, CALL_HANGUP, CALL_MIRROR, CALL_ORIGIN,  # noqa: E402
                         CALL_DROPPED, REJOIN, CALL_EAR, CALL_EAR_SINCE, CALL_GAP, CALL_LAPTOP_HEARD, laptop_heard_until, LINE_DOWN_HOLD, BY_PHONE_EAR, Ears,
                         release_phase, set_away, set_phase,
                         CALL_PINNED, CALL_RANG_BACK, CALL_SOUND, CALL_TOLD, PHASE,
                         SPAWNED, TEXTS, VOICE_NOTE_STALE, VOICE_NOTES,
                         CALL_PORT, CALL_PUSH, CALL_INTERRUPT, CALL_CUT_IN, CALL_CHECK, CLAUDE_MODE,
                         CALL_RING, CALL_RINGER, CALL_RING_NOTE, CALL_RING_PROBES, CALL_TLS, HANDSFREE_LOG, HANDSFREE_MODE,
                         PHONE_MIC, PHONE_SPEAKER, PHONE_SPEAKER_MONITOR, Phase, Playing, SENT, SPEAKERS,
                         SPOOL, Sent, Speaker, in_call, last_line, last_speaker, log, phase_now, read_json,
                         recent_speakers, turn_on_handsfree, file_lock, write_json)

MIC_RATE = 16000  # what the page sends: what hands-free listens at
SPEAKER_RATE = 24000  # what the page plays: Kokoro's own rate
CHUNK = SPEAKER_RATE // 50 * 2  # bytes of s16 mono sent to the phone at a time: 20 ms


STATUS_EVERY = 0.2  # seconds between looks at what hands-free and talkback are doing
AGENTS_EVERY = 3.0  # seconds between looks at which agents can be switched to
RING_HOSTS = ("ntfy.sh",)  # where Henchline's UnifiedPush addresses may live: the ntfy app's server
RINGER_FRESH = 180  # seconds a ring stays the one a call answers (it rings 30; Answer may wait for an unlock)
MAX_UPLOAD = 16 * 1024 ** 3  # bytes in one shared file: a long video fits
KEEP_FREE = 2 * 1024 ** 3  # bytes an upload leaves free on the laptop's disk: past that it is refused
# A call where it's the user's turn and they say nothing: the agent asks after them, then hangs up and calls back
# (the user's wish, 2026-11-16: "that's the whole point of a call"). Their turn: nothing playing or waiting to be
# said, and the agent not working (an agent that gives no sign of working gets the longer wait).
NUDGE_AFTER, NUDGE_UNSURE = 45.0, 120.0  # seconds of quiet before each nudge
NUDGES = ("Are you still there? I'm waiting for you.",
          "Hello? Say something, or I'll hang up and call you back.")
HANGUP_SAY, HANGUP_QUIET, HANGUP_MAX = 0.5, 1.5, 120.0  # a hang-up waits until talkback has finished:
# nothing queued and nothing playing, and that has stayed true for HANGUP_QUIET (the last of the audio leaving
# the phone). HANGUP_SAY is the least it waits, so a goodbye queued a moment later is not missed. HANGUP_MAX
# only ends a call whose clip never finishes.


class Status:
    """What the phone shows: the talk button's colour, a status line, and the chat.

    Read from the shared state: hands-free's mode, the phase, the clip
    playing, and the record of the last message delivered (to whom, how
    heard, and during a call the words as heard). The agents' own words become chat.
    """

    def __init__(self) -> None:
        self.since = time.time()
        self.waiting_for = ""  # the agent a message went to, until it starts speaking
        self.clip = ""  # the clip last put in the chat

    def events(self) -> list[dict]:
        """New chat lines: what an agent started saying, and that a spoken message went out."""
        lines = []
        sent = Sent.last()
        if sent and sent.at > self.since:
            self.since = sent.at
            self.waiting_for = sent.agent.capitalize()
            if sent.heard != Heard.TYPED.value:  # a typed one is in the chat already, as the page sent it
                # From the phone off the call (a text, a voice message, a share): the phone's chat has it already
                # (a text to Cursor showed twice while on a call with Claude, 2026-11-16)
                if sent.heard in (Heard.SHARED.value, Heard.TEXTED.value, Heard.VOICE_NOTE.value):
                    said = ""
                else:  # what it heard you say, so a mishearing shows
                    said = f"🎙 {sent.words}" if sent.words else f"(spoken, sent to {self.waiting_for})"
                if said:
                    # placeholder: no words to keep, only that something went (not kept in the host's ledger)
                    lines.append({"chat": {"from": "you", "text": said, "session": sent.session,
                                           **({} if sent.words else {"placeholder": True})}})
        playing = Playing.now()
        if playing and playing.clip != self.clip:
            self.clip = playing.clip
            # clip: which talkback it is, so the host's ledger keeps it once (a call picked up again starts a new
            # Status that sends the clip still playing a second time)
            lines.append({"chat": {"from": playing.agent.capitalize(), "text": playing.text,
                                   "session": playing.session, "clip": playing.clip}})
        for line in sorted(CALL_MIRROR.glob("*.json")):  # typed in the terminal (call/hooks)
            mirrored = read_json(line)
            line.unlink(missing_ok=True)
            if mirrored.get("text"):
                lines.append({"chat": {"from": mirrored.get("from", "Claude"), "session": mirrored.get("session", ""),
                                       "text": ("⌨ " if mirrored.get("from") == "you" else "") + mirrored["text"],
                                       **({"tid": mirrored["tid"]} if mirrored.get("tid") else {})}})
        for meta in files.undelivered():  # `handsfree send`: a file in the chat, or one that never reached the phone
            files.delivered(meta)
            lines.append({"chat": {"from": meta["agent"].capitalize(), "text": meta["text"], "session": meta["session"],
                                   "file": {"url": files.link(meta), "name": meta["name"], "type": meta["type"],
                                            "size": meta["size"]}}})
        return lines

    def now(self) -> dict:
        mode = HANDSFREE_MODE.read_text().strip() if HANDSFREE_MODE.exists() else "waiting"
        playing = Playing.now()
        if playing:
            self.waiting_for = ""
            # Who: the phone shows another agent chipping in on its call bar (the user's design, 2026-11-17)
            return {"mode": mode, "state": f"{playing.agent.capitalize()} is speaking",
                    "speaker": {"agent": playing.agent, "session": playing.session}}
        phase, by = phase_now()
        if by in (BY_HANDSFREE, BY_PHONE_EAR) and phase is Phase.RECORDING:
            return {"mode": mode, "state": "Hearing you…"}
        if by == BY_HANDSFREE and phase is Phase.TRANSCRIBING:
            return {"mode": mode, "state": "Writing it down…"}
        if self.waiting_for:
            return {"mode": mode, "state": f"Sent to {self.waiting_for}: waiting for the answer…"}
        if CALL_BUTTON_ONLY.exists():
            return {"mode": mode, "state": "Open line off: hold the button to talk"}
        return {"mode": mode, "state": "Listening"}


def pactl(*args: str) -> str:
    """pactl's answer; empty on a computer with no sound server (a headless host serving chats and texts only)."""
    try:
        return subprocess.run(["pactl", *args], capture_output=True, text=True).stdout.strip()
    except FileNotFoundError:
        return ""


class Devices:
    """The two virtual sinks of a call, there only while it lasts."""

    def __init__(self) -> None:
        self.modules: list[str] = []

    def __enter__(self) -> Devices:
        for name, what in ((PHONE_MIC, "Phone mic (call)"), (PHONE_SPEAKER, "Phone speaker (call)")):
            self.modules.append(pactl("load-module", "module-null-sink", f"sink_name={name}",
                                      f"sink_properties=device.description='{what}'",
                                      "channels=1", f"rate={MIC_RATE if name == PHONE_MIC else SPEAKER_RATE}"))
        return self

    def __exit__(self, *_) -> None:
        for module in self.modules:
            if module.isdigit():
                pactl("unload-module", module)



TTS_CHANGED = threading.Event()  # the phone just offered or dropped its voice: the call's speaker loop re-reads at once


def silent_while_phone_speaks(data: bytes, phone_renders: bool) -> bool:
    """A chunk of the speaker monitor that is all zeros, while the phone speaks talkback itself: not sent, so the
    phone's queue isn't kept full of the laptop's silence (2026-11-22: the phone voice stalled after one piece)."""
    return phone_renders and not data.strip(b"\0")

class Ear:
    """What the phone says it played, every 2 s: the laptop cannot hear the phone, so a clip lost on the
    way (suspended audio, dropped chunks, the page in the background) only shows up here."""

    def __init__(self) -> None:
        self.loud_ms = 0  # played out loud over the call
        self.while_speaking = 0  # 2 s spans with a clip playing on the laptop
        self.silent = 0  # … of which the phone played (almost) nothing
        self.clip = ""  # the clip playing at the last report
        self.said = ""  # the last trouble logged: said once, not every 2 s
        self.flushed_at = 0.0  # the phone was told to drop its queued talkback (the user cut in)
        self.clip_loud = 0  # loud ms the phone played during the clip now playing
        self.output = ""  # where the phone's speaker plays and at what volume, as last logged

    def flushed(self) -> None:
        """The phone dropped what it had queued: its next report's quiet is that, not sound lost."""
        self.flushed_at = time.monotonic()

    def report(self, stats: dict) -> None:
        self.loud_ms += stats.get("loud_ms", 0)
        output = f"{stats.get('route', '?')}, volume {stats.get('volume', '?')}/{stats.get('volume_max', '?')}"
        if "route" in stats and output != self.output:  # a clip lost after the speaker loop shows up here
            log(HANDSFREE_LOG, f"call: the phone plays to {output}")
            self.output = output
        playing = Playing.now()
        clip, self.clip = self.clip, playing.clip if playing else ""
        if clip and clip != self.clip:  # a clip ended (or the next began): how much of it the phone played aloud
            log(HANDSFREE_LOG, f"call: clip {clip}: the phone played {self.clip_loud} ms out loud")
            self.clip_loud = 0
        if self.clip:
            self.clip_loud += stats.get("loud_ms", 0)
        # Judged only once the same clip was playing a report ago: its first seconds are still being
        # rendered, silent on the laptop too (every "silent" span of the first test call, 2026-11-15)
        if not playing or playing.clip != clip:
            return
        # Its first sentence still being made (no audio yet, or only just): silent on the laptop too, not lost
        if not playing.sounding or time.time() - playing.sounding < 2:
            return
        if time.monotonic() - self.flushed_at < FLUSH_GRACE:  # a cut clip's queue dropped on purpose
            return
        self.while_speaking += 1
        trouble = []
        if stats.get("audio") != "running":
            trouble.append(f"the phone's audio is {stats.get('audio')}")
        if stats.get("dropped"):
            trouble.append(f"dropped {stats['dropped']} chunks (fell behind)")
        if stats.get("hidden"):
            trouble.append("the page is in the background (the app: the screen is off)")
        if stats.get("loud_ms", 0) < 200:
            self.silent += 1
            trouble.append(f"played only {stats.get('loud_ms', 0)} ms of 2 s, got {stats.get('got', 0)} chunks")
        said = "; ".join(trouble)
        if said and said != self.said:
            log(HANDSFREE_LOG, f"call: talkback playing, but {said}")
        self.said = said

    def summary(self) -> str:
        return (f"the phone played {self.loud_ms / 1000:.0f} s out loud; silent in {self.silent} of "
                f"{self.while_speaking} 2-s spans while talkback played")


FLUSH_GRACE = 4.0  # seconds after a flush in which the phone's reports of quiet are the flush itself
MIC_SILENT_AFTER = 4.0  # seconds of exact zeros from the phone's mic before the user is told
MIC_SILENT_WORDS = "I can't hear you, your mic is silent."


class SilentMic:
    """The phone's mic still arriving, but as exact zeros: Android went on feeding a capture it had silenced
    after the earbuds went in their case and came out (2026-11-21, a 4-minute turn lost). Speech, noise and a
    quiet room are never all zeros; this is. Said once per spell, until real sound comes back."""

    def __init__(self) -> None:
        self.zero_since: float | None = None  # when this spell of exact zeros began (None: sound is arriving)
        self.told = False  # the user was told in this spell

    def feed(self, data: bytes, now: float) -> bool:
        """One chunk of the phone's mic. True when the user should be told now."""
        if data.strip(b"\x00"):
            if self.zero_since is not None and self.told:
                log(HANDSFREE_LOG, f"call: the phone's mic is back ({now - self.zero_since:.0f} s silent)")
            self.zero_since, self.told = None, False
            return False
        if self.zero_since is None:
            self.zero_since = now
        return self.due(now)

    def due(self, now: float) -> bool:
        if self.told or self.zero_since is None or now - self.zero_since < MIC_SILENT_AFTER:
            return False
        self.told = True
        log(HANDSFREE_LOG, f"call: the phone's mic sends only silence ({now - self.zero_since:.0f} s): "
                           "telling the user")
        return True

    def phone_says(self, note: dict) -> bool:
        """The phone noticed it first ({"note": "mic silent", "restarted": …}). True when the user should be told."""
        log(HANDSFREE_LOG, "call: the phone says its mic is silent"
                           + (", even after restarting it" if note.get("restarted") else ", restarting it"))
        if self.told:
            return False
        self.told = True
        if self.zero_since is None:
            self.zero_since = time.monotonic()
        return True


def tell_mic_silent() -> None:
    """Said by Henchline itself over the call: the phone's speaker still works when its mic doesn't."""
    try:
        subprocess.run([str(routing.SAY), "--agent", BY_HANDSFREE, "--session", BY_HANDSFREE,
                        "--voice", DEFAULT_VOICE, MIC_SILENT_WORDS],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        log(HANDSFREE_LOG, f"call: couldn't say the mic is silent: {exc}")


async def keep_unmuted() -> None:
    """The laptop's mute key mutes every output, the call's two sinks too: the phone then hears nothing and
    hands-free hears nothing from the phone (2026-11-15). They are the call's own plumbing, not speakers,
    so while the call lasts they are unmuted again at once; the laptop's speakers stay muted."""
    try:
        watch = await asyncio.create_subprocess_exec("pactl", "subscribe", stdout=asyncio.subprocess.PIPE)
    except OSError as exc:
        log(HANDSFREE_LOG, f"call: can't watch for mutes ({exc}): the laptop's mute key would silence this call")
        return
    try:
        while line := await watch.stdout.readline():
            if b"'change' on sink" not in line:
                continue
            for sink in (PHONE_MIC, PHONE_SPEAKER):
                if pactl("get-sink-mute", sink).endswith("yes"):
                    pactl("set-sink-mute", sink, "0")
                    log(HANDSFREE_LOG, f"call: {sink} was muted (the laptop's mute key?): unmuted, the call goes on")
    finally:
        if watch.returncode is None:
            watch.terminate()
            await watch.wait()


def route_to_ringer(reply: str) -> None:
    """The phone answered a ring (it says which, by the ring's reply name, as the call opens): the call goes
    to the agent that rang, not to whoever spoke last. A Call the user starts themselves names no ring and
    goes where they were. A ringer hands-free can't type to yet is said out loud, never routed around."""
    ringer = read_json(CALL_RINGER)
    if not ringer or ringer.get("reply") != reply or time.time() - ringer.get("at", 0) > RINGER_FRESH:
        return
    CALL_RINGER.unlink(missing_ok=True)
    if not ringer.get("session"):  # no agent rang (a script's reminder): say why, and who hears the user now
        answer_reminder(str(ringer.get("why") or ""))
        return
    speaker = Speaker.load(SPEAKERS / f"{ringer.get('session', '')}.json")
    if speaker and routing.reachable(speaker):
        routing.switch_to(speaker)
        log(HANDSFREE_LOG, f"call: answering {speaker.agent}'s ring, so to {speaker.agent}")
        return
    name, now = str(ringer.get("agent", "the agent")).capitalize(), last_speaker()
    where = (f"so your words go to {now.spoken()}. Say switch me to, to change" if now
             else "so pick someone: say switch me to")
    routing.say(f"{name} rang, but I can't type to it yet, {where}.")
    log(HANDSFREE_LOG, f"call: answering {name}'s ring, but it can't be reached yet")


def answer_reminder(why: str) -> None:
    """A ring no agent placed (`handsfree ring` from a script, 2026-11-23: a class reminder, answered into a chat
    that knew nothing of it): the call says the ring's reason, then whom the user's words go to. That agent gets the
    reason with the user's first turn. One hands-free can't type to yet is said, and the user can switch; with
    nobody to go to, the call says so and hangs up."""
    now = last_speaker()
    reachable = bool(now) and routing.reachable(now)
    reason = " ".join(why.split()).rstrip(" .")
    said = f"Reminder: {reason}." if reason else "This ring came from a reminder, with no reason given."
    if now:  # whoever the words go to gets the reason with them, even one picked after this
        write_json(CALL_RING_NOTE, {"why": reason}, private=True)
    if reachable:
        said += f" You're through to {now.spoken()}."
        how = f"so to {now.agent}"
    elif now:  # no hang-up: the user can still switch
        said += (f" Your words would go to {now.spoken()}, but I can't type to it yet,"
                 " so pick someone: say switch me to.")
        how = f"but {now.agent} can't be reached yet"
    else:
        said += " No agent is listening for your words, so I'll hang up."
        how = "nobody to go to: hanging up"
    routing.say(said).wait()  # in talkback's queue before any hang-up, which then waits for it to be said
    if not now:
        CALL_HANGUP.touch()
    log(HANDSFREE_LOG, f"call: answering a reminder's ring, {how}")


def blank_words() -> None:
    """The record of the last delivery keeps the words only during a call: blanked when one starts and ends.
    Sent.last never returns words outside a call, so a delivery racing the end shows nothing either."""
    try:
        data = read_json(SENT)
        if data.get("words"):
            write_json(SENT, {**data, "words": ""}, private=True)
    except OSError as exc:
        log(HANDSFREE_LOG, f"call: couldn't blank the last message's words ({exc})")


def flag(path: Path, on: bool) -> None:
    if on:
        path.touch()
    else:
        path.unlink(missing_ok=True)


def keep_ring_endpoint(address: str, probes: bool = False) -> bool:
    """Where texts and rings reach the app (its push address): only the phone's distributor, nobody's URL.
    `probes`: the app said it answers call probes. Kept as this very address, so an app that says nothing (an older
    build, which would ring for a probe) never gets one."""
    url = urllib.parse.urlsplit(address)
    if url.scheme != "https" or url.hostname not in RING_HOSTS:
        log(HANDSFREE_LOG, f"call: refused a ring address on {url.hostname or 'no host'} (not {', '.join(RING_HOSTS)})")
        return False
    if not probes:
        CALL_RING_PROBES.unlink(missing_ok=True)
    elif not CALL_RING_PROBES.exists() or CALL_RING_PROBES.read_text().strip() != url.geturl():
        private_write(CALL_RING_PROBES, url.geturl())
    if CALL_RING.exists() and CALL_RING.read_text().strip() == url.geturl():
        return True
    private_write(CALL_RING, url.geturl())
    log(HANDSFREE_LOG, "the app's push address changed: kept")
    return True


def private_write(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # an older file keeps its mode through O_CREAT
    with os.fdopen(fd, "w") as out:
        out.write(text)


async def ring_endpoint(request: web.Request) -> web.Response:
    """The app's push address, sent whenever the app opens or it changes, not only on a call (2026-11-18: after
    reinstalls the laptop kept an old one, and every text went nowhere). {"endpoint"} → {"ok"}."""
    trusted(request)
    try:
        body = await request.json()
        address, probes = str(body.get("endpoint", "")), body.get("probe") is True
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    return web.json_response({"ok": keep_ring_endpoint(address, probes)})


def confirm_switch(message: dict) -> str:
    """The user switched the call's voice: a few words in the new one (the phone's, through its phonemes, or the
    current agent's Kokoro voice), unless the user is talking or a reply is waiting, which says it soon enough.
    What was queued, or "" (logged either way). Never raises: the call goes on without it."""
    try:
        words = phonevoice.confirmation(message)
        if not words:
            return ""
        if phase_now()[0] is not Phase.IDLE or spool.queued() or spool.any_held():
            log(HANDSFREE_LOG, "call: voice switch not confirmed aloud (the user is talking or a reply is queued)")
            return ""
        voice = ""
        if not phonevoice.phone_renders():  # the laptop says it, as the agent the user last heard
            last = last_speaker()
            voice = voices.for_agent(last.agent) if last and last.agent != BY_HANDSFREE else ""
        routing.say(words, voice=voice)
        return words
    except Exception as exc:  # noqa: BLE001
        log(HANDSFREE_LOG, f"call: voice switch confirmation failed ({exc})")
        return ""


def heard_turn(message: object) -> bool:
    """A turn the phone's own ears heard: {"heard": {...}}. Not the phone voice's fallback, whose "heard" is a count."""
    return isinstance(message, dict) and isinstance(message.get("heard"), dict) and "tts" not in message


QUEUED = ("chat", "switch")  # messages that may take a while: in order, one at a time, behind each other


def queued(message: object) -> bool:
    """Waits its turn behind the slow messages (a typed line, a heard turn, a switch); the rest (flags, pings, the
    phone voice's reports) is handled as it comes, as before."""
    return isinstance(message, dict) and (any(key in message for key in QUEUED) or heard_turn(message))


class Inbox:
    """The phone's messages on a call. The slow ones (queued()) are handled in the order sent, one at a time, by a
    task of their own, so a typed line or a heard turn being typed into an agent never holds up a ping's answer or
    the talk button's flag. The others are handled at once."""

    def __init__(self, handle: Callable[[dict], Awaitable[str]], send: Callable[[str], Awaitable[None]],
                 arrived: Callable[[dict], None] | None = None) -> None:
        self.handle, self.send, self.arrived = handle, send, arrived  # arrived: told of each queued one as it comes
        self.queue: asyncio.Queue[dict] = asyncio.Queue()
        self.task = asyncio.create_task(self.run())

    async def take(self, message: dict) -> None:
        if queued(message):
            if self.arrived is not None:
                self.arrived(message)
            self.queue.put_nowait(message)
            return
        if note := await self.handle(message):
            await self.send(note)

    async def run(self) -> None:
        while True:
            message = await self.queue.get()
            try:
                if note := await self.handle(message):
                    await self.send(note)  # a refused typed line, or the answer to a heard turn
            except Exception as exc:  # noqa: BLE001  one message gone wrong doesn't end the call
                log(HANDSFREE_LOG, f"call: a message from the phone failed ({exc.__class__.__name__})")
            finally:
                self.queue.task_done()

    async def close(self, wait: float) -> None:
        """The connection ended: what was sent still goes (a turn the user said is not lost), for up to `wait` s."""
        try:
            await asyncio.wait_for(self.queue.join(), wait)
        except asyncio.TimeoutError:
            log(HANDSFREE_LOG, f"call: {self.queue.qsize() + 1} messages from the phone left unhandled at the end")
        self.task.cancel()


async def from_page(message: dict, ear: Ear, silent: SilentMic | None = None,
                    listening: PhoneListening | None = None) -> str:
    """The talk button held or let go, a switch, or a typed chat message; a note for the page, if any.
    listening: the phone's own ears on this call (its speech-to-text): which ears hear, and the turns it heard."""
    if "ping" in message and "tts" not in message:  # the phone's measure of the line, every second: at once
        return json.dumps({"pong": message["ping"]})
    if "tts" in message:  # the phone can speak talkback itself, or can't keep up any more (voice/phonevoice.py)
        await asyncio.get_running_loop().run_in_executor(None, phonevoice.offer, message)
        TTS_CHANGED.set()  # the speaker loop's cached "the phone renders" is stale now (a fallback's first second)
        switched = phonevoice.chosen(message)  # the user moved the voice mid-call (None: an offer or a fallback)
        reason = message.get("reason") or (phonevoice.CHOSE_LAPTOP if switched is False else "")
        log(HANDSFREE_LOG, f"call: the phone {'renders talkback' if phonevoice.phone_renders() else 'leaves talkback to the laptop'}"
                           f"{' (the user chose the phone)' if switched else ''}"
                           f"{' (' + str(reason)[:120] + ')' if reason else ''}")
        if switched is not None:
            await asyncio.get_running_loop().run_in_executor(None, confirm_switch, message)
        return ""
    if "said" in message:  # the phone started a piece of a clip it speaks
        await asyncio.get_running_loop().run_in_executor(None, phonevoice.said, message)
        return ""
    # The phone's own ears. After the phone voice's messages: its fallback carries "heard" too (a count of what
    # it played), which is not a turn
    if listening is not None and heard_turn(message):
        return json.dumps(await listening.heard(message["heard"]))
    if listening is not None and "ear" in message:
        cut = listening.switch_ears(message["ear"], message.get("from_ms"), message.get("t"))
        return json.dumps({"ear_cut": cut}) if listening.ear is Ears.PHONE else ""
    if listening is not None and "ear_ready" in message:  # its recognizer loaded: a pause in its audio is a takeover
        listening.ready = bool(message["ear_ready"])
        log(HANDSFREE_LOG, f"call: the phone {'can' if listening.ready else 'can no longer'} take turns over")
        return ""
    if listening is not None and "hearing" in message:
        listening.hears(bool(message["hearing"]))
        return ""
    if "sound" in message and listening is not None and listening.mic is not None:
        listening.mic.restarted()  # and the sound is logged below, as ever
    if str(message.get("note") or "").startswith("dropped:"):  # why the phone's line last dropped (CallService)
        note = " ".join(str(message["note"]).split())[:200]  # one line per event, whatever the exception said
        log(HANDSFREE_LOG, f"call: the phone says its line {note}")
        return ""
    if message.get("note") == "mic silent":  # the phone's own dead-mic check (CallService)
        if silent is not None and silent.phone_says(message):  # said alongside, the call's messages keep flowing
            asyncio.get_running_loop().run_in_executor(None, tell_mic_silent)
    elif "answering" in message:  # this call answers a ring: to the agent that rang
        await asyncio.get_running_loop().run_in_executor(None, route_to_ringer, str(message["answering"]))
    elif "ring_endpoint" in message:  # where `handsfree ring` reaches the app: kept private, never logged
        keep_ring_endpoint(str(message["ring_endpoint"]), message.get("probe") is True)
    elif "sound" in message:  # the app's sound mode: turns after this line ran in it, for comparing them
        out = f", {message['out']}" if message.get("out") else ""
        aec = {True: ", echo canceller on", False: ", no echo canceller"}.get(message.get("aec"), "")
        log(HANDSFREE_LOG, f"call: phone sound {message['sound']}{out}{aec}")
        # For hands-free: on the loudspeaker in clear sound, or without the phone's canceller, our voice can reach
        # the phone's mic, so talking over is judged as carefully as on the laptop
        write_json(CALL_SOUND, {k: message[k] for k in ("sound", "out", "aec") if k in message})
    elif "stats" in message:
        ear.report(message["stats"])
    elif "cut_in" in message:  # the call menu: cut in, let it wait, or follow the agent (Cursor cuts in)
        choice = message["cut_in"]
        if choice == "auto":
            CALL_CUT_IN.unlink(missing_ok=True)
        else:
            CALL_CUT_IN.parent.mkdir(parents=True, exist_ok=True)
            CALL_CUT_IN.write_text("1" if choice else "0")
    elif message.get("interrupt"):  # send held on the call, nothing typed: the spoken turn cuts in
        await asyncio.get_running_loop().run_in_executor(None, routing.arm_interrupt)
        return json.dumps({"note": "Cutting in."})
    elif "push" in message:
        flag(CALL_PUSH, message["push"])
    elif "button_only" in message:
        flag(CALL_BUTTON_ONLY, message["button_only"])
    elif "stay_on" in message:
        flag(CALL_STAY_ON, message["stay_on"])
    elif "switch" in message:
        await asyncio.get_running_loop().run_in_executor(None, switch, message["switch"])
    elif words := message.get("chat", "").strip():
        session = message.get("session", "")
        sent, note = await asyncio.get_running_loop().run_in_executor(
            None, typed, words, session, bool(message.get("urgent")))
        if note and not sent:
            return json.dumps({"note": note, "unsent": message.get("id", "")})
        told = {"note": note} if note else {}  # typed, with something to know about it: shown under it
        if sent and watch_pickup(message.get("id", ""), session, words):  # one tick until the agent takes it in
            return json.dumps({"queued": message.get("id", ""), "session": session, **told})
        if sent:  # typed into the agent: the phone's two ticks, in the chat it was typed in
            return json.dumps({"delivered": message.get("id", ""), "session": session, **told})
        return ""
    return ""


def chat_named(speaker: Speaker) -> str:
    """For one of several Cursor chats in a window: " · " and its first words, to tell them apart. For Claude: the
    name its session was given (/rename, or Claude's own title for it), not one made up from its folder."""
    if speaker.agent == "claude" and speaker.pid:
        record = read_json(Path.home() / ".claude/sessions" / f"{speaker.pid}.json")
        name = str(record.get("name") or "").strip() if isinstance(record, dict) else ""
        return f" · {name}" if name and record.get("nameSource") != "derived" else ""
    if speaker.agent == "codex":
        name = usage.codex_name(speaker.session)
        return f" · {name}" if name else ""
    chat = cursor_bridge.chat_of(speaker.session) if speaker.agent == "cursor" else ""
    title = cursor_bridge.chat_title(chat) if chat else ""
    return f" · {title}" if title else ""


def agents() -> dict:
    """The agents a call can switch to: heard lately and still running, and the one replies go to now."""
    current, locked = last_speaker(), desktop().locked()
    started = spawned()
    try:
        bosses: dict[str, str] = {}  # each crew chat's manager: the phone nests it under that row
        teams = chains.teams(bosses=bosses)  # the avatar's hard hat: a manager with live crew, or crew
    except Exception as e:  # never let a bad chain record empty the phone's chat list
        print(f"teams: {e}", file=sys.stderr)
        teams, bosses = {}, {}
    try:
        over = chains.ended()  # helpers whose work is over: the phone keeps them off its list (still searchable)
    except Exception as e:
        print(f"ended: {e}", file=sys.stderr)
        over = []
    running = [s for s in recent_speakers() if routing.reachable(s)]
    # One row per chat: the user is told when it is open in more than one terminal, as replies go to the copy started
    # last only. The note goes before the title (" · "), as the phone's list shows the name only up to there. Only
    # Claude's copies are counted: its own records make that cheap, other agents' would scan every process
    opened: dict[str, str] = {}
    for s in running:
        chat = resume.chat_id(s.session) if s.agent == "claude" else ""
        copies = len(resume.copies_of(s.agent, chat)) if chat else 0
        opened[s.session] = " (open twice)" if copies == 2 else f" (open {copies} times)" if copies > 2 else ""
    listed = [{"session": s.session,
               "name": s.spoken() + opened[s.session] + chat_named(s)
               + (f" ({own_name()} locked)" if s.in_editor and locked else ""),
               "spawned": s.tab.owner == tmux.OWNER and s.tab.address in started,
               "launcher": s.launcher,  # started from the user's own launcher: no model switch on the phone
               "team": teams.get(s.session, ""),
               "boss": bosses.get(s.session, ""),
               # a workflow running in it: shown in place of the chat's last line on the phone's list
               "workflow": workflows.live(s.session) if s.agent == "claude" else None,
               # last hands-free / talkback / PTT line for the chat-list row (not a full duplex mirror)
               "last": _last_line_json(s.session)}
              for s in running]
    for entry in listed:
        entry["state"] = "running"
    try:
        gone = others({e["session"] for e in listed}, over)
    except Exception as e:  # a bad record must not empty the phone's list either
        print(f"others: {e}", file=sys.stderr)
        gone = []
    return {"agents": listed,
            "others": gone,  # chats heard or texted lately that aren't running: named, so the phone can show them
            "away": AWAY.exists(),  # the phone's avatar follows Away set anywhere (the tray, the laptop's /away)
            "current": current.session if current else "",
            "ended": over,
            "renamed": read_json(RENAMED)}  # chats the phone moves to an agent's own key


RECENT_CHAT = 3 * 86400  # the phone lists a chat that isn't running for as long as this after its last word


def folder_name(folder: Path | None) -> str:
    return "" if folder is None else "home" if folder == Path.home() else folder.name


def where_of(agent: str, session: str) -> str:
    """The folder name a chat worked in, from its key alone (no talkback record): a chat id from the agent's own
    record (resume.folder_of: Claude's transcript cwd, Codex's rollout, Cursor's store), a folder key
    ("codex-_home_me_project") by matching the folders it could be. "" when it can't be said."""
    rest = session.removeprefix(f"{agent}-")
    if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", rest):
        try:
            return folder_name(resume.folder_of(agent, rest))
        except Exception:  # noqa: BLE001 - an unreadable record: just not named
            return ""
    if rest.startswith("_"):
        for folder in [Path.home(), *trusted_folders(None)]:
            if re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{agent}-{folder}")[-120:] == session:
                return folder_name(folder)
    return ""


def _last_line_json(session: str) -> dict | None:
    """That chat's newest kept line as the phone reads it (from, text, mine, at), or None when none is kept."""
    line = last_line(session)
    return line.to_json() if line else None


def others(listed: set[str], over: list[str], within: float = RECENT_CHAT) -> list[dict]:
    """The chats that spoke or texted in the last `within` seconds, or ended in that time, but aren't running now
    (not in `listed`): each with its name ("Claude, in kite designer", as on the crew) and its state, "ended" (a
    helper whose work is over, or a boss whose job closed: the phone keeps it off its list, still searchable) or
    "gone" (its agent isn't running: closed, or its terminal went). The phone used to call these "not on the crew
    list", since a key can't say its folder (the user's catch, 2026-11-22). The switchboard's and timers' own
    keys are not agents and stay out."""
    since = time.time() - within
    speakers = {s.session: s for s in recent_speakers()}
    found: dict[str, tuple[str, float]] = {}  # session: (agent, last heard)
    for s in speakers.values():
        if s.at >= since:
            found[s.session] = (s.agent, s.at)
    for path in TEXTS.glob("*.json"):
        record = read_json(path)
        session, at = str(record.get("session") or ""), float(record.get("at") or 0)
        if session and at >= since and at > found.get(session, ("", 0.0))[1]:
            found[session] = (str(record.get("agent") or session.split("-", 1)[0]), at)
    for session in over:
        found.setdefault(session, (session.split("-", 1)[0], 0.0))
    ended = set(over)
    try:
        launched = chains.launched_where()
    except Exception as e:  # noqa: BLE001 - a bad chain record: named from its own record instead
        print(f"launched_where: {e}", file=sys.stderr)
        launched = {}
    out = []
    for session, (agent, at) in found.items():
        if session in listed or session.startswith(("handsfree-", "reminders-")) or not agent:
            continue
        speaker = speakers.get(session)
        where = speaker.where if speaker else launched.get(session) or where_of(agent, session)
        name = (speaker or Speaker(session, agent, where)).spoken()
        if speaker:
            with contextlib.suppress(Exception):
                name += chat_named(speaker)
        out.append({"session": session, "name": name, "state": "ended" if session in ended else "gone",
                    "last": _last_line_json(session)})
    return out


def switch(session: str) -> None:
    """The phone's pick (its agent menu, or the chat a call was started from): replies go to that agent now.
    Not announced: the phone shows who it is, and "Now talking to …" over the call said it again (the user's
    catch, 2026-11-16). A switch said out loud ("switch me to Cursor") is still announced: there it's the only sign."""
    target = next((s for s in recent_speakers() if s.session == session), None)
    if target and routing.reachable(target):
        routing.switch_to(target)


# Messages typed into an agent that logs what it takes in (Claude, Codex), not yet taken in: id → (session, agent,
# words, when). Taken in: id → (session, when the agent took it in). The phone asks with its working poll (two ticks), and keeps one
# tick meanwhile (the agent may be busy: the message waits in its queue, the user's catch, 2026-11-16)
WAITING: dict[str, tuple[str, str, str, float]] = {}
TAKEN: dict[str, tuple[str, float]] = {}
PICKUP_LOCK = threading.Lock()  # both, from the loop and executor threads


def watch_pickup(mid: str, session: str, words: str) -> bool:
    """Watched until the agent takes it in, when its agent can say so: whether it is watched."""
    target = (next((s for s in recent_speakers() if s.session == session), None) if session else last_speaker())
    if not mid or not target or target.agent not in ("claude", "codex") or not pickup.key(words):
        return False
    if routing.is_command(words, target):  # not logged as the words typed: its pickup can't be seen, two ticks now
        return False
    now = time.time()
    with PICKUP_LOCK:
        for old in [k for k, v in WAITING.items() if now - v[3] > 6 * 3600]:  # never taken in: forgotten after 6 h
            WAITING.pop(old, None)
        WAITING[mid] = (target.session, target.agent, words, now)
    return True


def taken_in(session: str) -> dict[str, float]:
    """The phone's messages to that agent it has taken in since, with when it did: checked now, kept an hour."""
    now = time.time()
    with PICKUP_LOCK:
        mine = [(mid, v) for mid, v in WAITING.items() if v[0] == session]
    taken = {mid: pickup.took(agent, s, words, since) for mid, (s, agent, words, since) in mine}  # unlocked: slow
    with PICKUP_LOCK:
        for mid, at in taken.items():
            if at:
                WAITING.pop(mid, None)
                TAKEN[mid] = (session, at)
        for old in [k for k, v in TAKEN.items() if now - v[1] > 3600]:
            TAKEN.pop(old, None)
        return {mid: at for mid, (s, at) in TAKEN.items() if s == session}


def typed(words: str, session: str, urgent: bool = False) -> tuple[bool, str]:
    """A typed line, to the agent whose chat it was typed in; a switch ("switch me to Cursor") works as spoken.
    (typed into an agent, a note why not): a switch is neither."""
    if routing.meaning(words) is routing.Meaning.ROUTING:
        routing.route(words, None)
        return False, ""
    got, note = to_agent(words, session, Heard.TYPED, urgent=urgent)
    return bool(got), note  # typed with a note: it may not have arrived whole (to_agent)


def to_agent(words: str, session: str, heard: Heard, switch: bool = True, urgent: bool = False,
             sender: str | None = None, ear: Ears = Ears.LAPTOP, said_at: float | None = None) -> tuple[str, str]:
    """Words for the agent whose chat the phone shows: (who got them, "") or ("", a note why nobody did). Typed,
    but with something the user should still know (a Cursor terminal's bridge that never confirmed): (who, that note).

    Another agent may have spoken since the phone last heard who is current: the chat shown wins, so the words
    go to exactly that session (typed to it by name, never to whoever is last by then), or nowhere, with a note.
    On a call that agent also becomes the one spoken words go to (switch); a text leaves that alone. No session:
    no agent yet, to the last one (calls only; texts need a session).
    """
    target = None
    if session:
        target = next((s for s in recent_speakers() if s.session == session), None)
        if target is None:
            return "", "That agent isn't reachable, so I didn't send that. Pick another and send again."
        why = routing.place(target)  # the chat id: the live process, or that id started in tmux
        if why or not routing.reachable(target):
            return "", why or "That agent isn't reachable, so I didn't send that. Pick another and send again."
        current = last_speaker()
        if switch and (not current or current.session != session):
            routing.switch_to(target)
    # sender: a reminder an agent or a script set (see routing.deliver_words)
    # said out loud on the laptop too
    delivery = routing.deliver(words, heard, to=target, urgent=urgent, sender=sender, ear=ear, said_at=said_at)
    if not delivery:
        return "", "Not sent: " + (delivery.why or f"{own_name()} couldn't type it into the agent.")
    got = target or last_speaker()
    note = getattr(delivery, "why", "")
    if heard is Heard.TEXTED and got:
        limit = usage.exhausted_note(got.agent, got.session)
        note = " ".join(part for part in (note, limit) if part and part not in note)  # (routing may have said it)
    return (got.spoken() if got else "your agent"), note


SIGNED_ORIGIN = ""   # with host.json: this host's own address (base_url), for requests a paired phone signed
SIGNED_ONLY = False  # with host.json, unless browser_page: these routes take only signed requests
CALL_LEDGER = None   # with host.json and chat: keeps each line said on a call in host.sqlite3 (api_v1.record_call_line)


def trusted(request: web.Request) -> None:
    """Only the call page, or Henchline, which sends the page's own Origin. Browsers let any web page open a
    WebSocket or post a form to any address: without this, a page on some other site, open on the phone, could
    type into the agents' terminals. Not a password: a program on the network can send any Origin. Only your
    own devices reaching the server (the Tailscale address, or the proxy in front of it) is the real boundary.
    With host.json, a request signed by a paired phone was checked before the route ran (api_v1.guard_legacy):
    that phone, by its key, revocable on its own, and nothing else is let in unless host.json says browser_page."""
    if request.get(SIGNED) is not None:
        # host.json's address only when none is recorded: the call page's own Origin wins, so a base_url
        # spelled differently never makes the two take turns rewriting it
        write_origin(SIGNED_ORIGIN, only_if_missing=True)
        return
    if SIGNED_ONLY:
        raise web.HTTPUnauthorized(content_type="application/json", text=json.dumps({"error": {
            "code": "signature_required", "message": "this host takes only requests signed by a paired phone",
            "retryable": False, "request_id": ""}}))
    origin = f"https://{request.host}"
    if request.headers.get("Origin") != origin:
        raise web.HTTPForbidden(text="only the call page may connect")
    write_origin(origin)


def as_signed(request: web.Request, digest: str) -> bool:
    """An upload a paired phone signed is kept only if what arrived is what it signed (its declared digest)."""
    signed = request.get(SIGNED)
    return signed is None or signed.body_matches(digest)


def write_origin(origin: str, only_if_missing: bool = False) -> None:
    """Where `handsfree send` points a notification's link; written only when it changes."""
    if not origin or CALL_ORIGIN.exists() and (only_if_missing or CALL_ORIGIN.read_text() == origin):
        return
    CALL_ORIGIN.parent.mkdir(parents=True, exist_ok=True)  # a fresh install has no state folder yet
    CALL_ORIGIN.write_text(origin)  # where `handsfree send` points a notification's link


async def share_file(request: web.Request) -> web.Response:
    """One file shared from the phone, streamed to INBOX/<today>/: the name it was saved under, for share_tell.
    Nothing is overwritten, and an upload that would leave under KEEP_FREE on the disk is refused."""
    trusted(request)
    folder = files.inbox_today()
    name = files.safe_name(request.query.get("name", "file"))
    part = folder / f".{secrets.token_hex(8)}.part"  # its own: two uploads of one name don't share it
    size = 0
    digest = hashlib.sha256()
    try:
        with part.open("xb") as out:
            while chunk := await request.content.read(1 << 20):
                size += len(chunk)
                digest.update(chunk)
                if size > MAX_UPLOAD:
                    raise OSError(f"bigger than {files.size_text(MAX_UPLOAD)}")
                if size % (64 << 20) < len(chunk) and shutil.disk_usage(folder).free < KEEP_FREE:
                    raise OSError(f"{own_name()}'s disk is nearly full")
                out.write(chunk)
        if not as_signed(request, digest.hexdigest()):
            raise OSError("it changed on the way (not what the phone signed)")
        if shutil.disk_usage(folder).free < KEEP_FREE:
            raise OSError(f"{own_name()}'s disk is nearly full")
        while True:  # a link never replaces a file: another upload of the same name may land meanwhile
            path = files.unused(folder, name)
            try:
                os.link(part, path)
                break
            except FileExistsError:
                continue
        part.unlink()
    except (OSError, ConnectionError) as exc:
        part.unlink(missing_ok=True)
        log(HANDSFREE_LOG, f"call: a shared file didn't arrive whole ({exc})")
        return web.json_response({"note": f"Not saved: {exc}"}, status=507 if "disk" in str(exc) else 400)
    log(HANDSFREE_LOG, f"call: the phone shared a file ({files.size_text(size)})")
    return web.json_response({"saved": path.name})


async def share_tell(request: web.Request) -> web.Response:
    """After the uploads: the agent the user is talking to is told where the files are, with any words shared.
    {"files": [saved names], "text": shared text, "note": what the user added, "session": the chat shown}"""
    trusted(request)
    try:
        shared = await request.json()
        names = [str(n) for n in shared.get("files", [])]
    except (ValueError, AttributeError, TypeError):
        raise web.HTTPBadRequest(text="expected JSON")
    paths = [files.received(n) for n in names]
    if None in paths:
        return web.json_response({"note": f"Some of those files never arrived on {own_name()}."}, status=400)
    text, note = str(shared.get("text", "")), str(shared.get("note", ""))
    if not paths and not (text + note).strip():
        return web.json_response({"note": "Nothing to share."}, status=400)
    words = files.message(paths, text, note)
    session = str(shared.get("session", ""))
    if not session and not in_call():  # off a call a share is a text: for one agent, named
        return web.json_response({"note": "Pick an agent's chat in Henchline first, then share again."}, status=400)
    got, why = await asyncio.get_running_loop().run_in_executor(  # off a call it is a text: to that agent only
        None, to_agent, words, session, Heard.SHARED, in_call())
    return web.json_response({"to": got} if got else {"note": why})


async def share_snap(request: web.Request) -> web.Response:
    """Photos from the call screen's camera button, uploaded with /share/file: they wait to go with the turn being
    spoken (hands-free adds them to the next turn it delivers), or, when no turn comes in snaps.WAIT seconds, are
    sent to the agent on their own. {"files": [saved names], "session": the chat shown}"""
    trusted(request)
    try:
        shared = await request.json()
        paths = [files.received(str(n)) for n in shared.get("files", [])]
        session = str(shared.get("session", ""))
    except (ValueError, AttributeError, TypeError):
        raise web.HTTPBadRequest(text="expected JSON")
    if not paths or None in paths:
        return web.json_response({"note": f"That photo never arrived on {own_name()}."}, status=400)
    if not in_call():
        return web.json_response({"note": "The camera button is for calls: share it from the chat instead."}, status=400)
    snaps.add(paths, session)
    log(HANDSFREE_LOG, f"call: {len(paths)} photo(s) from the phone's camera wait for the next turn")
    arm_snaps(snaps.WAIT + 1)
    return web.json_response({"waiting": snaps.WAIT})


SNAP_TIMER: asyncio.TimerHandle | None = None


def arm_snaps(after: float) -> None:
    """Looks in `after` seconds for photos no turn took (one timer at a time, whichever session they are for)."""
    global SNAP_TIMER
    if SNAP_TIMER is not None:
        SNAP_TIMER.cancel()
    SNAP_TIMER = asyncio.get_running_loop().call_later(after, lambda: asyncio.ensure_future(snaps_alone()))


async def snaps_alone() -> None:
    """No turn took the photos in time: the agent gets them by themselves. One that can't be delivered goes back on
    the list and is tried again (until it is too old), so it isn't lost."""
    loop = asyncio.get_running_loop()
    taken = await loop.run_in_executor(None, lambda: snaps.take(older_than=snaps.WAIT))
    for session in {s["session"] for s in taken}:
        mine = [s for s in taken if s["session"] == session]
        try:
            words = files.message(snaps.paths(mine), "", "A photo taken with the call screen's camera, no words with it.")
            got, why = await loop.run_in_executor(None, to_agent, words, session, Heard.SHARED, in_call())
        except OSError as exc:  # a photo deleted meanwhile
            got, why = "", str(exc)
        log(HANDSFREE_LOG, f"call: photo(s) sent alone to {got}" if got else f"call: photo(s) not delivered ({why})")
        if not got:
            for lost in await loop.run_in_executor(None, snaps.put_back, mine, True):
                log(HANDSFREE_LOG, f"call: gave up on a photo ({Path(lost['path']).name}) after {snaps.TRIES} tries")
    if await loop.run_in_executor(None, snaps.waiting):
        arm_snaps(30 if taken else 10)  # a turn may yet take them; or this was not yet their time


ACCEPTED: dict[str, tuple[float, asyncio.Future]] = {}  # a text's id → its answer: a retry is answered, not typed again
ACCEPTED_FOR = 3600


async def texted(request: web.Request) -> web.Response:
    """A reply typed into an agent's text notification on the phone (`handsfree text`): to that agent.
    {"session": the agent session that texted, "text": the reply}"""
    trusted(request)
    try:
        message = await request.json()
        words, session = str(message.get("text", "")).strip(), str(message.get("session", ""))
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    # A text always names its agent, never whoever spoke last; only a call's own chat may go to the last speaker
    if not words or not session:
        return web.json_response({"note": "Nothing to send, or no agent named."}, status=400)
    urgent, mid = bool(message.get("urgent")), str(message.get("id", ""))
    renaming = re.fullmatch(r"/rename\s+(.+)", words.strip(), re.S)
    if renaming and cursor_bridge.chat_of(session):  # a Cursor chat's /rename: done by Cursor's own rename, not typed
        why = await asyncio.get_running_loop().run_in_executor(
            None, cursor_bridge.rename, cursor_bridge.chat_of(session), renaming.group(1))
        return web.json_response({"note": f"Renamed to “{' '.join(renaming.group(1).split())[:120]}”" if not why
                                  else f"Not renamed: {why}"})
    # The phone's outbox sends again what timed out on its side, though it may have been typed in: same id, same answer
    now = time.time()
    for old in [k for k, (at, _) in ACCEPTED.items() if now - at > ACCEPTED_FOR]:
        del ACCEPTED[old]
    if mid and mid in ACCEPTED:
        return web.json_response(await asyncio.shield(ACCEPTED[mid][1]))
    answer = asyncio.get_running_loop().create_future()
    if mid:
        ACCEPTED[mid] = (now, answer)
    typing = asyncio.get_running_loop().run_in_executor(
        None, to_agent, " ".join(words.split()), session, Heard.TEXTED, False, urgent)

    def typed(done: asyncio.Future) -> None:  # settled by the typing itself, even if this request is gone
        if done.exception() is not None:
            ACCEPTED.pop(mid, None)  # not typed: a retry may try again
            answer.set_exception(done.exception())
            return
        got, why = done.result()
        answer.set_result({"to": got, "queued": watch_pickup(mid, session, words), **({"note": why} if why else {})}
                          if got else {"note": why})

    typing.add_done_callback(typed)
    return web.json_response(await asyncio.shield(answer))


HEARD: dict[str, tuple[float, asyncio.Future]] = {}  # a heard turn's id → its answer: one sent again isn't acted twice
HEARD_FOR = 86400  # a turn the phone kept through a dropped line may come back hours later, from its outbox
TAKEOVER_GAP = 0.5  # seconds without the phone's audio, once it can listen itself, that are its taking a turn over
LINE_HOLD_MARGIN = 5.0  # seconds a dropped call is kept past the phone's own line-down hold
MOST_HEARD = 20000  # characters in one heard turn: two minutes of speech is far less
MOST_HEARING = 120.0  # seconds a phone turn may hold talkback (the laptop's own turns end at 120 s too)
OPEN_LINE_OFF = "Open line off: hold the button to talk."  # "hands-free off", heard by the phone on a call


class PhoneTurn(NamedTuple):
    """A turn the phone's own speech-to-text heard: {"id", "text", "pushed", "said_at" (ms), "late", "session"}.
    late: kept through a dropped line and sent once it was back: words only, never acted on as a command.
    session: (optional) the agent a late turn was meant for; else the agent spoken to last."""

    id: str
    text: str
    heard: Heard
    said_at: float | None  # seconds since the epoch
    late: bool
    session: str = ""

    @classmethod
    def parse(cls, data: object, late: bool = False) -> PhoneTurn:
        """ValueError when it isn't one (no id, words that aren't text, a late turn without its time)."""
        if not isinstance(data, dict):
            raise ValueError("not an object")
        tid, text, said_at = data.get("id"), data.get("text", ""), data.get("said_at")
        if not isinstance(tid, str) or not 0 < len(tid) <= 128 or not isinstance(text, str):
            raise ValueError("no id, or no text")
        if said_at is not None and (isinstance(said_at, bool) or not isinstance(said_at, (int, float))
                                    or said_at <= 0):
            raise ValueError("said_at is not a time")
        late = late or bool(data.get("late"))
        if late and said_at is None:
            raise ValueError("a late turn needs said_at")
        return cls(tid, " ".join(text.split())[:MOST_HEARD], Heard.PUSHED if data.get("pushed") else Heard.CALL,
                   said_at / 1000 if said_at is not None else None, late, str(data.get("session") or ""))

    def logged(self) -> str:
        """For the log: how many words and how long ago, never the words."""
        ago = f", said {max(0.0, time.time() - self.said_at):.1f} s ago" if self.said_at else ""
        return (f"{len(self.text.split())} words{ago}{', held the talk button' if self.heard is Heard.PUSHED else ''}"
                f"{', late' if self.late else ''}")


async def once(tid: str, work: Callable[[], dict]) -> dict:
    """`work` (in the executor) for a heard turn the first time its id comes, its answer every time after. One not
    delivered is forgotten, so sending it again tries again; nothing was acted on."""
    now = time.time()
    for old in [k for k, (at, _) in HEARD.items() if now - at > HEARD_FOR]:
        del HEARD[old]
    if tid in HEARD:
        return await asyncio.shield(HEARD[tid][1])
    loop = asyncio.get_running_loop()
    answer = loop.create_future()
    HEARD[tid] = (now, answer)

    def settled(done: asyncio.Future) -> None:  # settled by the work itself, even if whoever asked is gone
        if done.exception() is not None:
            HEARD.pop(tid, None)
            answer.set_exception(done.exception())
            return
        if "unsent" in done.result():
            HEARD.pop(tid, None)
        answer.set_result(done.result())

    loop.run_in_executor(None, work).add_done_callback(settled)
    return await asyncio.shield(answer)


def late_words(turn: PhoneTurn) -> dict:
    """A turn said while the line was down, delivered as words only (a "hang up" or a switch said then is moot now),
    tagged with when it was said: to the agent it was meant for, or else the one spoken to last."""
    if not turn.text or routing.FILLER.fullmatch(turn.text):
        return {"taken": turn.id}
    # Never typed as a slash command: said long ago, it runs nothing now
    words = re.sub(r"^[\s/]+", "", turn.text)
    if not words:
        return {"taken": turn.id}
    got, note = to_agent(words, turn.session, turn.heard, switch=False, ear=Ears.PHONE, said_at=turn.said_at)
    return {"delivered": turn.id, "to": got, **({"note": note} if note else {})} if got else \
        {"note": note, "unsent": turn.id}


# Seconds earlier than the laptop's last kept turn ended (as counted in the phone's audio) that the phone is told to
# hear from: its last frame before {"ear"} may have ended a read before "t" (20 ms frames, a busy mic thread)
CUT_SLACK = 0.15
EAR_FROM_SLACK = 0.25  # seconds later than the phone says it has the words from: the laptop's audio runs behind
EAR_FROM_MOST = 15.0  # seconds back the phone's words can start (it keeps 10 s of audio): older is held to this


def is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


MIC_BYTES_PER_MS = MIC_RATE * 2 / 1000  # s16le mono
MIC_KEPT = EAR_FROM_MOST + 5  # seconds of the mic's history kept for ear_cut


class MicStream:
    """The phone's mic on this connection, counted in bytes: how many arrived, and how far into them the null sink
    had surely played at each moment. It maps a time here to a time on the phone's clock by counting audio, not by
    any message's trip: the phone sends every frame it reads, in order, up to its {"ear": "phone"}, so the byte
    `position` was read on the phone (received - position) / rate before that message's "t". A bad line delays the
    audio however much it likes; the count stays true."""

    def __init__(self) -> None:
        self.received = 0  # bytes of mic audio from the phone on this connection
        self.history: deque[tuple[float, int]] = deque()  # (monotonic, bytes surely handed to pacat by then)

    def arrived(self, size: int) -> None:
        self.received += size

    def restarted(self) -> None:
        """The phone's mic starts again ({"sound"} comes before every start: a route or sound switch, a dead mic):
        the time it was off isn't in the count, so no byte before now maps to the phone's clock any more. Forgotten:
        a cut is then None (a word twice), never late (words lost)."""
        self.history.clear()

    def handed(self, now: float, backlog: int) -> None:
        """All but `backlog` bytes (in our write buffer and pacat's pipe) are with pacat at `now`."""
        self.history.append((now, max(0, self.received - max(0, backlog))))
        while self.history and now - self.history[0][0] > MIC_KEPT:
            self.history.popleft()

    def played_by(self, when: float) -> int | None:
        """Bytes the null sink had surely played by `when` (monotonic); None if this connection's audio doesn't
        reach back that far (an earlier connection's, or none yet)."""
        found = None
        for at, handed in self.history:
            if at > when:
                break
            found = handed
        if found is None:
            return None
        return max(0, found - round(LAPTOP_AUDIO_PATH * 1000 * MIC_BYTES_PER_MS))

    def cut(self, sent_ms: object, received: int, until: float | None) -> int | None:
        """Where the phone starts hearing, on its clock ("t" of its {"ear": "phone"}, `received` bytes in): just
        before the audio the laptop's last kept turn heard up to (`until`, as it played here). None: no such turn in
        this connection's audio, or no "t": the phone then hears all it keeps (a word twice, never one skipped)."""
        if until is None or not is_number(sent_ms):
            return None
        played = self.played_by(until)
        if played is None:
            return None
        return round(sent_ms - (received - played) / MIC_BYTES_PER_MS - CUT_SLACK * 1000)


def pipe_backlog(writer: asyncio.StreamWriter) -> int:
    """Bytes written to pacat's stdin it hasn't read yet: our write buffer and the pipe's."""
    transport = writer.transport
    size = transport.get_write_buffer_size()
    pipe = transport.get_extra_info("pipe")
    try:
        found = bytearray(4)
        fcntl.ioctl(pipe.fileno(), termios.FIONREAD, found)
        size += int.from_bytes(found, sys.byteorder, signed=True)
    except (AttributeError, OSError, ValueError):  # unknown: the most a pipe holds, so the cut stays early
        size += 1 << 16
    return size


def ear_cut(sent_ms: object, now: float, until: float | None, mic: MicStream | None = None,
            received: int | None = None) -> int | None:
    """Where the phone starts hearing, on its own clock ("t" in its {"ear": "phone"}, handled at `now`): just
    before the audio the laptop's last kept turn finished hearing at `until` (both time.monotonic()), so that turn,
    delivered by the laptop, isn't heard again from the phone's kept audio. Counted in the phone's own audio
    (MicStream), so a slow line can't make it late. None: no such turn in what the phone keeps or in this
    connection's audio, or no clock to say it in: the phone hears all it keeps (a word twice, never one skipped)."""
    if until is None or now - until > EAR_FROM_MOST or mic is None:
        return None
    return mic.cut(sent_ms, mic.received if received is None else received, until)


def words_from(from_ms: object, sent_ms: object, now: float) -> float:
    """From when (time.monotonic(), as `now`) the phone has the words, as its {"ear": "phone"} says: "from_ms", its
    clock at the earliest audio it decodes, and "t", its clock as it sent the message (elapsedRealtime: only their
    difference means anything here). The message's own trip only makes the start later, never earlier: a laptop turn
    is dropped only when the phone surely has it. Without either, the words start now (a turn already begun stays
    the laptop's)."""
    if not is_number(from_ms) or from_ms <= 0 or not is_number(sent_ms):
        return now
    age = (sent_ms - from_ms) / 1000
    return now - min(max(age, 0.0), EAR_FROM_MOST) + EAR_FROM_SLACK


class PhoneListening:
    """The phone's own ears on this call (its speech-to-text, when the line is bad): which ears hear the user, whether
    the phone can take a turn over, whether it hears them now, and the turns it heard.

    The phone's turns act as the laptop's do (routing.act_on_turn), tagged "phone ears". Two differ: no chime (the
    phone shows the answer), and "hands-free off", which here turns the call's open line off (only the talk button
    gets in, on both ears): stopping the laptop's hands-free would not stop the phone hearing, and would leave nobody
    listening once the line is good again."""

    def __init__(self, send: Callable[[str], Awaitable[None]], resumed: bool = False,
                 mic: MicStream | None = None) -> None:
        self.send = send  # to the phone, from the event loop
        self.mic = mic  # this connection's audio, counted: where the phone starts hearing (ear_cut)
        self.loop = asyncio.get_running_loop()
        self.ear = Ears.LAPTOP
        if resumed:  # the phone listened on while the line was down, and says so again soon
            try:
                self.ear = Ears(CALL_EAR.read_text().strip())
            except (OSError, ValueError):
                pass
        self.ready = False  # {"ear_ready"}: a pause in its audio is then its taking a turn over (CALL_GAP)
        self.hearing = 0.0  # when it said {"hearing": true} (monotonic), until false: the phase is its to put back
        self.opened = 0  # its turns opened ({"hearing": true}) so far
        self.arrivals: dict[str, int] = {}  # a queued heard turn's id → turns opened when it arrived
        self.gapped = False  # CALL_GAP written for the pause going on now
        self.clip_told: str | None = None  # the clip last sent as {"playing"} ("": none), None: not told yet
        self.last: tuple[str, Heard] | None = None  # its last message delivered, for "send that to …"

    def switch_ears(self, said: object, from_ms: object = None, sent_ms: object = None) -> int | None:
        """{"ear": "phone"|"laptop", "from_ms", "t"}: which ears hear the user from now on (and once more on
        reconnecting). Taking them, the phone says from when it has the words (words_from): a laptop turn begun
        before then stays the laptop's, one begun after is the phone's, even if it hands back soon. Returns, for the
        phone, where to start hearing on its clock (ear_cut): after the laptop's last kept turn."""
        try:
            ear = Ears(said)
        except ValueError:
            log(HANDSFREE_LOG, "call: the phone named ears there are none of: ignored")
            return None
        CALL_EAR.parent.mkdir(parents=True, exist_ok=True)
        cut = None
        if ear is Ears.PHONE:  # written first: hands-free reads it once CALL_EAR says phone
            now = time.monotonic()
            CALL_EAR_SINCE.write_text(f"{now:.6f} {words_from(from_ms, sent_ms, now):.6f}")
            cut = ear_cut(sent_ms, now, laptop_heard_until(), self.mic)
        CALL_EAR.write_text(ear.value)
        if ear is not self.ear:
            log(HANDSFREE_LOG, "call: the phone hears the user itself now" if ear is Ears.PHONE
                else "call: the laptop hears the user again")
        self.ear = ear
        if ear is Ears.LAPTOP:
            self.hears(False)
        return cut

    def hears(self, on: bool) -> None:
        """{"hearing": true|false}: the phone's turn opened or closed. The phase says so, as hands-free's own does (in
        its own name, so no laptop turn puts it back): talkback holds, the phone's queue is flushed and a quiet call
        isn't nudged. Only while the phone listens."""
        if on and self.ear is not Ears.PHONE:
            return
        if on:
            self.opened += 1
            set_phase(Phase.RECORDING, BY_PHONE_EAR)
        elif self.hearing:
            release_phase(BY_PHONE_EAR)
        self.hearing = time.monotonic() if on else 0.0

    def expire(self) -> None:
        """A phone turn heard longer than a turn can last (its "false" lost): talkback no longer holds for it."""
        if self.hearing and time.monotonic() - self.hearing > MOST_HEARING:
            log(HANDSFREE_LOG, f"call: the phone's turn stayed open over {MOST_HEARING:.0f} s: no longer held for")
            self.hears(False)

    def arrived(self, message: dict) -> None:
        """A heard turn came and waits in the inbox: a turn the phone opens meanwhile is newer than it."""
        if heard_turn(message) and isinstance(message["heard"].get("id"), str):
            self.arrivals[message["heard"]["id"]] = self.opened

    async def heard(self, data: object) -> dict:
        """{"heard": {...}}: a turn it heard. Answered {"delivered": id}, {"taken": id} (acted on, or nothing to
        send), or {"note", "unsent": id}; the same answer for the same id again, without acting twice."""
        try:
            turn = PhoneTurn.parse(data)
        except ValueError as exc:
            log(HANDSFREE_LOG, f"call: the phone sent a turn that isn't one ({exc})")
            tid = data.get("id") if isinstance(data, dict) and isinstance(data.get("id"), str) else ""
            return {"note": "Not sent: that turn didn't arrive whole.", "unsent": tid[:128]}
        # Another turn opened after this one came (it waited behind a slow message): that one is still being heard,
        # and must keep its hold. A late turn, said long ago, leaves the turn of now alone too
        newer = self.opened > self.arrivals.pop(turn.id, self.opened)
        # Sent again (a dropped line came back): answered as before, acting on nothing, so the turn being heard now
        # keeps its hold on talkback
        again = turn.id in HEARD
        if not turn.late and not newer and not again:  # its turn is over: act_on_turn puts the phase back first
            self.hearing = 0.0
        log(HANDSFREE_LOG, f"call: the phone heard a turn ({turn.logged()})")
        return await once(turn.id, (lambda: late_words(turn)) if turn.late else (lambda: self.act(turn, not newer)))

    def act(self, turn: PhoneTurn, phase: bool = True) -> dict:
        """A turn said on the call, now: as the laptop's turns act (a switch, hang up, give me a minute, a message)."""
        answer: dict = {"taken": turn.id}

        def sent(message: tuple[str, Heard]) -> None:
            self.last = message
            answer.clear()
            answer["delivered"] = turn.id

        def unsent(delivery) -> None:
            answer.clear()
            answer.update({"note": "Not sent: " + (delivery.why or f"{own_name()} couldn't type it into the agent."),
                           "unsent": turn.id})

        routing.act_on_turn(turn.text, turn.text, turn.heard, self.last, ear=Ears.PHONE, off=self.open_line_off,
                            off_words=OPEN_LINE_OFF, sent=sent, unsent=unsent, phase=phase)
        return answer

    def open_line_off(self) -> None:
        """"Hands-free off" heard by the phone: the call's open line goes off (as from the call menu), and the phone
        is told, so its own ears honour it too."""
        flag(CALL_BUTTON_ONLY, True)
        asyncio.run_coroutine_threadsafe(self.send(json.dumps({"button_only": True})), self.loop)

    def playing(self) -> dict | None:
        """{"playing": {"clip", "text"}} (or null once nothing plays) when the clip changes while the phone listens:
        it tells its own voice over a clip from the clip's words coming back (echo). None: nothing to send."""
        if self.ear is not Ears.PHONE:
            self.clip_told = None
            return None
        now = Playing.now()
        clip = now.clip if now else ""
        if clip == self.clip_told:
            return None
        self.clip_told = clip
        return {"playing": {"clip": now.clip, "text": now.text} if now else None}

    def gap(self, quiet: float, last_heard: float) -> None:
        """No audio from the phone for `quiet` s (its mic last arrived at monotonic `last_heard`, the same clock in
        every process here): past TAKEOVER_GAP, while it can take turns over and the laptop listens, the phone may be
        taking this turn over (CALL_GAP): the laptop's turn waits a little before it is delivered."""
        if quiet <= TAKEOVER_GAP:
            self.gapped = False
        elif self.ready and self.ear is Ears.LAPTOP and not self.gapped:
            self.gapped = True
            try:
                CALL_GAP.write_text(f"{last_heard:.6f}")
            except OSError as exc:  # the turn is then delivered as ever
                log(HANDSFREE_LOG, f"call: couldn't note a pause in the phone's audio ({exc.__class__.__name__})")

    def hold(self) -> float:
        """Seconds a dropped call is kept: a phone that was listening itself stays on the call for LINE_DOWN_HOLD
        with no connection at all; otherwise it reconnects within REJOIN or not at all."""
        return LINE_DOWN_HOLD + LINE_HOLD_MARGIN if self.ear is Ears.PHONE else REJOIN

    def over(self, line_lost: bool) -> None:
        """The connection ended: the phone's turn, if open, is no longer heard. Its ears are kept through a drop
        (it listens on, and says so again when back), forgotten when the call is over."""
        if self.hearing:
            release_phase(BY_PHONE_EAR)
            self.hearing = 0.0
        CALL_GAP.unlink(missing_ok=True)
        if not line_lost:
            CALL_EAR.unlink(missing_ok=True)
            CALL_EAR_SINCE.unlink(missing_ok=True)
            CALL_LAPTOP_HEARD.unlink(missing_ok=True)


async def heard_late(request: web.Request) -> web.Response:
    """POST /call/heard: a turn the phone heard while no node could be reached, sent once one can, after its call
    ended. Words only, tagged late with when they were said, to the agent named (else the one spoken to last).
    Idempotent by id: {"id", "text", "pushed", "said_at" (ms), "session"} → as a {"heard"} on a call."""
    trusted(request)
    try:
        turn = PhoneTurn.parse(await request.json(), late=True)
    except (ValueError, AttributeError) as exc:
        raise web.HTTPBadRequest(text=f"expected a heard turn ({exc})")
    log(HANDSFREE_LOG, f"call: the phone sent a turn it heard with the line down ({turn.logged()})")
    return web.json_response(await once(turn.id, lambda: late_words(turn)))


async def crew(request: web.Request) -> web.Response:
    """Henchline's pull-to-refresh: every agent running is looked for and registered, then the crew is listed as
    on a call ({"agents": [{session, name}], "current": session})."""
    trusted(request)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, routing.discover_all)
    return web.json_response(await loop.run_in_executor(None, agents))


SPAWNED_LOCK = threading.Lock()  # SPAWNED is read, changed and written from the loop and executor threads


@contextlib.contextmanager
def spawned_locked():
    """SPAWNED for one read-change-write: this process's threads (SPAWNED_LOCK) and other processes (a lock file:
    `handsfree deploy` writes the same list from the command line while the server does)."""
    with SPAWNED_LOCK, file_lock(SPAWNED.with_name(SPAWNED.name + ".lock")):
        yield


def spawned(change=None) -> list[str]:
    """The tmux panes of agents started from the phone that are still those panes: each kept with its process id,
    since tmux numbers panes from 0 again after a restart, and a reused id may be one the user started. `change`
    edits the list under the same lock (a new pane, an ended one)."""
    with spawned_locked():
        kept = [e for e in read_json(SPAWNED).get("panes", []) if isinstance(e, dict) and e.get("pid")]
        panes = tmux.pane_pids()  # one tmux call; None: tmux didn't answer, so nothing is taken as gone
        alive = kept if panes is None else [e for e in kept if panes.get(str(e.get("pane"))) == e["pid"]]
        if change:
            alive = change(alive)
        if alive != kept:  # gone, or now someone else's: forgotten
            write_json(SPAWNED, {"panes": alive}, private=True)
        return [str(e["pane"]) for e in alive]


def owns(pane: str, pid: int = 0) -> bool:
    """That pane is one we started, and the caller names that same process.

    A pid of 0 does not match. The pane id is reused, and ending on the id alone
    would kill whoever is there now. If tmux cannot be asked, the saved pid is not
    proof either: the pane may already be a new process.
    """
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        pid = 0
    if not pid:
        return False
    with spawned_locked():
        kept = [e for e in read_json(SPAWNED).get("panes", []) if isinstance(e, dict) and e.get("pid")]
        panes = tmux.pane_pids()
        if panes is None:
            return False
        alive = [e for e in kept if panes.get(str(e.get("pane"))) == e["pid"]]
        if alive != kept:
            write_json(SPAWNED, {"panes": alive}, private=True)
    for entry in alive:
        if str(entry.get("pane")) != pane:
            continue
        if int(entry.get("pid") or 0) == pid:
            return True
    return False


def trusted_folders(limit: int | None = 30) -> list[Path]:
    """Where a new chat can start: folders Claude Code already trusts (its own trust prompt would otherwise be the
    first thing the phone's words answer), that still exist, most recently used first. limit=None: all of them
    (a deploy checks its folder against these)."""
    try:
        projects = json.loads((Path.home() / ".claude.json").read_text()).get("projects", {})
    except (OSError, ValueError, AttributeError):
        return []
    found = [Path(p) for p, v in projects.items() if isinstance(v, dict) and v.get("hasTrustDialogAccepted")]

    def used(folder: Path) -> float:  # Claude keeps each folder's sessions in ~/.claude/projects/<path, dashed>
        try:
            return (Path.home() / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(folder))).stat().st_mtime
        except OSError:
            return 0.0
    # Not a hidden folder's insides (~/.claude/jobs/…: an agent's own scratch folders, which once showed up here)
    shown = (f for f in found if f.is_dir() and not any(part.startswith(".") for part in f.parts))
    return sorted(shown, key=used, reverse=True)[:limit]


def cursor_trusted() -> list[tuple[float, Path]]:
    """Folders the Cursor CLI trusts: each has ~/.cursor/projects/<key>/.workspace-trusted naming it
    (workspacePath), with when that project folder last changed (its transcripts: when it was last used)."""
    found = []
    for marker in (Path.home() / ".cursor/projects").glob("*/.workspace-trusted"):
        try:
            path = json.loads(marker.read_text()).get("workspacePath")
            used = marker.parent.stat().st_mtime
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(path, str) and path:
            found.append((used, Path(path)))
    return found


def tmux_folders() -> list[tuple[float, Path]]:
    """The folders the phone's chats run in now (panes of tmux session henchline), with each window's last
    activity: where the user is working."""
    found = []
    for line in tmux.out("list-panes", "-s", "-t", tmux.SESSION, "-F", "#{window_activity} #{pane_current_path}").splitlines():
        at, _, path = line.partition(" ")
        if at.isdigit() and path:
            found.append((float(at), Path(path)))
    return found


def start_folders(limit: int = 30) -> list[Path]:
    """Where a new chat can start: the folders the user works in now (tmux session henchline), those Claude Code
    trusts (as trusted_folders), then those the Cursor CLI trusts, most recent first in each, once each. Those
    not from Claude's list pass typed_folder's rules (an existing folder of the user's, never home itself or its
    credential folders) and are never inside a hidden folder: a machine without Claude still has folders to offer."""
    out: list[Path] = []
    seen: set[Path] = set()

    def take(folder: Path, checked: bool) -> None:
        try:
            key = folder.resolve()
        except (OSError, RuntimeError):
            return
        if key in seen:
            return
        if checked and (typed_folder(str(folder)) is None or any(part.startswith(".") for part in key.parts)):
            return
        seen.add(key)
        out.append(folder if not checked else key)

    for _, folder in sorted(tmux_folders(), key=lambda f: f[0], reverse=True):
        take(folder, True)
    for folder in trusted_folders(None):
        take(folder, False)
    for _, folder in sorted(cursor_trusted(), key=lambda f: f[0], reverse=True):
        take(folder, True)
    return out[:limit]


def notice(title: str, words: str) -> None:
    """A notification on the user's phone through their own ntfy topic (handsfree's; never printed or logged)."""
    topic_file = Path.home() / ".config/ptt/ntfy-topic"
    topic = topic_file.read_text().strip() if topic_file.exists() else ""
    if not topic:
        return
    # Header values go as latin-1: the title folded to ASCII, or a folder named outside it loses the notice
    title = title.encode("ascii", "replace").decode()
    try:
        urllib.request.urlopen(urllib.request.Request(f"https://ntfy.sh/{topic}", data=words.encode(),
                                                      headers={"Title": title, "Tags": "lock"}), timeout=10).close()
    except (OSError, ValueError):
        log(HANDSFREE_LOG, f"phone notice not sent: {title}")


def typed_folder(given: str) -> Path | None:
    """A folder typed on the phone for a new chat: an existing folder of the user's (under home, or a drive mounted
    under /media/<user>), never home's credential folders (files.PRIVATE) and never home itself, which holds them."""
    path = Path(given).expanduser()
    if not path.is_absolute():
        return None
    path = path.resolve()
    roots = [Path.home(), Path("/media") / Path.home().name]
    if not path.is_dir() or path in roots or not any(r in path.parents for r in roots) or files.private(path):
        return None
    return path


ASKS_TRUST = ("claude", "codex", "grok")  # the agents whose trust question a new chat may answer (tmux.accept_trust)


def trusted_by(agent: str) -> set[Path]:
    """The folders that agent itself trusts: Claude's list (trusted_folders), Codex's own (its config), the Cursor
    CLI's markers, Grok's own list. Anything running here can add to the last three, so they only ever say what
    the agent will do on its own: a trust question is answered for the user only after their own confirm (crew_new)."""
    if agent == "claude":
        found = trusted_folders(None)
    elif agent == "codex":
        found = minions._codex_trusted()
    elif agent == "cursor":
        found = [folder for _, folder in cursor_trusted()]
    elif agent == "grok":
        found = grok_acp.trusted_folders()
    else:
        found = []
    out = set()
    for folder in found:
        with contextlib.suppress(OSError, RuntimeError):
            out.add(folder.resolve())
    return out


def trust_answer(agent: str, folder: Path, said_yes: bool) -> bool | None:
    """Whether a new chat answers the agent's trust question for that folder: None when it won't ask (not one
    that asks, or the folder already trusted by that agent), True only when the user said yes on the phone (a
    typed folder, or trust: true after the same confirm), else False: the question waits in tmux. A listed
    folder can come from anything running here (a tmux pane's folder, a Cursor marker): answering for it unseen
    would let that folder's own settings run."""
    if agent not in ASKS_TRUST or folder.resolve() in trusted_by(agent):
        return None
    return said_yes


async def crew_folders(request: web.Request) -> web.Response:
    """A new chat's choices: the folders it can start in (start_folders), each with which installed agents
    already trust it (trusted: {agent: bool}; an untrusted one gets the same confirm as a typed folder on the
    phone), the agents installed, and the user's own launchers ([{name, agent}], never their command: the phone
    only names one). The launchers are read again each time: a new file shows without a restart."""
    trusted(request)
    loop = asyncio.get_running_loop()
    folders = await loop.run_in_executor(None, start_folders)
    agents_here = tmux.available()
    offered, skipped = await loop.run_in_executor(None, read_launchers) if shutil.which("tmux") else ([], {})
    for file, why in skipped.items():
        log(HANDSFREE_LOG, f"launcher {file} not offered: {why}")
    asked = [*agents_here, *sorted({one.agent for one in offered} - set(agents_here))]
    trusts = {agent: await loop.run_in_executor(None, trusted_by, agent) for agent in asked}
    listed = [{"path": str(f), "name": "home" if f == Path.home() else f.name,
               "trusted": {agent: f.resolve() in trusts[agent] for agent in asked}} for f in folders]
    return web.json_response({"folders": listed, "agents": agents_here,
                              "launchers": [{"name": one.name, "agent": one.agent} for one in offered]})


def usage_of(target: Speaker) -> dict:
    """That agent's plan limits and context, the numbers the phone draws as bars (voice/usage.py). A Cursor CLI
    chat has no composer record: its account limits still come from the hidden CLI, and context only when a record has it."""
    if target.agent == "claude":
        return usage.claude(target.session)
    if target.agent == "codex":
        return usage.codex(target.session)
    if target.agent == "cursor" and cursor_bridge.chat_of(target.session):
        record = cursor_bridge.composer(cursor_bridge.chat_of(target.session)) or {}
        if record:
            return usage.cursor(record)
        limits, notes = usage.cursor_plan()
        if limits or notes:
            return {"model": "", "limits": limits, "context": None, "notes": notes}
    return {}


async def crew_usage(request: web.Request) -> web.Response:
    """The phone's /usage and /context: that agent's plan limits and context, as numbers for bars (voice/usage.py):
    {"agent", "model", "limits": [{label, percent, resets}], "context": {percent, size, used, parts}, "notes"}."""
    trusted(request)
    session = request.query.get("session", "")
    target = next((s for s in recent_speakers() if s.session == session), None)
    if not target:
        return web.json_response({"note": "That agent isn't on the crew."}, status=404)
    loop = asyncio.get_running_loop()
    found = await loop.run_in_executor(None, usage_of, target)
    if not found:
        return web.json_response({"note": f"{target.agent.capitalize()} hasn't reported its usage here yet."})
    return web.json_response({"agent": target.agent, **found})


async def crew_usage_tell(request: web.Request) -> web.Response:
    """Type the readout into the agent. {session, which: usage|context}. The bars stay on the phone. Not typed as
    the slash command: that would open a panel and wait."""
    trusted(request)
    try:
        body = await request.json()
        session = str(body.get("session", ""))
        which = str(body.get("which", "usage"))
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    target = next((s for s in recent_speakers() if s.session == session), None)
    if not target:
        return web.json_response({"note": "That agent isn't on the crew."}, status=404)
    loop = asyncio.get_running_loop()
    found = await loop.run_in_executor(None, usage_of, target)
    if not found:
        return web.json_response({"note": f"{target.agent.capitalize()} hasn't reported its usage here yet."})
    text = usage.words(found, "context" if which == "context" else "usage")
    got, why = await loop.run_in_executor(None, to_agent, text, session, Heard.TEXTED, False)
    return web.json_response({"to": got} if got else {"note": why})


async def away(request: web.Request) -> web.Response:
    """Away on or off (the phone's /away): {"on": bool} sets it, {} toggles it. {"away": bool}."""
    trusted(request)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    on = body.get("on") if isinstance(body, dict) and isinstance(body.get("on"), bool) else not AWAY.exists()
    set_away(on)
    log(HANDSFREE_LOG, "away: hands-free not listening, talkback texts the phone" if on else "back: away is off")
    return web.json_response({"away": on})


async def away_state(request: web.Request) -> web.Response:
    """Whether the user is away, for the phone's avatar: {"away": bool}."""
    trusted(request)
    return web.json_response({"away": AWAY.exists()})


async def voices_state(request: web.Request) -> web.Response:
    """How the agents sound: the mode, and the voice each one is using now."""
    trusted(request)
    return web.json_response(voices.public())


async def voices_save(request: web.Request) -> web.Response:
    """A change from the voices sheet: {mode, voice, agent, again}."""
    trusted(request)
    try:
        change = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="expected JSON")
    if not isinstance(change, dict):
        raise web.HTTPBadRequest(text="expected JSON")
    return web.json_response(voices.apply(change))


async def voices_preview(request: web.Request) -> web.Response:
    """One short line in a voice, as a file the phone can play: {"voice"} -> {"url", "name", "size"}."""
    trusted(request)
    try:
        voice = str((await request.json()).get("voice", ""))
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    loop = asyncio.get_running_loop()
    try:
        path = await loop.run_in_executor(None, voices.sample, voice)
    except Exception as exc:  # noqa: BLE001 - Kokoro missing or a bad render: said, not a traceback to the phone
        log(HANDSFREE_LOG, f"voice preview: {exc}")
        return web.json_response({"note": "Couldn't make that preview."}, status=500)
    if path is None:
        return web.json_response({"note": "That isn't one of the voices."}, status=400)
    def posted(path):
        meta = files.post(path, "", "handsfree", "")
        files.delivered(meta)  # a preview is for the phone to play, not a file waiting in the call chat
        return meta

    meta = await loop.run_in_executor(None, posted, path)
    return web.json_response({"url": files.link(meta), "name": meta["name"], "size": meta["size"]})


def _push_picture(meta: dict, target: Speaker) -> str:
    """Off a call, the picture is a notification the phone opens in this chat. "" when that push landed, or a call
    will show it. A note when the phone did not get it: the route must not say the picture was sent."""
    if in_call():
        return ""
    if not CALL_RING.exists() or not CALL_ORIGIN.exists():
        return "The picture is saved. The phone hasn't connected, so it wasn't sent."
    origin = CALL_ORIGIN.read_text().strip()
    body = json.dumps({"agent": target.agent, "session": target.session, "why": meta["text"],
                       "file": {"url": origin + files.link(meta), "name": meta["name"], "type": meta["type"],
                                "size": meta["size"]}}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(CALL_RING.read_text().strip(), data=body,
                                                      headers={"Content-Type": "application/json"}), timeout=10).close()
        files.delivered(meta)
    except (OSError, ValueError):
        return "The picture is saved, but it didn't reach the phone."
    return ""


async def show_windows(request: web.Request) -> web.Response:
    """Windows the phone can ask for a picture of: [{id, app, title}]."""
    trusted(request)
    found = await asyncio.get_running_loop().run_in_executor(None, screenshot.windows)
    return web.json_response({"windows": found})


async def show_send(request: web.Request) -> web.Response:
    """A picture into this chat. {session, what: pane|screen|window|find, id, query, words}."""
    trusted(request)
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="expected JSON")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="expected JSON")
    session = str(body.get("session", ""))
    what = str(body.get("what", "pane"))
    target = next((s for s in recent_speakers() if s.session == session), None)
    if target is None:
        return web.json_response({"note": f"That agent isn't known to {own_name()}."}, status=404)
    loop = asyncio.get_running_loop()
    wid = str(body.get("id", ""))
    if what == "find":
        hits = screenshot.matching(await loop.run_in_executor(None, screenshot.windows), str(body.get("query", "")))
        if len(hits) != 1:
            note = "No window matches that." if not hits else "Several windows match. Pick one."
            return web.json_response({"matches": hits, "note": note})
        what, wid = "window", hits[0]["id"]
        label = hits[0].get("title") or hits[0].get("app") or "a window"
    elif what == "screen":
        label = "the whole screen"
    elif what == "window":
        listed = await loop.run_in_executor(None, screenshot.windows)
        match = next((item for item in listed if item["id"] == wid), None)
        label = (match["title"] or match["app"]) if match else "a window"
    else:
        label = ""
    pane = target.tab.address if target.tab and target.tab.owner == "tmux" else ""
    path, why = await loop.run_in_executor(None, lambda: screenshot.take(what, wid, pane, label))
    if path is None:
        return web.json_response({"note": why})
    words = str(body.get("words", "")).strip() or "Here."
    meta = await loop.run_in_executor(None, files.post, path, words, target.agent, target.session)
    note = await loop.run_in_executor(None, _push_picture, meta, target)
    if note:
        return web.json_response({"note": note, "name": meta["name"]})
    return web.json_response({"ok": True, "name": meta["name"]})


async def chat_workflows(request: web.Request) -> web.Response:
    """A Claude chat's newest workflow runs, each with its phases and agents (voice/workflows.py): the phone's
    workflow sheet and /workflow."""
    trusted(request)
    session = request.query.get("session", "")
    found = await asyncio.get_running_loop().run_in_executor(None, workflows.runs, session)
    return web.json_response({"runs": found})


async def phone_voice_manifest(request: web.Request) -> web.Response:
    """The voice files the phone downloads to speak talkback itself (voice/phonevoice.py): names, sizes, SHA-256."""
    trusted(request)
    found = await asyncio.get_running_loop().run_in_executor(None, phonevoice.manifest)
    if found is None:
        return web.json_response({"error": "not prepared: python -m voice.phonevoice prepare"}, status=404)
    return web.json_response(found)


async def phone_voice_file(request: web.Request) -> web.StreamResponse:
    """One of those files, by its exact listed name only (espeak data: fixed relative paths); ranges resume."""
    trusted(request)
    path = phonevoice.model_file(request.match_info["name"])
    if path is None:
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "no-store"})


async def phone_asr_manifest(request: web.Request) -> web.Response:
    """The speech-to-text files the phone downloads to hear a call itself when the line is bad (voice/phoneasr.py):
    names, sizes, SHA-256, and the hint words as they stand now."""
    trusted(request)
    found = await asyncio.get_running_loop().run_in_executor(None, phoneasr.manifest)
    if found is None:
        why = "not prepared, or a file isn't the pinned one: python -m voice.phoneasr prepare"
        return web.json_response({"error": why}, status=404)
    return web.json_response(found)


async def phone_asr_file(request: web.Request) -> web.StreamResponse:
    """One of those files, by its exact listed name only; ranges resume."""
    trusted(request)
    path = phoneasr.model_file(request.match_info["name"])
    if path is None:
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "no-store"})


async def chat_minions(request: web.Request) -> web.Response:
    """The delegated job containing this chat, shaped for its strip and hand-off sheet, and the chat's own helpers
    (Claude's subagents and workflow runs: status only, voice/subagents.py)."""
    trusted(request)
    session = request.query.get("session", "")
    loop = asyncio.get_running_loop()
    found = await loop.run_in_executor(None, chains.view, session)
    helpers = await loop.run_in_executor(None, _helpers, session)
    return web.json_response({"chain": found or None, "subagents": helpers})


def _helpers(session: str) -> list[dict]:
    """A Claude chat's own helpers for the strip; never fails the strip it rides along with."""
    if not session.startswith("claude-"):
        return []
    try:
        return subagents.helpers(session)
    except Exception as e:  # noqa: BLE001 (Claude's record format may change under us)
        print(f"subagents: couldn't read {session}'s helpers: {e}", file=sys.stderr)
        return []


async def chat_minion_view(request: web.Request) -> web.Response:
    """Refresh the chat the phone is visibly showing and return its delegated job."""
    trusted(request)
    try:
        session = str((await request.json()).get("session", "")).strip()
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    if not session:
        return web.json_response({"note": "No chat named."}, status=400)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, chains.note_phone_view, session)
    found = await loop.run_in_executor(None, chains.view, session)
    helpers = await loop.run_in_executor(None, _helpers, session)
    return web.json_response({"chain": found or None, "subagents": helpers})


async def chat_minion_decide(request: web.Request) -> web.Response:
    """Answer an end request without discarding words typed into that child."""
    trusted(request)
    try:
        body = await request.json()
        session = str(body.get("session", "")).strip()
        decision = str(body.get("decision", "")).strip().lower()
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    if not session or decision not in ("end", "keep"):
        return web.json_response({"note": "Choose End or Keep for one delegated chat."}, status=400)
    loop = asyncio.get_running_loop()
    claimed = await loop.run_in_executor(None, chains.decide_end, session, decision)
    if not claimed:
        return web.json_response({"note": "That end request is no longer waiting."}, status=409)
    if decision == "keep":
        return web.json_response({"ok": True})
    code = await loop.run_in_executor(None, lambda: minions.end_session(session, force=True))
    if code:
        await loop.run_in_executor(None, chains.restore_end, session, "end failed")
        return web.json_response({"note": "That chat could not be ended; its words were kept."}, status=409)
    return web.json_response({"ok": True})


async def chat_plan(request: web.Request) -> web.Response:
    """The plan for the agent whose chat the phone shows: its steps and how many are done, the one it touched last,
    or ?plan= when that is one of this chat's own plans; "plans" lists them all. {"note"} when it has none."""
    trusted(request)
    session = request.query.get("session", "")
    choice = request.query.get("plan", "")
    target = next((s for s in recent_speakers() if s.session == session), None)
    if target is None:
        return web.json_response({"note": f"That agent isn't known to {own_name()}."}, status=404)
    loop = asyncio.get_running_loop()
    project = await loop.run_in_executor(None, project_of, target)
    plan = await loop.run_in_executor(None, plans.of_session, session, project, choice or None)
    if plan is None and choice:
        return web.json_response({"note": "That plan isn't one of this chat's."}, status=404)
    if plan is None:
        return web.json_response({"note": "This chat has no plan."})
    return web.json_response(plan)


async def chat_plan_build(request: web.Request) -> web.Response:
    """The user approved the plan: the agent is told to build it and to keep the document updated."""
    trusted(request)
    try:
        body = await request.json()
        session = str(body.get("session", ""))
        choice = str(body.get("plan") or "")  # the plan the phone shows, when it is one of this chat's own
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    target = next((s for s in recent_speakers() if s.session == session), None)
    if target is None:
        return web.json_response({"note": f"That agent isn't known to {own_name()}."}, status=404)
    loop = asyncio.get_running_loop()
    project = await loop.run_in_executor(None, project_of, target)
    plan = await loop.run_in_executor(None, plans.of_session, session, project, choice or None)
    if plan is None and choice:
        return web.json_response({"note": "That plan isn't one of this chat's."}, status=404)
    if plan is None:
        return web.json_response({"note": "This chat has no plan."}, status=404)
    got, why = await loop.run_in_executor(None, to_agent, plans.approval(plan), session, Heard.TEXTED, False)
    return web.json_response({"to": got} if got else {"note": why})


async def usage_overview(request: web.Request) -> web.Response:
    """The phone's Usage tab: every AI's plan limits at once, with when each resets (voice/usage.py)."""
    trusted(request)
    fresh = request.query.get("fresh") == "1"  # pulled down: Cursor's plan read again, not the one kept 10 minutes
    return web.json_response({"agents": await asyncio.get_running_loop().run_in_executor(None, usage.overview, fresh)})


async def cursor_chats(request: web.Request) -> web.Response:
    """Every Cursor editor chat that can be opened again, active or quiet, newest first (the user's wish,
    2026-11-17): {"chats": [{session, name, where, updated, status, open}]}, open when its window is open now."""
    trusted(request)
    loop = asyncio.get_running_loop()
    chats = await loop.run_in_executor(None, cursor_bridge.all_chats)
    open_projects = {cursor_bridge.project_of(c["folder"]) for c in chats
                     if cursor_bridge.windows_of(cursor_bridge.project_of(c["folder"]))}
    return web.json_response({"chats": [
        {"session": f"cursor-{c['chat']}", "name": c["name"], "where": Path(c["folder"]).name,
         "updated": c["updated"], "status": c["status"],
         "open": cursor_bridge.project_of(c["folder"]) in open_projects} for c in chats[:200]]})


async def cursor_chat_open(request: web.Request) -> web.Response:
    """One of those chats, opened in Cursor (its window first, when it's closed) and on the crew from now on:
    {"session"} → {"session", "name"} and the crew, or {"note"} why not."""
    trusted(request)
    try:
        chat = cursor_bridge.chat_of(str((await request.json()).get("session", "")))
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    loop = asyncio.get_running_loop()
    found = next((c for c in await loop.run_in_executor(None, cursor_bridge.all_chats) if c["chat"] == chat), None)
    if not found:
        return web.json_response({"note": "Cursor doesn't have that chat any more."}, status=404)
    if not await loop.run_in_executor(None, cursor_bridge.open_anywhere, chat, found["folder"]):
        return web.json_response({"note": f"Cursor didn't open it: is {own_name()} unlocked, with Henchline's bridge "
                                          "in Cursor?"})
    speaker = Speaker(f"cursor-{chat}", "cursor", Path(found["folder"]).name)
    await loop.run_in_executor(None, speaker.remember)
    return web.json_response({"session": speaker.session, "name": found["name"], **await loop.run_in_executor(None, agents)})


async def crew_new(request: web.Request) -> web.Response:
    """A new chat: the agent started in its own tmux window in one of those folders (nothing else: the phone names
    one from the list), registered, and its session returned with the crew."""
    trusted(request)
    try:
        body = await request.json()
        folder, agent, typed = str(body.get("folder", "")), str(body.get("agent", "claude")), bool(body.get("typed"))
        confirmed = body.get("trust") is True  # the user said yes on the phone's confirm, as for a typed folder
        model = str(body.get("model", ""))
        settings = body.get("params") if isinstance(body.get("params"), dict) else {}
        named = str(body["launcher"]) if "launcher" in body else None
    except (ValueError, AttributeError, TypeError):
        raise web.HTTPBadRequest(text="expected JSON")
    loop = asyncio.get_running_loop()
    launcher = None
    if named is not None:
        # A launcher brings its own agent and picks its own model: a request naming those too is not one the phone
        # makes, and isn't guessed at. Only a name comes from the phone, never a command: the file is read here
        if any(key in body for key in ("agent", "model", "params")):
            return web.json_response({"note": "A launcher picks its own agent and model: send launcher alone."},
                                     status=400)
        offered, skipped = await loop.run_in_executor(None, read_launchers)
        launcher = next((one for one in offered if one.name == named), None)
        if launcher is None:
            why = skipped.get(f"{named}.json")
            return web.json_response({"note": f"{named} isn't a launcher {own_name()} offers"
                                              + (f": {why}." if why else ".")}, status=400)
        agent = launcher.agent
    match = next((f for f in await loop.run_in_executor(None, start_folders) if str(f) == folder), None)
    if match is None and typed:  # a path the user typed (and confirmed trusting): any folder of theirs that exists
        match = typed_folder(folder)
        if match is None:
            return web.json_response({"note": f"Not a folder of yours on {own_name()}: {folder}"}, status=400)
    if match is None or (launcher is None and agent not in tmux.available()):
        return web.json_response({"note": f"Not a folder or agent {own_name()} offers."}, status=400)
    if model and settings and tmux.checked(agent, model, {str(k): str(v) for k, v in settings.items()}) is None:
        return web.json_response({"note": f"{agent} has no such setting for {model}."}, status=400)
    known = ({m["id"] for m in await loop.run_in_executor(None, tmux.models, agent)}
             | {m["id"] for m in tmux.menu(agent)})
    if model and model not in known:
        return web.json_response({"note": f"{agent} has no model {model}."}, status=400)
    who = launcher.name if launcher else agent.capitalize()  # what the phone and its notices call it
    tab = await loop.run_in_executor(None, functools.partial(tmux.start, agent, match, model,
                                                             {str(k): str(v) for k, v in settings.items()},
                                                             launcher=launcher))
    if not tab:
        return web.json_response({"note": f"{who} didn't start."}, status=500)
    # A folder the agent doesn't trust yet makes it ask first: answered (once that exact question is on screen)
    # only when the user said yes on the phone (trust_answer), else it waits in tmux
    answer = await loop.run_in_executor(None, trust_answer, agent, match, typed or confirmed)
    accepted = False
    if answer is not None:
        name = agent.capitalize()
        wait = 8.0 if agent == "codex" else 12.0
        accepted = answer and await loop.run_in_executor(None, tmux.accept_trust, tab, match, agent, wait)
        log(HANDSFREE_LOG, f"{name}'s trust for {match} {'accepted' if accepted else 'left to answer in tmux'}")
        if accepted:  # said on the phone too: a request from anything else on the tailnet can't do this unseen
            loop.run_in_executor(None, notice, f"{name} now trusts a folder",
                                 f"Started from a new chat, {name}'s trust question was answered yes for {match.name}.")
    pid = await loop.run_in_executor(None, tmux.pane_pid, tab)
    await loop.run_in_executor(None, spawned, lambda alive: [*alive[-49:], {"pane": tab.address, "pid": pid}])
    log(HANDSFREE_LOG, f"started {agent}{f' from {launcher.name}' if launcher else ''} in {match} "
                       f"(tmux {tab.address}) from the phone")
    up = False
    for _ in range(16):  # the pane alone is asked (cheap) until the agent runs in it, then the desktop once
        if up := await loop.run_in_executor(None, desktop().terminals.agent_running, tab):
            break
        await asyncio.sleep(0.5)
    failed = await loop.run_in_executor(None, tmux.launcher_failure, tab, launcher, up) if launcher else ""
    # Every start is told to the phone: the agent runs commands without asking (auto mode, Run Everything, Codex's
    # reviewer), so one started by anything else on the tailnet can't go unseen. A launcher whose command has its
    # own permission words runs with those (tmux.start adds none of Henchline's). A launcher that failed says why
    # Not awaited: a slow ntfy mustn't hold up the chat. Only the folder's name goes to ntfy.sh, never its path
    # One whose trust question was left unanswered runs nothing yet, and the phone is told that instead
    waits = answer is not None and not accepted
    own = permissions.launcher_level(launcher)[1] if launcher else []
    runs = (f"It runs with {who}'s own permission words ({' '.join(own)})" if own
            else "It runs commands without asking")
    if failed:  # a pane still running without the agent is left to look at; a dead one is already closed
        there = await loop.run_in_executor(None, tmux.pane_there, tab)
        said = failed + (" `tmux attach -t henchline` to look." if there else "")
    elif waits:
        said = "It is waiting at its trust question for that folder: `tmux attach -t henchline` to answer it."
    else:
        said = f"{runs}; `tmux attach -t henchline` to watch."
    loop.run_in_executor(None, notice, f"{who} started in {match.name}", f"From a new chat, in {match.name}. {said}")
    if failed:
        log(HANDSFREE_LOG, f"launcher {launcher.name}: {failed}")
        return web.json_response({"note": said}, status=500)
    # The pane is brand new: no record of that tab can be its agent (a pane id is reused after a tmux restart)
    for old in [s for s in recent_speakers() if s.tab == tab]:
        (SPEAKERS / f"{old.session}.json").unlink(missing_ok=True)
    await loop.run_in_executor(None, routing.discover_all)
    found = next((s for s in recent_speakers() if s.tab == tab), None)
    if found:
        return web.json_response({"session": found.session, **await loop.run_in_executor(None, agents)})
    return web.json_response({"note": f"{who} started, but didn't show up: pull down to refresh."}, status=504)


# Words a Cursor model's listed name ends with that its /model picker doesn't use ("Claude Opus 5 1M Thinking" is
# "Claude Opus 5" there)
CURSOR_TRIM = {"low", "medium", "high", "extra", "fast", "thinking", "max", "1m", "500k", "300k", "(no", "zdr)"}


def project_of(target: Speaker) -> Path | None:
    """The folder an agent works in: Claude's from its session log, else its workspace folder under home."""
    if target.agent == "claude":
        uuid = target.session.removeprefix("claude-")
        for log_file in (Path.home() / ".claude/projects").glob(f"*/{uuid}.jsonl"):
            try:
                for entry in backwards(log_file, most=4 * 1024 * 1024):
                    if entry.get("cwd"):
                        return Path(entry["cwd"])
            except OSError:
                pass
    folder = Path.home() / target.where if target.where else None
    return folder if folder and folder.is_dir() else None


async def crew_commands(request: web.Request) -> web.Response:
    """The "/" list for the agent whose chat the phone shows (?session=): the phone's own actions, the agent's
    built-ins that work typed in, and the user's and its project's commands and skills."""
    trusted(request)
    session = request.query.get("session", "")
    target = next((s for s in recent_speakers() if s.session == session), None)
    if target is None:
        return web.json_response({"note": f"That agent isn't known to {own_name()}."}, status=404)
    loop = asyncio.get_running_loop()
    project = await loop.run_in_executor(None, project_of, target)
    listed = await loop.run_in_executor(None, commands.listed, target.agent, project)
    if target.agent == "cursor" and not cursor_bridge.chat_of(session):  # the CLI: no /rename known in it
        listed = [c for c in listed if c["name"] != "rename"]
    return web.json_response({"agent": target.agent, "commands": listed})


async def crew_models(request: web.Request) -> web.Response:
    """The models an agent can start with (?agent=) or switch to (?session=), and whether a running one can switch."""
    trusted(request)
    loop = asyncio.get_running_loop()
    agent = request.query.get("agent", "")
    session = request.query.get("session", "")
    switchable = False
    if session:
        target = next((s for s in recent_speakers() if s.session == session), None)
        if target is None:
            return web.json_response({"note": f"That agent isn't known to {own_name()}."}, status=404)
        agent = target.agent
        # Codex's /model only opens a picker; a Cursor editor chat switches through the bridge (Cursor's own
        # "Switch to Model Slug", found 2026-11-16 after its "cycle model" proved out of reach)
        switchable = ((agent == "claude" and bool(target.tab)) or target.in_cli_screen
                      or bool(cursor_bridge.chat_of(target.session)))
        switchable = switchable and not target.launcher  # its launcher picks the model
        now = await loop.run_in_executor(None, model_in_use, target)
    else:
        now = ""
    if request.query.get("only") == "now":  # a chat opening: just what it is using, not the whole list
        label = await loop.run_in_executor(None, model_label, target) if session else ""
        mode = await loop.run_in_executor(None, plan_mode, target) if session else ""
        return web.json_response({"agent": agent, "switch": switchable, "now": now, "label": label, "mode": mode})
    agent_menu = await loop.run_in_executor(None, tmux.menu, agent)
    if agent_menu and (not session or agent == "claude"):  # Claude and Codex: the same menu as Cursor's
        current = {"model": claude_model_id(target) if session else "", "params": {}}
        if session and agent == "claude":  # its effort from its log; its context as the label guesses it
            context = claude_context(target)
            plain = {"1M": "1m"}.get(context, "standard" if context else "")
            current["params"] = {k: v for k, v in (("effort", claude_effort(target)), ("context", plain)) if v}
        return web.json_response({"agent": agent, "switch": switchable or not session, "now": now,
                                  "menu": agent_menu, "current": current})
    chat = cursor_bridge.chat_of(session) if session else ""
    if chat and target.in_editor:  # Cursor's own menu: models with their settings, and what the chat is on
        current = {"model": cursor_bridge.chat_model(chat),
                   "params": {p["id"]: str(p.get("value")) for p in cursor_bridge.params_of(chat)}}
        models = await loop.run_in_executor(None, cursor_bridge.catalog)
        shown = [m for m in models if m["on"] or m["id"] == current["model"]]
        return web.json_response({"agent": agent, "switch": True, "now": now, "menu": shown, "current": current})
    # The Cursor CLI: the same menu, from Cursor's catalog. A Grok chat has its own list (`grok models`), below.
    if session and agent == "cursor" and target.in_cli_screen:
        slugs = [m["id"] for m in await loop.run_in_executor(None, tmux.models, "cursor")]
        shown = cursor_cli.menu(await loop.run_in_executor(None, cursor_bridge.catalog), slugs)
        if shown:
            current = await loop.run_in_executor(None, cursor_cli.saved, chat) if chat else {"model": "", "params": {}}
            if not current.get("model") and target.tab and target.tab.owner == tmux.OWNER:
                pane = await loop.run_in_executor(
                    None, lambda: tmux.out("capture-pane", "-p", "-t", target.tab.address).splitlines())
                current = cursor_cli.reading(cursor_cli.shown_model(pane), shown)
            return web.json_response({"agent": agent, "switch": switchable, "now": now, "menu": shown,
                                      "current": current})
    return web.json_response({"agent": agent, "switch": switchable, "now": now,
                              "models": await loop.run_in_executor(None, tmux.models, agent)})


def claude_context(target: Speaker) -> str:
    """The context a Claude session runs with, as Claude reported it to its status line ("1M", "200K"); "" when
    it hasn't (no status line set up, or not refreshed yet)."""
    uuid = target.session.removeprefix("claude-")
    if not re.fullmatch(r"[0-9a-f-]{36}", uuid):
        return ""
    status = read_json(Path.home() / ".local/state/ptt/claude-status" / f"{uuid}.json")
    model = status.get("model") if isinstance(status, dict) else None
    shown = str((model or {}).get("display_name", "")) if isinstance(model, dict) else ""
    found = re.search(r"\((\d+[KM]) context\)", shown, re.I)
    if found:
        return found.group(1).upper()
    size = (status.get("context_window") or {}).get("context_window_size") if isinstance(status, dict) else None
    if not isinstance(size, int):
        return ""
    return f"{size // 1000}K" if size < 1_000_000 else "1M"


def claude_effort(target: Speaker) -> str:
    """The effort a Claude session runs at ("medium"): as Claude reports it to its status line, else as its last
    answer was asked for in its session log."""
    uuid = target.session.removeprefix("claude-")
    if not re.fullmatch(r"[0-9a-f-]{36}", uuid):
        return ""
    reported = read_json(Path.home() / ".local/state/ptt/claude-status" / f"{uuid}.json").get("effort")
    if isinstance(reported, dict):
        reported = reported.get("level") or reported.get("value")
    if isinstance(reported, str) and reported:
        return reported
    for log_file in (Path.home() / ".claude/projects").glob(f"*/{uuid}.jsonl"):
        try:
            with log_file.open("rb") as f:
                f.seek(max(0, log_file.stat().st_size - 300_000))
                found = re.findall(rb'"output_config":\{"effort":"([a-z]+)"', f.read())
        except OSError:
            continue
        if found:
            return found[-1].decode()
    return ""


def plan_mode(target: Speaker) -> str:
    """"plan" when that agent is in plan mode, else "agent", from the agent's own record, never its screen (the
    user's rule, 2026-11-17: the screen's placeholder text read as plan mode): Claude writes its permissionMode on
    every message in its session log; the Cursor CLI keeps "mode" in its chat store. "" when it can't be known."""
    if target.agent == "claude":
        logged = _claude_logged(target)
        seen = _seen_claude(target)
        # The chip's press is remembered until the log, which Claude writes on its next message, says the same thing
        if seen and logged and (seen == "plan") == (logged == "plan"):
            _forget_claude(target)
            seen = ""
        return seen or logged
    meta = cursor_meta(target)
    return ("plan" if meta.get("mode") == "plan" else "agent") if meta.get("mode") else ""


def _claude_uuid(target: Speaker) -> str:
    uuid = target.session.removeprefix("claude-")
    return uuid if re.fullmatch(r"[0-9a-f-]{36}", uuid) else ""


def _claude_logged(target: Speaker) -> str:
    """"plan" or "agent" from the last permissionMode in Claude's session log, or "" when it can't be read."""
    uuid = _claude_uuid(target)
    logs = list((Path.home() / ".claude/projects").glob(f"*/{uuid}.jsonl")) if uuid else []
    if len(logs) != 1:
        return ""
    try:
        with logs[0].open("rb") as f:
            f.seek(max(0, logs[0].stat().st_size - 4 * 1024 * 1024))
            found = re.findall(rb'"permissionMode":"([A-Za-z]+)"', f.read())
    except OSError:
        return ""
    return ("plan" if found[-1] == b"plan" else "agent") if found else ""


def _seen_claude(target: Speaker) -> str:
    uuid = _claude_uuid(target)
    if not uuid:
        return ""
    try:
        word = (CLAUDE_MODE / uuid).read_text().strip()
    except OSError:
        return ""
    return word if word in {"plan", "agent"} else ""


def _remember_claude(target: Speaker, word: str) -> None:
    uuid = _claude_uuid(target)
    if not uuid:
        return
    CLAUDE_MODE.mkdir(parents=True, exist_ok=True)
    (CLAUDE_MODE / uuid).write_text("plan" if word == "plan" else "agent")


def _forget_claude(target: Speaker) -> None:
    uuid = _claude_uuid(target)
    if uuid:
        (CLAUDE_MODE / uuid).unlink(missing_ok=True)


def _presses_stopped(target: Speaker) -> bool:
    """Shift+Tab already landed somewhere the chip must not press again."""
    uuid = _claude_uuid(target)
    return bool(uuid) and (CLAUDE_MODE / f"{uuid}.stopped").is_file()


def _stop_presses(target: Speaker) -> None:
    uuid = _claude_uuid(target)
    if not uuid:
        return
    CLAUDE_MODE.mkdir(parents=True, exist_ok=True)
    (CLAUDE_MODE / f"{uuid}.stopped").write_text("stopped")


def _allow_presses(target: Speaker) -> None:
    uuid = _claude_uuid(target)
    if uuid:
        (CLAUDE_MODE / f"{uuid}.stopped").unlink(missing_ok=True)


def _footer(address: str) -> str:
    return commands.claude_mode_word(tmux.out("capture-pane", "-p", "-t", address))


def _watch_footer(address: str, before: str, seconds: float = 2.4) -> str:
    """The footer after a press, read until it moves, says bypass, or the wait is up. One quick read can miss it."""
    deadline = time.time() + seconds
    after = before
    while True:
        after = _footer(address)
        if after == "bypass" or (after and after != before) or time.time() >= deadline:
            return after
        time.sleep(0.3)


def _may_press_tab(target: Speaker) -> str:
    """"" when Shift+Tab is safe to try, otherwise the note. Refuses a command line or settings that can reach
    bypass permissions, and a project that can't be found (its settings would go unread)."""
    pid = desktop().terminals.agent_pid(target.tab) or target.pid
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes() if pid else b""
    except OSError:
        raw = b""
    project = project_of(target)
    if (not raw or project is None or commands.skips_permissions(raw)
            or commands.settings_skip_permissions(commands.claude_settings(project))):
        return "This Claude can reach bypass permissions, so the chip won't press Shift+Tab. Leave it with Build this."
    return ""


def leave_claude_plan(target: Speaker) -> tuple[str, str]:
    """One Shift+Tab out of plan mode. (mode, note). Refuses while Claude is busy, when its command line or its
    settings can reach bypass permissions, or when an earlier press already landed badly. The press is confirmed
    on the footer. A miss, or bypass, stops further presses: the chip stays on plan and does not send another."""
    if not target.tab or target.tab.owner != tmux.OWNER:
        return "plan", "Claude isn't in a terminal I can switch."
    if claude_working(target) is not False:
        return "plan", "Claude is busy. The chip waits until it is idle."
    address = target.tab.address
    if _presses_stopped(target):
        word = _footer(address)
        if word and word not in {"plan", "bypass"}:  # the user moved it in the terminal
            _allow_presses(target)
            _remember_claude(target, "agent")
            return "agent", ""
        return "plan", "The chip won't press Shift+Tab again. Switch it in Claude's terminal."
    why = _may_press_tab(target)
    if why:
        return "plan", why
    before = _footer(address)
    if before == "bypass":
        _stop_presses(target)
        log(HANDSFREE_LOG, "plan chip: Claude is on bypass permissions: not pressing")
        return "plan", "Claude is on bypass permissions, so the chip won't press Shift+Tab."
    tmux.tmux("send-keys", "-t", address, "BTab")
    verdict = commands.shift_tab_result(before, _watch_footer(address, before))
    if verdict == "stop":
        _stop_presses(target)
        log(HANDSFREE_LOG, "plan chip: Shift+Tab missed or landed on bypass: no further press")
        return "plan", "That press didn't leave plan mode cleanly, so I won't press Shift+Tab again. Switch it in Claude's terminal."
    _allow_presses(target)
    _remember_claude(target, "agent")
    return "agent", ""


def enter_claude_plan(target: Speaker) -> tuple[str, str]:
    """Ask Claude for plan mode with its own /plan. Only while it is idle, and only in a terminal. The chip
    remembers plan only once the footer says so, so the next tap cannot Shift+Tab out of some other mode."""
    mode = plan_mode(target) or "agent"
    if claude_working(target) is not False:
        return mode, "Claude is busy. The chip waits until it is idle."
    if not target.tab or target.tab.owner != tmux.OWNER:
        return mode, "Claude isn't in a terminal I can switch."
    if _presses_stopped(target):
        return mode, "The chip won't press keys in this Claude. Switch it in the terminal."
    address = target.tab.address
    before = _footer(address)
    if before == "bypass":
        _stop_presses(target)
        return mode, "Claude is on bypass permissions, so the chip won't type into it."
    if not desktop().terminals.type_line(target.tab, "/plan"):
        return mode, "Couldn't type /plan into Claude."
    verdict = commands.plan_command_result(_watch_footer(address, before))
    if verdict == "stop":
        _stop_presses(target)
        log(HANDSFREE_LOG, "plan chip: /plan showed bypass permissions: stopped")
        return mode, "That showed bypass permissions, so the chip won't press anything else. Switch it in Claude's terminal."
    if verdict != "plan":
        return mode, "Claude didn't switch to plan mode, so the chip was left as it was."
    _remember_claude(target, "plan")
    return "plan", "Plan mode on. Tap the chip again, once Claude is idle, to leave it."


def cursor_meta(target: Speaker) -> dict:
    """A Cursor CLI chat's own settings from its store, read only: mode (plan, debug, search, default),
    isRunEverything, approvalMode, …; {} when it can't be read."""
    chat = cursor_bridge.chat_of(target.session) if target.agent == "cursor" and target.in_cli_screen else ""
    stores = list((Path.home() / ".cursor/chats").glob(f"*/{chat}/store.db")) if chat else []
    if len(stores) != 1:
        return {}
    try:
        import sqlite3
        with contextlib.closing(sqlite3.connect(f"file:{stores[0]}?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute("select value from meta where key = '0'").fetchone()
        raw = row[0] if row else ""
        meta = json.loads(bytes.fromhex(raw).decode() if isinstance(raw, str) and re.fullmatch(r"[0-9a-f]+", raw) else raw)
    except Exception:  # noqa: BLE001 - unknown, not guessed
        return {}
    return meta if isinstance(meta, dict) else {}


def switch_cursor_mode(target: Speaker, want: str) -> str:
    """The Cursor CLI into plan or default mode, one Shift+Tab at a time, each checked in its own store (tested
    2026-11-17: it cycles plan, debug, search, default and leaves Run Everything and approvals alone). Stops on
    the mode wanted, or at once if anything else in its settings moves. The mode it is in at the end."""
    if not target.tab or target.tab.owner != tmux.OWNER:
        return ""
    before = cursor_meta(target)
    if not before.get("mode"):
        return ""
    keep = {k: before.get(k) for k in ("isRunEverything", "approvalMode")}
    for _ in range(5):
        if before.get("mode") == want:
            break
        tmux.tmux("send-keys", "-t", target.tab.address, "BTab")
        time.sleep(1.0)
        now = cursor_meta(target)
        if not now.get("mode") or {k: now.get(k) for k in keep} != keep:
            log(HANDSFREE_LOG, f"plan chip: Cursor's settings moved or went unreadable ({now.get('mode')}): stopped")
            return str(now.get("mode") or "")
        if now.get("mode") == before.get("mode"):  # the press went elsewhere (a question on its screen): no more
            log(HANDSFREE_LOG, "plan chip: Cursor's mode didn't move with Shift+Tab: stopped")
            return str(now.get("mode"))
        before = now
    return str(before.get("mode") or "")


async def crew_plan(request: web.Request) -> web.Response:
    """The plan chip: {session} enters plan mode, or leaves it if the terminal is already planning. {"mode"}."""
    trusted(request)
    try:
        session = str((await request.json()).get("session", ""))
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    target = next((s for s in recent_speakers() if s.session == session), None)
    if target is None or target.agent not in ("claude", "cursor"):
        return web.json_response({"note": "Plan mode is there for Claude and Cursor."}, status=400)
    loop = asyncio.get_running_loop()
    known = await loop.run_in_executor(None, plan_mode, target)
    mode = known or "agent"
    # Each press checked in Cursor's own store. A Grok chat in a tab has no such store: it gets the note below.
    if target.agent == "cursor" and target.in_cli_screen:
        want = "default" if mode == "plan" else "plan"
        got = await loop.run_in_executor(None, switch_cursor_mode, target, want)
        if got:
            note = "" if got == want else (f"Cursor is in {got} mode: it didn't move further, so finish what's on its "
                                           "screen first, or switch it in its terminal.")
            return web.json_response({"mode": "plan" if got == "plan" else "agent", **({"note": note} if note else {})})
    if target.agent == "claude":
        if not known:
            return web.json_response({"note": "I can't tell whether Claude is in plan mode."}, status=409)
        step = leave_claude_plan if mode == "plan" else enter_claude_plan
        got, note = await loop.run_in_executor(None, step, target)
        body = {"mode": got or mode or "agent"}
        if note:
            body["note"] = note
        return web.json_response(body)
    return web.json_response({"mode": mode, "note": "Plan mode can't be switched from the phone for this agent yet. "
                                                    "Type /plan, or press Shift+Tab in its terminal."}, status=409)


def model_label(target: Speaker) -> str:
    """The model pill's words: the model, its effort and its context, short ("Opus 5.5 · medium · 1M")."""
    if target.agent == "claude":
        model = claude_model_id(target)
        if not model:
            return ""
        name = next((m["name"] for m in tmux.menu("claude") if m["id"] == model), model)
        # Its context only as Claude itself reports it (its status line's model name says "(1M context)"; see
        # agents/claude-status.py): never guessed (the user's rule, 2026-11-16)
        return " · ".join(x for x in (name, claude_effort(target), claude_context(target)) if x)
    chat = cursor_bridge.chat_of(target.session) if target.in_editor else ""
    if chat:
        used = cursor_bridge.chat_model(chat)
        entry = next((m for m in cursor_bridge.catalog() if m["id"] == used), None)
        settings = {p["id"]: str(p.get("value")) for p in cursor_bridge.params_of(chat)}
        effort = settings.get("reasoning_effort") or settings.get("reasoning") or ""
        context = settings.get("context", "").upper()
        fast = "fast" if settings.get("fast") == "true" else ""
        return " · ".join(x for x in ((entry or {}).get("name", used), effort, context, fast) if x)
    if target.agent == "cursor" and target.in_cli_screen:
        got = cursor_cli.saved(cursor_bridge.chat_of(target.session))
        entry = next((m for m in cursor_bridge.catalog() if m["id"] == got.get("model")), None)
        return cursor_cli.described(entry, got.get("params") or {})
    return ""


def claude_model_id(target: Speaker) -> str:
    """The exact model a Claude session last answered with ("claude-opus-5-5"), from its session log."""
    uuid = target.session.removeprefix("claude-")
    if not re.fullmatch(r"[0-9a-f-]{36}", uuid):
        return ""
    for log_file in (Path.home() / ".claude/projects").glob(f"*/{uuid}.jsonl"):
        with log_file.open("rb") as f:
            f.seek(max(0, log_file.stat().st_size - 2_000_000))
            tail = f.read().splitlines()
        for raw in reversed(tail):
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            model = (entry.get("message") or {}).get("model", "") if isinstance(entry, dict) else ""
            if entry.get("type") == "assistant" and not entry.get("isSidechain") and model.startswith("claude-"):
                return re.sub(r"-\d{8}$", "", model)
    return ""


def model_in_use(target: Speaker) -> str:
    """The model an agent is using now, when it can be seen: Claude's from its session log (any terminal), the
    Cursor CLI's and Codex's from their status line (tmux panes only: a Konsole tab's screen can't be read)."""
    if target.agent == "claude":
        uuid = target.session.removeprefix("claude-")
        if re.fullmatch(r"[0-9a-f-]{36}", uuid):
            for log_file in (Path.home() / ".claude/projects").glob(f"*/{uuid}.jsonl"):
                with log_file.open("rb") as f:
                    f.seek(max(0, log_file.stat().st_size - 2_000_000))
                    tail = f.read().splitlines()
                for raw in reversed(tail):  # the conversation's own last answer: not a side call (titles, subagents)
                    try:
                        entry = json.loads(raw)
                    except ValueError:
                        continue
                    model = (entry.get("message") or {}).get("model", "") if isinstance(entry, dict) else ""
                    main_answer = entry.get("type") == "assistant" and not entry.get("isSidechain")
                    if main_answer and model.startswith("claude-"):
                        # claude-opus-5-5 → Opus 5.5; a dated id's date (…-20250929) left out
                        family, *version = [p for p in model.removeprefix("claude-").split("-")
                                            if not re.fullmatch(r"\d{8}", p)]
                        return f"{family.capitalize()} {'.'.join(version)}".strip()
        return ""
    if target.in_editor and (chat := cursor_bridge.chat_of(target.session)):  # Cursor's store: its id, named
        # Named as Cursor's own menu names it: the model, then its effort ("Grok 4.7 Extra High"), from its catalog
        used = cursor_bridge.chat_model(chat)
        settings = {p["id"]: str(p.get("value")) for p in cursor_bridge.params_of(chat)}
        entry = next((m for m in cursor_bridge.catalog() if m["id"] == used), None)
        if entry is None:
            return used
        effort = next((v["name"] for p in entry["params"] if p["id"] in ("reasoning_effort", "reasoning")
                       for v in p["values"] if v["value"] == settings.get(p["id"])), "")
        return f"{entry['name']} {effort}".strip()
    if target.agent == "cursor" and target.in_cli_screen:
        got = cursor_cli.saved(cursor_bridge.chat_of(target.session))
        if got.get("model"):
            entry = next((m for m in cursor_bridge.catalog() if m["id"] == got["model"]), None)
            return cursor_cli.described(entry, got.get("params") or {})
    if not target.tab or target.tab.owner != tmux.OWNER:
        return ""
    lines = tmux.out("capture-pane", "-p", "-t", target.tab.address).splitlines()
    if target.in_cli_screen:  # the Cursor CLI's status line, or Grok's prompt footer
        return cursor_cli.shown_model(lines)
    if target.agent == "codex":  # "gpt-5.6-sol xhigh · ~/project"
        found = [m.group(1) for line in lines if (m := re.match(r"\s*(\S+(?: \S+)?) · [~/]", line))]
        return found[-1] if found else ""
    return ""


def switch_cursor_plain(target: Speaker, model_id: str) -> str:
    """A Cursor CLI chat onto a model with no settings, Auto included. Typed as `/model <slug>` in whatever
    terminal it is in (Konsole or tmux). "" when its own record then says that model."""
    chat = cursor_bridge.chat_of(target.session)
    if cursor_cli.on_model(chat, model_id):
        return ""
    terminals = desktop().terminals
    if not target.tab or not terminals.agent_running(target.tab):
        return "That agent isn't running."
    if not terminals.type_line(target.tab, f"/model {cursor_cli.cli_slug(model_id)}"):
        return "Couldn't type into it."
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if cursor_cli.on_model(chat, model_id):
            return ""
        time.sleep(0.4)
    terminals.interrupt(target.tab)  # Escape: the list this command opened must not stay up
    if target.tab.owner == tmux.OWNER:
        cursor_cli.clear_picker(target.tab.address)
    return "Cursor didn't switch."


def switch_claude(target: Speaker, model: str, settings: dict) -> str:
    """A running Claude to an exact model, its context and effort: its own /model and /effort typed in, then the
    user's defaults put back in ~/.claude/settings.json (both commands also save themselves as the default)."""
    terminals = desktop().terminals
    if not terminals.agent_running(target.tab):
        return "That agent isn't running."
    if asking := routing.claude_asking(target, target.tab):  # the command's Enter would answer its question
        return asking
    path = Path.home() / ".claude/settings.json"
    try:
        before = path.read_text() if path.exists() else ""
    except OSError:
        before = ""
    name = model + ("[1m]" if settings.get("context") == "1m" else "")
    if not terminals.type_line(target.tab, f"/model {name}"):
        return "Couldn't type into it."
    if settings.get("effort"):
        time.sleep(1.5)
        if not terminals.type_line(target.tab, f"/effort {settings['effort']}"):
            return "Switched the model, but couldn't set its effort."
    # Each saves itself as the default a moment later: watched until both have (or ten seconds), then put back
    def parsed(text: str) -> dict | None:
        try:
            found = json.loads(text) if text else {}
        except ValueError:
            return None  # empty or half-written right now
        return found if isinstance(found, dict) else None

    old = parsed(before)
    if not before.strip():  # no settings of the user's to put back: never an empty file written over Claude's
        return "Switched. Claude has no settings file of yours, so it may keep this as its default."
    if old is None:
        return "Switched, but Claude's settings couldn't be read before, so its defaults weren't checked."
    expected = {"model"} | ({"effortLevel", "effort", "modelSettings"} if settings.get("effort") else set())
    new: dict | None = old
    for _ in range(40):
        time.sleep(0.25)
        try:
            new = parsed(path.read_text() if path.exists() else "")
        except OSError:
            new = None
        if new is None:
            continue
        changed = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
        if "model" in changed and (not settings.get("effort") or changed & (expected - {"model"})):
            break
    if new is None:
        return "Switched, but Claude's settings couldn't be read after, so its defaults weren't checked."
    changed = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
    if not changed:
        return "Switched; Claude hasn't saved it as a default (yet), so there was nothing to put back."
    late = bool(settings.get("effort")) and not changed & {"effortLevel", "effort", "modelSettings"}
    if changed <= {"model", "effortLevel", "effort", "modelSettings"}:  # only what the two commands touch: put back
        aside = path.with_name(f"{path.name}.henchline-{os.getpid()}-{time.monotonic_ns()}")
        aside.write_text(before)
        os.chmod(aside, path.stat().st_mode & 0o777)
        aside.replace(path)
        if late:  # the effort's own save not seen yet: it may still land as the default
            return "Switched. Its model default was put back; its effort may still save itself as your default."
    else:
        return "Switched, but Claude's settings changed in other ways too, so its defaults were left as they are."
    return ""


def switch_model(target: Speaker, model: dict) -> str:
    """Types the agent's own /model into its terminal; "" when done, else why not."""
    if target.in_editor:  # see crew_model: Cursor editor chats switch by Cursor's catalog, not this list
        return "Pick it from Cursor's own model menu."
    terminals = desktop().terminals
    if not terminals.agent_running(target.tab):
        return "That agent isn't running."
    if target.agent == "claude":
        if asking := routing.claude_asking(target, target.tab):  # the command's Enter would answer its question
            return asking
        # Claude's /model also makes it the default for new sessions: the user's default is put back after
        settings = Path.home() / ".claude/settings.json"
        before = read_json(settings).get("model")
        if not terminals.type_line(target.tab, f"/model {model['id']}"):
            return "Couldn't type into it."
        written = None
        for _ in range(20):  # it writes the new default within a second or two; up to ten
            time.sleep(0.5)
            if read_json(settings).get("model") != before:
                written = read_json(settings).get("model")
                break
        if written is None:
            return ""
        # Only that one line goes back, read again right now, and only while it still holds what Claude just wrote:
        # anything else in the file (or a later change) is left as it is
        text = settings.read_text()
        line = f'"model": {json.dumps(written)}'
        if before is None or text.count(line) != 1:
            return (f"Switched, but Claude also made {model['name']} your default for new sessions "
                    "(change it with /model).")
        # Written aside (a name of its own), then swapped in: never half a file, never another restore's
        aside = settings.with_name(f"{settings.name}.henchline-{os.getpid()}-{time.monotonic_ns()}")
        aside.write_text(text.replace(line, f'"model": {json.dumps(before)}'))
        os.chmod(aside, settings.stat().st_mode & 0o777)
        aside.replace(settings)
        return ""
    if target.agent == "grok" and target.in_cli_screen:
        return _switch_grok_model(target, model["id"])
    if target.agent == "cursor":  # its picker, filtered by the model's own name, then Enter on the first match
        words = []
        for word in model["name"].split():
            if word.lower() in CURSOR_TRIM:
                break
            words.append(word)
        name = " ".join(words)
        # Its /model with a name switches at once to its best match (no list), or opens its list when none matches
        if not words or not terminals.type_line(target.tab, f"/model {name}"):
            return "Couldn't type into it."
        if target.tab.owner != tmux.OWNER:  # a Konsole tab: its screen can't be read back
            return f"Switched, to Cursor's best match for {name}."
        now = ""
        for _ in range(8):  # its status line can take a moment to show the new model
            time.sleep(0.5)
            lines = tmux.out("capture-pane", "-p", "-t", target.tab.address).splitlines()
            if any(line.strip().startswith("Filter:") for line in lines[-30:]):  # no match: its list is open
                tmux.tmux("send-keys", "-t", target.tab.address, "Escape")
                return f"Cursor has no model called {name}: left as it was."
            # The status line, or Grok Build's prompt footer, shows the model now in use
            now = cursor_cli.shown_model(lines)
            if now and re.match(re.escape(name) + r"(\s|$)", now, re.I):
                return ""
        return f"Switched, but Cursor picked {now} (its best match for {name})." if now else ""
    return "Codex switches models only in its own picker: start a new chat with the model instead."


def _switch_grok_model(target: Speaker, model_id: str) -> str:
    """A Grok chat in a tab onto a model of `grok models`, typed as `/model <id>`. Its prompt footer names models
    its own way ("Grok 4.7 (high)" for grok-4.7), so the id can't be compared with it: the answer says what the
    footer shows once it has changed ("Switched, …"), or that it still shows the same."""
    tmux_pane = target.tab.owner == tmux.OWNER  # its screen is read only there
    before = ""
    if tmux_pane:
        before = cursor_cli.shown_model(tmux.out("capture-pane", "-p", "-t", target.tab.address).splitlines())
    if not desktop().terminals.type_line(target.tab, f"/model {model_id}"):
        return "Couldn't type into it."
    if not tmux_pane:
        return f"Typed /model {model_id} into Grok; its screen can't be read back from that terminal."
    now = before
    for _ in range(8):  # the footer can take a moment to show the new model
        time.sleep(0.5)
        now = cursor_cli.shown_model(tmux.out("capture-pane", "-p", "-t", target.tab.address).splitlines())
        if now and now != before:
            return f"Switched, and Grok now shows {now}."
    if now:
        return f"Typed /model {model_id}; Grok still shows {now}."
    return f"Typed /model {model_id}; I can't see what Grok is on."


async def crew_model(request: web.Request) -> web.Response:
    """Switching a running agent's model mid-chat (the user's wish, 2026-11-16): {session, model}."""
    trusted(request)
    try:
        body = await request.json()
        session, wanted = str(body.get("session", "")), str(body.get("model", ""))
        settings = body.get("params") if isinstance(body.get("params"), list) else []
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    target = next((s for s in recent_speakers() if s.session == session), None)
    if target is None or not (target.tab or cursor_bridge.chat_of(target.session)):
        return web.json_response({"note": "Only an agent in a terminal or a Cursor chat can switch models from here."},
                                 status=400)
    if target.launcher:
        return web.json_response({"note": f"Its model is set by {target.launcher}."}, status=400)
    loop = asyncio.get_running_loop()
    if target.in_editor:  # a Cursor editor chat: a model of Cursor's catalog and its settings, read back after
        why = await loop.run_in_executor(None, cursor_bridge.set_model, cursor_bridge.chat_of(target.session),
                                         wanted, settings)
        if why:
            return web.json_response({"note": why}, status=409)
        log(HANDSFREE_LOG, f"{target.spoken()} switched to {wanted} {settings} from the phone")
        return web.json_response({"ok": True, "name": wanted,
                                  "note": "Switched. Cursor also makes it the default for new chats."})
    if target.agent == "cursor" and target.in_cli_screen:
        entry = next((m for m in await loop.run_in_executor(None, cursor_bridge.catalog) if m["id"] == wanted), None)
        if entry is not None:
            picked = {str(p.get("id")): str(p.get("value")) for p in settings if isinstance(p, dict)}
            if entry.get("params"):
                if not cursor_cli.valid(entry, picked):
                    return web.json_response({"note": "Cursor has no such setting for that model."}, status=400)
                if not target.tab:
                    return web.json_response({"note": "That agent isn't running."}, status=400)
                why = await loop.run_in_executor(
                    None, cursor_cli.apply_tab, target.tab, entry, picked, cursor_bridge.chat_of(target.session))
            else:
                why = await loop.run_in_executor(None, switch_cursor_plain, target, wanted)
            if why and not why.startswith("Switched"):
                return web.json_response({"note": why}, status=409)
            log(HANDSFREE_LOG, f"{target.spoken()} switched to {wanted} {picked} from the phone")
            return web.json_response({"ok": True, "name": entry.get("name") or wanted,
                                      "note": why or "Switched. Cursor also makes it the default for new CLI chats."})
    if target.agent == "claude" and any(m["id"] == wanted for m in tmux.menu("claude")):
        chosen = tmux.checked("claude", wanted, {str(p.get("id")): str(p.get("value")) for p in settings
                                                  if isinstance(p, dict)})
        if chosen is None:
            return web.json_response({"note": "Claude has no such setting for that model."}, status=400)
        why = await loop.run_in_executor(None, switch_claude, target, wanted, chosen)
        if why and not why.startswith("Switched"):
            return web.json_response({"note": why}, status=409)
        log(HANDSFREE_LOG, f"{target.spoken()} switched to {wanted} {chosen} from the phone")
        return web.json_response({"ok": True, "name": wanted, "note": why})
    model = next((m for m in await loop.run_in_executor(None, tmux.models, target.agent) if m["id"] == wanted), None)
    if model is None:
        return web.json_response({"note": f"{target.agent} has no model {wanted}."}, status=400)
    why = await loop.run_in_executor(None, switch_model, target, model)
    if why.startswith("Switched,"):
        return web.json_response({"ok": True, "name": model["name"], "note": why})
    if why:
        return web.json_response({"note": why}, status=409)
    log(HANDSFREE_LOG, f"{target.spoken()} switched to {model['name']} from the phone")
    return web.json_response({"ok": True, "name": model["name"]})


def claude_thoughts(target: Speaker, since: str, most: int = 20) -> list[dict]:
    """A Claude session's thinking that it kept as text (summaries of its reasoning, not every step), from its
    session log, after `since` (an ISO time): [{at, text}], newest last."""
    uuid = target.session.removeprefix("claude-")
    if not re.fullmatch(r"[0-9a-f-]{36}", uuid):
        return []
    found = []
    for log_file in (Path.home() / ".claude/projects").glob(f"*/{uuid}.jsonl"):
        try:
            with log_file.open("rb") as f:
                f.seek(max(0, log_file.stat().st_size - 2_000_000))
                tail = f.read().splitlines()
        except OSError:
            continue
        for raw in tail:
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            message = entry.get("message") if isinstance(entry, dict) else None
            at = str(entry.get("timestamp", "")) if isinstance(entry, dict) else ""
            if not isinstance(message, dict) or entry.get("isSidechain") or not at or at <= since:
                continue
            for part in message.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "thinking" and str(part.get("thinking", "")).strip():
                    found.append({"at": at, "text": str(part["thinking"]).strip()[:2000]})
    return found[-most:]


def codex_thoughts(target: Speaker, since: str, most: int = 20) -> list[dict]:
    """Explicit progress commentary from one session, never its encrypted reasoning or final answer."""
    uuid = target.session.removeprefix("codex-")
    if not re.fullmatch(r"[0-9a-f-]{36}", uuid):
        return []
    found = []
    root = Path.home() / ".codex/sessions"
    for log_file in root.rglob(f"*{uuid}.jsonl") if root.is_dir() else ():
        try:
            with log_file.open("rb") as handle:
                handle.seek(max(0, log_file.stat().st_size - 2_000_000))
                tail = handle.read().splitlines()
        except OSError:
            continue
        for raw in tail:
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("type") != "event_msg":
                continue
            payload = entry.get("payload")
            at = str(entry.get("timestamp", ""))
            if not isinstance(payload, dict) or payload.get("type") != "agent_message" or not at or at <= since:
                continue
            if payload.get("phase") != "commentary":
                continue
            words = str(payload.get("message") or "").strip()
            if words:
                found.append({"at": at, "text": words[:2000]})
    return sorted(found, key=lambda item: item["at"])[-most:]


async def chat_thoughts(request: web.Request) -> web.Response:
    """A Cursor IDE chat's thinking for the phone's thought bubbles (the user's wish, 2026-11-16): ?session=&since=
    (an ISO time); {"thoughts": [{at, text}]}, empty for any other agent."""
    trusted(request)
    session = request.query.get("session", "")
    target = next((s for s in recent_speakers() if s.session == session), None)
    chat = cursor_bridge.chat_of(session) if target and target.in_editor else ""
    since = request.query.get("since", "")  # ISO times, compared as text: both stores write them the same way
    loop = asyncio.get_running_loop()
    if chat:
        found = await loop.run_in_executor(None, cursor_bridge.thoughts, chat, since)
    elif target and target.agent == "claude":  # Claude keeps some of its thinking as text in its session log
        found = await loop.run_in_executor(None, claude_thoughts, target, since)
    elif target and target.agent == "codex":
        found = await loop.run_in_executor(None, codex_thoughts, target, since)
    else:
        found = []
    return web.json_response({"thoughts": found})


STALE = 15 * 60  # seconds without a word in its log: an unfinished turn may be a long quiet command, or killed


def backwards(log_file: Path, most: int = 64 * 1024 * 1024):
    """A log's JSON lines, newest first, read from its end a block at a time (Claude's lines can be megabytes:
    a request blob each), up to `most` bytes."""
    with log_file.open("rb") as f:
        end = f.seek(0, 2)
        tail, read = b"", 0
        while end > 0 and read < most:
            size = min(1024 * 1024, end)
            end -= size
            f.seek(end)
            block = f.read(size) + tail
            read += size
            lines = block.split(b"\n")
            tail = lines[0] if end > 0 else b""  # maybe cut: completed by the next block
            for raw in reversed(lines[1:] if end > 0 else lines):
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    yield entry


def claude_working(target: Speaker) -> bool | None:
    return claude_activity(target)[0]


def claude_activity(target: Speaker) -> tuple[bool | None, str, str]:
    """Is that Claude session in the middle of a turn? Its session log, newest line first, up to the first that
    tells: a turn's end (Claude writes turn_duration), a reply that ended, an interruption: no; a prompt, a tool
    call or its result: yes. None when its log isn't found, or mid-turn but quiet for STALE (a long command, or
    killed: the phone then guesses). A permission prompt or a question to you reads as working: the log can't
    tell them apart (Claude's own record can: resume.claude_waiting). With it, what it is doing: "tool" (a tool
    it called is running) or "thinking" (the model is thinking or writing: after your prompt or a tool's result),
    and for a tool, a few words on it."""
    uuid = target.session.removeprefix("claude-")
    if not re.fullmatch(r"[0-9a-f-]{36}", uuid):
        return None, "", ""
    logs = list((Path.home() / ".claude/projects").glob(f"*/{uuid}.jsonl"))
    if len(logs) != 1:
        return None, "", ""
    try:
        quiet = time.time() - logs[0].stat().st_mtime > STALE
        for entry in backwards(logs[0]):
            if entry.get("isSidechain"):
                continue
            kind, message = entry.get("type"), entry.get("message")
            if kind == "system" and entry.get("subtype") in ("turn_duration", "stop_hook_summary"):
                return False, "", ""
            if kind == "assistant" and isinstance(message, dict) and message.get("stop_reason"):
                # A tool call waiting on its result: working (or waiting on you, at a permission prompt or a
                # question: the log can't tell, resume.claude_waiting can); after a long silence, not known
                if message.get("stop_reason") != "tool_use":
                    return False, "", ""
                calls = [p for p in message.get("content") or [] if isinstance(p, dict) and p.get("type") == "tool_use"]
                label = pickup.tool_label(calls[0]) if calls else ""
                if len(calls) > 1:
                    label += f" (+{len(calls) - 1} more)"
                return (None, "", "") if quiet else (True, "tool", label)
            if kind == "user" and isinstance(message, dict) and not entry.get("isMeta") \
                    and not entry.get("isCompactSummary"):
                content = message.get("content")
                text = content if isinstance(content, str) else " ".join(
                    str(p.get("text", "")) for p in content or [] if isinstance(p, dict) and p.get("type") == "text")
                if "[Request interrupted by user" in text:
                    return False, "", ""
                # A slash command's or the shell mode's own lines are no turn of the model
                if not text.lstrip().startswith(("<local-command", "<command-name>", "<bash-")):
                    return (None, "", "") if quiet else (True, "thinking", "")
    except OSError:
        return None, "", ""
    return False, "", ""


def codex_working(target: Speaker) -> bool | None:
    """Is that Codex session working? Its newest session log for that folder (~/.codex/sessions), newest line
    first: a task started (yes) or completed or aborted (no). None when no log is found, or a task started but
    the log has been quiet for STALE (a long command, or killed: the phone then guesses). Two sessions in one
    folder: the newest log speaks for both."""
    folder = target.session.removeprefix("codex-")
    found = None

    def mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:  # gone since it was listed
            return 0.0

    for log_file in sorted((Path.home() / ".codex/sessions").glob("*/*/*/rollout-*.jsonl"),
                           key=mtime, reverse=True)[:30]:
        try:
            with log_file.open("rb") as f:
                meta = json.loads(f.readline(1024 * 1024) or b"{}")  # its first line carries all its instructions
        except (OSError, ValueError):
            continue
        cwd = str((meta.get("payload") or {}).get("cwd", "")) if isinstance(meta, dict) else ""
        if cwd and re.sub(r"[^A-Za-z0-9_.-]+", "_", cwd)[-120:] == folder[-120:]:
            found = log_file
            break
    if found is None:
        return None
    try:
        quiet = time.time() - found.stat().st_mtime > STALE
        for entry in backwards(found):
            event = (entry.get("payload") or {}).get("type") if entry.get("type") == "event_msg" else None
            if event == "task_started":
                return None if quiet else True
            if event in ("task_complete", "turn_aborted"):
                return False
    except OSError:
        return None
    return False


def agent_working(target: Speaker) -> bool | None:
    """Is that agent working right now (Cursor's page or store, Claude's or Codex's log); None: it gives no sign."""
    if target.in_editor and cursor_bridge.chat_of(target.session):
        return cursor_bridge.working(cursor_bridge.chat_of(target.session), careful=False)
    if target.agent == "claude":
        return claude_working(target)
    if target.agent == "codex":
        return codex_working(target)
    return None


async def chat_working(request: web.Request) -> web.Response:
    """Is the agent of the chat on the phone working right now, for its "working…" line (the user's wish,
    2026-11-16: the terminal shows it at once, the phone showed nothing): ?session=; {"working": true | false |
    null, "doing": "tool" | "thinking" | "", "label": "editing routing.py" | ""}, null when that agent gives no
    sign (the phone then guesses as before). "tool": a tool it called is running, with a few words on it (Claude
    only; the others say "thinking" throughout)."""
    trusted(request)
    session = request.query.get("session", "")
    target = next((s for s in recent_speakers() if s.session == session), None)
    loop = asyncio.get_running_loop()
    working, doing, label = None, "thinking", ""
    if target and target.in_editor and cursor_bridge.chat_of(session):
        working = await loop.run_in_executor(None, cursor_bridge.working, cursor_bridge.chat_of(session), False)
    elif target and target.agent == "claude":
        working, doing, label = await loop.run_in_executor(None, claude_activity, target)
    elif target and target.agent == "codex":
        working = await loop.run_in_executor(None, codex_working, target)
    with PICKUP_LOCK:
        watched = any(v[0] == session for v in WAITING.values()) or any(v[0] == session for v in TAKEN.values())
    taken = await loop.run_in_executor(None, taken_in, session) if watched else {}
    # "taken_at": when each was taken in, so only the agent's lines after it count as its answer (blue)
    # A workflow running in that Claude session: the strip at the bottom of its chat
    flow = await loop.run_in_executor(None, workflows.live, session) if target and target.agent == "claude" else None
    asking = await loop.run_in_executor(None, question_of, target) if target and target.agent == "claude" else None
    return web.json_response({"working": working, "doing": doing if working else "", "label": label if working else "",
                              "taken": list(taken), "taken_at": taken, "workflow": flow, "asking": asking})


def question_of(target: Speaker) -> dict | None:
    """What a Claude in a terminal waits on the user to answer on its screen, for the chat's question card:
    {"kind": "permission" (Yes and No answer it from the phone) | "choices" (its multiple-choice questions, picked
    from the phone) | "dialog" (only on the laptop), "what": a permission's action,
    "questions": the choices' questions (choices.claude_choices), "asked": which question (its record's
    statusUpdatedAt, sent back with the answer), "enter": true in a Cursor terminal, where Yes is Enter on the
    highlighted choice and questions with several picks are answered on the laptop}. None when it asks nothing.
    A permission's "tool" is the tool's name, "what" the whole action without it (pickup.tool_asked), "said" the
    agent's own description of a command ("" if none), "from" where the call was read ("hook": its PermissionRequest
    hook, pickup.claude_hooked_call; "log": its session log; read by the tests and when debugging which source
    gave the call, never shown by the app), "helper" a helper's type ("" if unknown) when the call is a helper's;
    "dialog" instead when the action is longer than our cap (pickup.ASKED_MOST) or the call can't be told to be the
    one on the screen."""
    if target.in_editor or not target.tab:
        return None
    from voice import resume
    from voice.desktop import cursor_term
    pid = routing.claude_pid(target, target.tab)
    record = resume.claude_session(pid) if pid else None
    waiting = resume.claude_waiting(pid, record) if record else ""
    if not waiting:
        return None
    in_cursor = target.tab.owner == cursor_term.OWNER
    if waiting != "permission prompt":
        questions = choices.claude_choices(target, target.tab)
        if questions:  # its record read first: a question changed in between is refused as stale, never answered
            return {"kind": "choices", "questions": questions, "asked": record.get("statusUpdatedAt"),
                    "enter": in_cursor}
        return {"kind": "dialog", "what": ""}
    session, asked = str(record.get("sessionId") or ""), record.get("statusUpdatedAt")
    # The hook's call first: exact and on time. One the screen can't confirm (nothing known shows of it) is left
    # for the log, which takes its oldest waiting call, and a lone one even when nothing of it can be checked
    hooked = pickup.claude_hooked_call(session, asked) if isinstance(asked, (int, float)) else None
    if hooked and pickup.tool_shown(hooked):
        calls, source = [hooked], "hook"
    else:
        calls, source = pickup.claude_waiting_calls(session), "log"  # read once: card and check agree
    what = pickup.tool_asked(calls[0]) if calls else ""
    if not what or len(what) > pickup.ASKED_MOST or not _prompted_for(target.tab, calls):
        return {"kind": "dialog", "what": ""}
    card = {"kind": "permission", "tool": str(calls[0].get("name", "")), "what": what,
            "said": pickup.tool_said(calls[0]), "from": source, "asked": asked, "enter": in_cursor}
    if calls[0].get("agent_id"):  # a helper's own call, which its parent's log never shows
        card["helper"] = str(calls[0].get("agent_type") or "")
    return card


def _prompted_for(tab: Tab, calls: list[dict]) -> bool:
    """Is Claude's permission prompt about the oldest of its waiting tool calls (calls, oldest first)? Of several
    run at once, another may be the one asked about, and Claude Code 2.1.345 logs an Edit only once it is
    answered, so a waiting Edit is never in the log: the one on screen may not be there at all. In a tmux pane,
    the prompt (tmux.claude_prompt) must show what it shows of that call (pickup.tool_shown); Claude wraps long
    lines and marks a command's lines with │, so those and spacing are left out of the comparison. A call whose
    prompt shows nothing known, or a terminal whose screen can't be read here, is taken only as the one call
    waiting."""
    sign = "".join(pickup.tool_shown(calls[0]).split())[:40]
    if not sign or tab.owner != tmux.OWNER:
        return len(calls) == 1
    prompt = tmux.claude_prompt(tmux.out("capture-pane", "-p", "-t", tab.address).splitlines())
    return sign in "".join("".join(prompt).replace("│", "").split())


async def chat_answer(request: web.Request) -> web.Response:
    """The chat's question card: the user's Yes or No to the permission prompt on that Claude's screen, or their
    picks for its multiple-choice questions, pressed there for them (choices.answer_question, answer_choices).
    Only this route and the user's own words (routing.deliver_words) answer one: no report or reminder does.
    {session, "answer": "yes" | "no", "asked": question_of's "asked"} or {session, "picks": one list per question
    of choice numbers (1-based) or typed words, "asked"} → {"ok": true} or {"note": why not}"""
    trusted(request)
    try:
        message = await request.json()
        session, answer, asked = str(message.get("session", "")), str(message.get("answer", "")), message.get("asked")
        picks = message.get("picks")
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    if picks is None and answer not in ("yes", "no"):
        return web.json_response({"note": "Answer yes or no."}, status=400)
    target = next((s for s in recent_speakers() if s.session == session), None)
    if target is None:
        return web.json_response({"note": f"That agent isn't known to {own_name()}."}, status=404)
    if asked is None:  # never a Yes to whichever question is up by then: only to the one the phone showed
        return web.json_response({"note": "That question can't be told apart: answer it on the laptop."}, status=400)
    loop = asyncio.get_running_loop()
    why = await (loop.run_in_executor(None, choices.answer_choices, target, picks, asked) if picks is not None
                 else loop.run_in_executor(None, choices.answer_question, target, answer == "yes", asked))
    return web.json_response({"note": why}, status=409) if why else web.json_response({"ok": True})


async def crew_stop(request: web.Request) -> web.Response:
    """The phone's stop button: the agent stops what it's doing, as Escape in its terminal (or Cursor's own stop for
    an editor chat, through the bridge). {session}"""
    trusted(request)
    try:
        session = str((await request.json()).get("session", ""))
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    target = next((s for s in recent_speakers() if s.session == session), None)
    if target is None:
        return web.json_response({"note": f"That agent isn't known to {own_name()}."}, status=404)
    loop = asyncio.get_running_loop()
    if target.in_editor:
        chat = cursor_bridge.chat_of(target.session)
        # Cursor's stop on an idle chat rejects all its pending edits: only a chat that is working is stopped
        if chat and not await loop.run_in_executor(None, cursor_bridge.working, chat):
            return web.json_response({"note": "That chat isn't working on anything, so nothing was stopped "
                                              "(its pending edits are left as they are)."}, status=409)
        answer = await loop.run_in_executor(None, cursor_bridge.ask_selected, chat, {"stop": chat}) if chat else None
        stopped = bool(answer)
        refusal = answer.refusal if answer is not None else None
        if refusal is Refusal.NOT_WORKING:
            return web.json_response({"note": "That chat had just finished, so nothing was stopped "
                                              "(its pending edits are left as they are)."}, status=409)
        if refusal is Refusal.NOT_A_CHAT_ID:
            return web.json_response({"note": "Cursor runs an older Henchline bridge: Reload Window in Cursor."},
                                     status=409)
        if refusal is Refusal.OTHER_CHAT_SELECTED:
            return web.json_response({"note": "Another chat is selected in Cursor, so nothing was stopped."},
                                     status=409)
    else:
        terminals = desktop().terminals
        running = await loop.run_in_executor(None, terminals.agent_running, target.tab)
        stopped = running and await loop.run_in_executor(None, terminals.interrupt, target.tab)
    if not stopped:
        return web.json_response({"note": "Couldn't stop it from here."}, status=409)
    log(HANDSFREE_LOG, f"stopped {target.spoken()} from the phone")
    return web.json_response({"ok": True})


async def crew_end(request: web.Request) -> web.Response:
    """Ending an agent from the phone (the long-press menu, after asking): only one Henchline started itself, in
    its tmux pane. Agents the user started never are."""
    trusted(request)
    try:
        session = str((await request.json()).get("session", ""))
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    target = next((s for s in recent_speakers() if s.session == session), None)
    if (target is None or target.tab.owner != tmux.OWNER
            or not owns(target.tab.address, int(target.pid or 0))):
        return web.json_response({"note": "Only agents started from the phone can be ended from it."}, status=403)
    await asyncio.get_running_loop().run_in_executor(None, tmux.end, target.tab)
    await asyncio.get_running_loop().run_in_executor(
        None, spawned, lambda alive: [e for e in alive if e.get("pane") != target.tab.address])
    # A deploy launch often has no session yet. Ending the pane from the phone still has to free that slot.
    await asyncio.get_running_loop().run_in_executor(
        None, chains.close_child, session, target.tab.address, int(target.pid or 0))
    # Every name it went by: the same agent in the same pane may be known under its older key too (a Cursor CLI
    # before its chat id was used: ending one name left the other in the list, 2026-11-16)
    for other in (Speaker.load(p) for p in SPEAKERS.glob("*.json")):  # every record, however old
        if other and (other.session == session or (other.tab == target.tab and other.agent == target.agent)):
            (SPEAKERS / f"{other.session}.json").unlink(missing_ok=True)
    log(HANDSFREE_LOG, f"ended {target.spoken()} (tmux {target.tab.address}) from the phone")
    return web.json_response({"ok": True})


async def text_status(request: web.Request) -> web.Response:
    """The phone saying how far agents' texts got: {"ids": [...], "status": "delivered" | "read"}. Only ever
    forward (a read text isn't made delivered again), only texts this laptop sent."""
    trusted(request)
    try:
        body = await request.json()
        ids, status = [str(i) for i in body.get("ids", [])], str(body.get("status", ""))
    except (ValueError, AttributeError, TypeError):
        raise web.HTTPBadRequest(text="expected JSON")
    if status not in ("delivered", "read"):
        raise web.HTTPBadRequest(text="status: delivered or read")
    for tid in ids:
        advance_text(tid, status)
    return web.json_response({"ok": True})


TEXT_ORDER = ["sent", "delivered", "read"]


def advance_text(tid: str, status: str) -> bool:
    """A text this laptop sent, moved forward to delivered or read (never back). Whether it moved."""
    if status not in TEXT_ORDER or not re.fullmatch(r"[0-9a-f]{16}", tid):
        return False
    record = read_json(TEXTS / f"{tid}.json")
    current = record.get("status", "sent") if record else ""
    if not record or current not in TEXT_ORDER or TEXT_ORDER.index(status) <= TEXT_ORDER.index(current):
        return False
    write_json(TEXTS / f"{tid}.json", {**record, "status": status, f"{status}_at": time.time()}, private=True)
    return True


async def texts_pending(request: web.Request) -> web.Response:
    """Agents' texts the phone hasn't confirmed yet, so the app fetches them itself (2026-11-18: with the phone in
    hand on mobile data, pushes sat on the ntfy server for half an hour while the ntfy app's connection had
    silently stalled). The last two days, oldest first: {"texts": [{id, agent, session, text}]}. Not one that went
    out as a plain ntfy notification (its "ntfy_at"): the user has seen those words, and the app would show them
    as a second new notification."""
    trusted(request)
    found = []
    for path in TEXTS.glob("*.json"):
        record = read_json(path)
        if (record.get("status") == "sent" and record.get("words") and not record.get("ntfy_at")
                and time.time() - record.get("at", 0) < 2 * 86400
                and re.fullmatch(r"[0-9a-f]{16}", str(record.get("id", "")))):
            found.append(record)
    found.sort(key=lambda r: r.get("at", 0))
    return web.json_response({"texts": [{"id": r["id"], "agent": r.get("agent", ""), "session": r.get("session", ""),
                                         "text": r["words"]} for r in found[-50:]]})


VOICE_NOTE_MAX = 20 * 1024 * 1024  # bytes of one voice message: about ten minutes at 16 kHz


async def voice_note(request: web.Request) -> web.Response:
    """A voice message recorded in Henchline off a call (a WAV, the chat's agent session in the query): kept for
    hands-free to transcribe and type to that agent. Its id, to ask after it."""
    trusted(request)
    session = request.query.get("session", "")
    # Only an agent hands-free knows (as /text): the session is never made into a path
    if not any(s.session == session for s in recent_speakers()):
        return web.json_response({"note": f"That agent isn't known to {own_name()}."}, status=400)
    VOICE_NOTES.mkdir(parents=True, exist_ok=True)
    if sum(1 for m in VOICE_NOTES.glob("*.json") if read_json(m).get("status") in ("waiting", "transcribing")) >= 5:
        return web.json_response({"note": "Too many voice messages waiting."}, status=429)
    nid = secrets.token_hex(8)
    wav = VOICE_NOTES / f"{nid}.wav"
    size = 0
    digest = hashlib.sha256()
    with wav.open("wb") as out:
        while chunk := await request.content.read(1 << 16):
            size += len(chunk)
            if size > VOICE_NOTE_MAX:
                out.close()
                wav.unlink(missing_ok=True)
                return web.json_response({"note": "Too long."}, status=413)
            digest.update(chunk)
            out.write(chunk)
    if not as_signed(request, digest.hexdigest()):  # before its .json: nothing picks it up
        wav.unlink(missing_ok=True)
        return web.json_response({"note": "It changed on the way (not what the phone signed)."}, status=400)
    os.chmod(wav, 0o600)
    write_json(VOICE_NOTES / f"{nid}.json", {"id": nid, "session": session, "status": "waiting", "at": time.time()},
               private=True)
    return web.json_response({"id": nid})


async def voice_note_status(request: web.Request) -> web.Response:
    """How a voice message is getting on: waiting, done (with what was heard) or failed (with why)."""
    trusted(request)
    nid = request.match_info["nid"]
    if not re.fullmatch(r"[0-9a-f]{16}", nid):
        raise web.HTTPNotFound()
    meta = read_json(VOICE_NOTES / f"{nid}.json")
    if not meta:
        raise web.HTTPNotFound()
    if meta.get("status") == "waiting" and time.time() - meta.get("at", 0) > VOICE_NOTE_STALE:
        # Hands-free never got to it (off, or down): dropped now, so it is never typed after the phone gave up
        meta.update(status="failed", note=f"Not sent: {own_name()} didn't transcribe it in time.")
        write_json(VOICE_NOTES / f"{nid}.json", meta, private=True)
        (VOICE_NOTES / f"{nid}.wav").unlink(missing_ok=True)
    return web.json_response({k: meta.get(k, "") for k in ("status", "text", "note")})


async def sent_file(request: web.Request) -> web.StreamResponse:
    """A file an agent sent (`handsfree send`): only its secret folder name finds it."""
    path = files.find(request.match_info["secret"], request.match_info["name"])
    if not path:
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers=files.headers(path))


INBOX_DRAIN = 2.0  # seconds the phone's last messages may take to be handled once its connection ended
LIVE: list[web.WebSocketResponse] = []  # this server's call connection, while one is up


async def call(request: web.Request) -> web.WebSocketResponse:
    trusted(request)
    ws = web.WebSocketResponse(heartbeat=15, timeout=2)  # closing a dropped one doesn't wait 10 s for a reply
    await ws.prepare(request)
    # The phone back after its connection dropped (walking about, Wi-Fi to mobile data; the user's catch,
    # 2026-11-16): the old connection may not have noticed yet, so this one takes over, with the same agent
    resume = request.query.get("resume") == "1"
    if resume and LIVE and in_call():
        log(HANDSFREE_LOG, "call: the phone reconnected: taking over from the dropped connection")
        await LIVE[-1].close(message=b"replaced by the phone reconnecting")
        for _ in range(50):
            if not in_call():
                break
            await asyncio.sleep(0.1)
    if in_call():
        await ws.close(message=b"busy: another call is up")
        return ws
    with Devices():
        mic = await asyncio.create_subprocess_exec(
            "pacat", "--playback", "--raw", f"--device={PHONE_MIC}", "--format=s16le", f"--rate={MIC_RATE}",
            "--channels=1", "--latency-msec=60", "--client-name=phone-call", stdin=asyncio.subprocess.PIPE)
        speaker = await asyncio.create_subprocess_exec(
            "parec", "--raw", f"--device={PHONE_SPEAKER_MONITOR}", "--format=s16le", f"--rate={SPEAKER_RATE}",
            "--channels=1", "--latency-msec=40", "--client-name=phone-call", stdout=asyncio.subprocess.PIPE)
        CALL_HANGUP.unlink(missing_ok=True)  # a hang-up asked for when no call was up is not for this one
        CALL_INTERRUPT.unlink(missing_ok=True)
        if not resume:
            if CALL_CHECK.exists():  # a wake-up, or a ring that needs an answer: ask after them if they go quiet
                CALL_CHECK.unlink(missing_ok=True)
                CALL_STAY_ON.unlink(missing_ok=True)
            else:
                CALL_STAY_ON.touch()  # the usual call stays up while the agent works
        if not resume:  # a call back after a drop goes on as it was: same agent, etiquette already told
            CALL_PINNED.unlink(missing_ok=True)  # the last call's pick: this call starts with whoever spoke last
            for told in CALL_TOLD.glob("*"):  # this call reminds each agent afresh how to be on a call
                told.unlink(missing_ok=True)
        if not resume:
            snaps.clear()  # photos taken on an earlier call
            CALL_RING_NOTE.unlink(missing_ok=True)  # and an earlier ring's reason
            phonevoice.call_over()  # a new call: no clip or offer left from an earlier one (a drop keeps them)
            CALL_EAR.unlink(missing_ok=True)  # the laptop hears a new call until the phone says otherwise
            CALL_EAR_SINCE.unlink(missing_ok=True)  # an earlier call's (or boot's: its clock starts again)
            CALL_LAPTOP_HEARD.unlink(missing_ok=True)
        CALL_GAP.unlink(missing_ok=True)
        blank_words()  # words a killed server never blanked
        for stale in CALL_MIRROR.glob("*.json"):  # terminal lines from before this call
            stale.unlink(missing_ok=True)
        CALL_DROPPED.unlink(missing_ok=True)  # the line is back (or a new call): talkback says what the drop cut
        write_json(CALL, {"from": request.remote or "", "pid": os.getpid(),
                          "cmdline": Path("/proc/self/cmdline").read_text()})
        await asyncio.get_running_loop().run_in_executor(None, turn_on_handsfree, False)  # with talkback
        log(HANDSFREE_LOG, "phone call resumed" if resume else "phone call started")
        LIVE.append(ws)

        async def send(text: str) -> None:
            if not ws.closed:
                await ws.send_str(text)

        mic_count = MicStream()  # bytes of the phone's mic on this connection, for where its ears start (ear_cut)
        listening = PhoneListening(send, resumed=resume, mic=mic_count)

        async def to_phone() -> None:
            renders, asked = False, 0.0  # whether the phone speaks talkback: read at most twice a second
            while not ws.closed:
                data = await speaker.stdout.read(CHUNK)
                if not data:
                    return
                if TTS_CHANGED.is_set() or time.monotonic() - asked > 0.5:
                    TTS_CHANGED.clear()
                    renders, asked = phonevoice.phone_renders(), time.monotonic()
                if silent_while_phone_speaks(data, renders):
                    continue  # the idle monitor: it would only queue silence ahead of the phone's own voice
                await ws.send_bytes(data)

        async def watch_proc(name: str, proc) -> None:
            """The call's mic (pacat) or speaker (parec) gone mid-call: the phone then hears nothing, or hands-free
            hears nothing from it (2026-11-21: parec timed out on PipeWire and the phone got 0 chunks, unlogged)."""
            code = await proc.wait()
            if not ws.closed:
                log(HANDSFREE_LOG, f"call: the call's {name} exited early (code {code}): "
                                   + ("talkback no longer reaches the phone" if name == "speaker"
                                      else "the phone's mic no longer reaches hands-free"))

        def held(clip: Path) -> bool:  # waiting for the user's answer: it won't play now, so it isn't waited for
            return spool.is_held(str(read_json(clip).get("session", "")))

        async def show_status() -> None:
            status, shown = Status(), None
            listed, shown_agents = 0.0, None
            asked = 0.0  # when a hang-up was asked for
            owed: set[str] = set()  # the clips queued or playing then: only those are waited for
            quiet_since = 0.0  # when those were last all said
            hearing = False  # hands-free recording the user: a clip cut by their voice
            while not ws.closed:
                # The user started talking (over a clip, or not): the phone drops the talkback it still has queued, up
                # to a second and a fifth, so a cut clip stops there too (2026-11-21: it talked on after being cut)
                phase, by = phase_now()
                now_hearing = by in (BY_HANDSFREE, BY_PHONE_EAR) and phase is Phase.RECORDING
                if now_hearing and not hearing:
                    await ws.send_json({"flush": True})
                    ear.flushed()
                hearing = now_hearing
                if CALL_HANGUP.exists():  # the user said "hang up", or an agent ran `handsfree hangup`
                    if not asked:
                        asked = time.monotonic()
                        playing = Playing.now()
                        owed = {p.name for p in SPOOL.glob("*.json") if not held(p)} | ({playing.clip} if playing else set())
                    waited = time.monotonic() - asked
                    # Clips queued after the hang-up was asked (an agent's next update) don't keep the call up: the
                    # user asked to go (the review, 2026-11-17: it could talk on for 2 min). A goodbye queued within
                    # HANGUP_SAY is still said
                    if waited <= HANGUP_SAY:
                        owed |= {p.name for p in SPOOL.glob("*.json") if not held(p)}
                    playing = Playing.now()
                    quiet = not (playing and playing.clip in owed) and not any(p.name in owed for p in SPOOL.glob("*.json"))
                    quiet_since = (quiet_since or time.monotonic()) if quiet else 0.0
                    settled = quiet_since and time.monotonic() - quiet_since >= HANGUP_QUIET
                    if (waited > HANGUP_SAY and settled) or waited > HANGUP_MAX:
                        CALL_HANGUP.unlink(missing_ok=True)
                        hung_up_here.append(True)
                        log(HANDSFREE_LOG, "call: hung up from the laptop")
                        await ws.close(message=f"Hung up from {own_name()[:40]}".encode())
                        return
                if time.monotonic() - listed > AGENTS_EVERY:  # the menu: who is reachable, who is current
                    listed = time.monotonic()
                    now_agents = await asyncio.get_running_loop().run_in_executor(None, agents)
                    if now_agents != shown_agents:
                        await ws.send_json(now_agents)
                        shown_agents = now_agents
                if told := listening.playing():  # the phone hears the user itself: what plays, for its echo check
                    await ws.send_json(told)
                for event in status.events():
                    await ws.send_json(event)
                    if CALL_LEDGER is not None and isinstance(event.get("chat"), dict):
                        try:  # in the executor (SQLite may wait on its lock); never a reason for the call to stop
                            await asyncio.get_running_loop().run_in_executor(None, CALL_LEDGER, event["chat"])
                        except Exception as exc:
                            log(HANDSFREE_LOG, f"call: a call line wasn't kept ({exc.__class__.__name__})")
                now = status.now()
                if now != shown:
                    await ws.send_json(now)
                    shown = now
                await asyncio.sleep(STATUS_EVERY)

        call_back: list[Speaker] = []  # set when a quiet call is hung up: rung again once it has ended
        hung_up_here: list[bool] = []  # the laptop closed it (not the user hanging up first)
        try:  # this call answers a ring-back: if it goes quiet too, it just ends (one ring-back per chain)
            answering_ring_back = time.time() - CALL_RANG_BACK.stat().st_mtime < 600
        except OSError:
            answering_ring_back = False

        async def nudge() -> None:
            """The user's turn and silence: asked after, twice, in the agent's own voice; then hung up and rung
            back (once: a ring-back's own call just ends). Anything of theirs (words, typing) starts it all again;
            a clip (the nudge's own too) or the agent at work only restarts the wait."""
            loop = asyncio.get_running_loop()

            def theirs() -> tuple:  # moves with every turn of their speech and every message of theirs delivered
                return read_json(PHASE).get("at", 0), read_json(SENT).get("at", 0)

            quiet_since, nudged, heard = time.monotonic(), 0, theirs()
            while not ws.closed:
                await asyncio.sleep(2)
                target = last_speaker()
                now_heard = theirs()
                if now_heard != heard or phase_now()[0] is not Phase.IDLE:
                    heard, quiet_since, nudged = now_heard, time.monotonic(), 0
                    continue
                # Stay on (the user's wish, 2026-11-17: on the line while the agent works, outdoors, for as long as
                # they like): never asked after, never hung up on
                if CALL_STAY_ON.exists():
                    quiet_since, nudged = time.monotonic(), 0  # switched off later: asked after from the first nudge
                    continue
                if Playing.now() is not None or any(SPOOL.glob("*.json")):
                    quiet_since = time.monotonic()
                    continue
                if target is None or time.monotonic() - quiet_since < NUDGE_AFTER:
                    continue  # not yet: the agent isn't even asked whether it works (Cursor's page costs a visit)
                working = await loop.run_in_executor(None, agent_working, target)
                if working:
                    quiet_since = time.monotonic()
                    continue
                if working is None and time.monotonic() - quiet_since < NUDGE_UNSURE:
                    continue
                if nudged < len(NUDGES):
                    log(HANDSFREE_LOG, f"call: quiet, nudging ({nudged + 1})")
                    # A Henchline notice in the agent's own voice: never "Claude here, from …" and never a change to
                    # the agent's record (said as the agent, it was introduced as a new one, from the call
                    # server's folder, 2026-11-16)
                    words, voice = NUDGES[nudged], AGENT_VOICES.get(target.agent, DEFAULT_VOICE)
                    await loop.run_in_executor(None, lambda: subprocess.run(
                        [str(routing.SAY), "--agent", BY_HANDSFREE, "--session", BY_HANDSFREE, "--voice", voice, words],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10))
                    nudged += 1
                    quiet_since = time.monotonic()
                    continue
                if answering_ring_back:
                    log(HANDSFREE_LOG, "call: quiet again after a ring-back: hanging up, no ring-back")
                else:
                    log(HANDSFREE_LOG, "call: quiet after two nudges: hanging up to call back")
                    call_back.append(target)
                CALL_HANGUP.touch()
                return

        last_audio = [time.monotonic()]

        async def watch_line() -> None:
            """The phone's mic arrives all the time: when it stops for 3 s the line has dropped, and talkback waits
            instead of speaking to nobody (the user's worry, 2026-11-17). It starts again when the phone is back,
            or, if the call ends, the waiting words go to the phone as texts. While the phone hears the user itself
            it sends no audio: any message (its pings, every second) is the line. A shorter pause may be the phone
            taking a turn over (PhoneListening.gap)."""
            while not ws.closed:
                await asyncio.sleep(0.1)
                quiet = time.monotonic() - last_audio[0]
                listening.gap(quiet, last_audio[0])
                listening.expire()
                if quiet > 3:  # an earbud switch can pause it 1-3 s
                    if not CALL_SILENT.exists():  # when it went quiet: talkback says again what played since
                        CALL_SILENT.write_text(f"{time.time() - (time.monotonic() - last_audio[0]):.3f}")
                else:
                    CALL_SILENT.unlink(missing_ok=True)

        sender = asyncio.create_task(to_phone())
        watchers = [asyncio.create_task(watch_proc("mic", mic)), asyncio.create_task(watch_proc("speaker", speaker))]
        liner = asyncio.create_task(watch_line())
        ear = Ear()  # before show_status starts: it tells the Ear of each flush
        shower = asyncio.create_task(show_status())
        unmuter = asyncio.create_task(keep_unmuted())
        nudger = asyncio.create_task(nudge())

        async def phone_voice() -> None:
            """Clips the phone speaks itself, and cuts, sent as they come (voice/phonevoice.py)."""
            loop = asyncio.get_running_loop()
            while True:
                for message in await loop.run_in_executor(None, phonevoice.outgoing):
                    await ws.send_str(json.dumps(message))
                await asyncio.sleep(0.05)

        speaker_text = asyncio.create_task(phone_voice())
        heard = 0  # bytes of the phone's mic, for the log
        silent = SilentMic()
        inbox = Inbox(lambda message: from_page(message, ear, silent, listening), send, listening.arrived)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    last_audio[0] = time.monotonic()
                    heard += len(msg.data)
                    if silent.feed(msg.data, last_audio[0]):
                        asyncio.get_running_loop().run_in_executor(None, tell_mic_silent)
                    mic_count.arrived(len(msg.data))
                    mic.stdin.write(msg.data)
                    await mic.stdin.drain()
                    mic_count.handed(time.monotonic(), pipe_backlog(mic.stdin))
                elif msg.type == WSMsgType.TEXT:
                    message = msg.json()
                    if listening.ear is Ears.PHONE:  # no audio comes while the phone listens: this is the line
                        last_audio[0] = time.monotonic()
                    await inbox.take(message)
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            await inbox.close(INBOX_DRAIN)  # still in LIVE: a reconnect meanwhile takes over as from any drop
            if ws in LIVE:
                LIVE.remove(ws)
            CALL_PUSH.unlink(missing_ok=True)
            CALL_BUTTON_ONLY.unlink(missing_ok=True)  # the next call starts with an open line again
            CALL_STAY_ON.unlink(missing_ok=True)  # and is asked after when it goes quiet
            CALL_SILENT.unlink(missing_ok=True)
            CALL_SOUND.unlink(missing_ok=True)
            speaker_text.cancel()
            line_lost = dropped_line(ws.close_code, bool(hung_up_here))
            hold = listening.hold()
            listening.over(line_lost)
            if not line_lost:  # hung up: no clip is spoken any more. A drop keeps them: the phone may still be
                phonevoice.call_over()  # speaking one, and says how far it got when it's back
                CALL_RING_NOTE.unlink(missing_ok=True)  # a ring's reason no turn took is moot now
            liner.cancel()
            CALL_HANGUP.unlink(missing_ok=True)  # the phone went first: the hang-up is moot
            sender.cancel()
            shower.cancel()
            unmuter.cancel()
            nudger.cancel()
            for watcher in watchers:
                watcher.cancel()
            if line_lost:  # not a hang-up: the phone may come back
                write_json(CALL_DROPPED, {"since": round(time.time() - (time.monotonic() - last_audio[0]), 3),
                                          "until": round(time.time() + hold, 3)})
            CALL.unlink(missing_ok=True)  # hands-free and talkback go back to the laptop first
            for target in call_back if hung_up_here else []:  # hung up for quiet (by us, not them): once
                CALL_RANG_BACK.touch()
                subprocess.Popen([sys.executable, str(HERE.parent / "handsfree/handsfree.py"), "ring", "--now", "--as",
                                  target.session,
                                  "You went quiet on our call. Calling you back."],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            blank_words()  # the call's words don't outlast it
            for proc in (mic, speaker):
                if proc.returncode is None:
                    try:
                        proc.terminate()
                    except ProcessLookupError:  # gone already: the service being stopped kills the whole group
                        pass
                await proc.wait()
            log(HANDSFREE_LOG, f"phone call ended ({heard / 2 / MIC_RATE:.0f} s of the phone's mic arrived; "
                               f"{ear.summary()}; {closed_how(ws, bool(hung_up_here))})")
    return ws


def dropped_line(close_code: int | None, here: bool) -> bool:
    """A call connection that broke rather than ended: neither side hung up (the phone hangs up with 1000, the laptop
    closes it itself), so the phone is likely to come back within its reconnect window."""
    return not here and close_code not in (1000, 1001)


def closed_how(ws, here: bool) -> str:
    """Why a call connection ended, for the log: who closed it, the close code, an error if there was one
    (2026-11-21: 13 drops in one call, and nothing said whether the phone or the laptop let go)."""
    parts = ["closed by the laptop" if here else f"close code {ws.close_code}"]
    error = ws.exception()
    if error is not None:
        parts.append(f"error {type(error).__name__}: {str(error)[:120]}")
    return ", ".join(parts)


REMIND_EVERY = 10.0  # seconds between looks for due reminders
WORKFLOWS_EVERY = 10.0  # seconds between looks at Claude's workflow runs
CHOICES_EVERY = 5.0  # seconds between looks for Claude's multiple-choice questions while the user is away


def _recent_claudes() -> list[Speaker]:
    """The Claude chats heard from in the last two days: the ones the server's loops look at."""
    return [s for s in recent_speakers() if s.agent == "claude" and time.time() - s.at < 2 * 86400]


def _text_as(session: str, words: str) -> None:
    """A text to the phone from that Claude chat (handsfree text --as), as the server's loops send them."""
    subprocess.run([sys.executable, str(HERE.parent / "handsfree/handsfree.py"), "text", "--as", session, words],
                   capture_output=True, timeout=30, env={**os.environ, "TALKBACK_AGENT": "claude"})


async def watch_workflows(app: web.Application) -> None:
    """A Claude chat's workflow that ends (done or failed) is texted to the phone once, from that agent: the phone
    shows no banner when that chat is already on screen (the design review, 2026-11-17)."""
    loop = asyncio.get_running_loop()
    seen: dict[str, str] = {}  # run id → its state when last looked at
    first = True
    while True:
        try:
            claudes = _recent_claudes()
            looked: set[str] = set()
            for speaker in claudes:
                for run in await loop.run_in_executor(None, workflows.runs, speaker.session, 2):
                    was, now = seen.get(run["id"]), run["state"]
                    looked.add(run["id"])
                    seen[run["id"]] = now
                    # Only a real end (its end record) is told: a quiet agent can leave the journal unchanged for
                    # half an hour, which reads as "stopped" and isn't one
                    if first or was not in ("running", "stopped") or now not in ("done", "failed"):
                        continue
                    failed = sum(a["status"] == "failed" for p in run["phases"] for a in p["agents"])
                    words = (f"⚙ Workflow {run['name']} {'failed' if now == 'failed' else 'finished'}: "
                             f"{run['done']}/{run['total']} agents done" + (f", {failed} failed" if failed else "")
                             + ". /workflow shows it.")
                    await loop.run_in_executor(None, _text_as, speaker.session, words)
                    log(HANDSFREE_LOG, f"workflow {run['id']} ended ({now}): told the phone")
            for gone in [k for k in seen if k not in looked]:  # no longer among the newest: forgotten
                del seen[gone]
            first = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the loop must outlive any one run's files
            log(HANDSFREE_LOG, f"workflows: {exc}")
        await asyncio.sleep(WORKFLOWS_EVERY)


async def _text_choices_away(app: web.Application) -> None:
    """A Claude's multiple-choice questions that come up while the user is Away are texted to the phone once, from
    that agent, so they know to open its chat's card (the user's design, 2026-12-09). Looked for only while away;
    ones already up when Away was set are not texted: the user saw them come up."""
    loop = asyncio.get_running_loop()
    told: dict[str, object] = {}  # session → the question last seen (its "asked"), texted or not
    first = True  # the first look after Away was set: what is up then is only noted
    while True:
        try:
            if not AWAY.exists():
                told.clear()
                first = True
            else:
                for speaker in [s for s in _recent_claudes() if s.tab and not s.in_editor]:
                    asking = await loop.run_in_executor(None, question_of, speaker)
                    if not asking or asking["kind"] != "choices":
                        told.pop(speaker.session, None)
                        continue
                    if told.get(speaker.session) == asking["asked"]:
                        continue
                    told[speaker.session] = asking["asked"]
                    if first:
                        continue
                    asked, more = asking["questions"][0]["question"], len(asking["questions"]) - 1
                    words = (f"Claude asks: {asked}" + (f" (and {more} more)" if more else "")
                             + ". Its chat has the choices.")
                    await loop.run_in_executor(None, _text_as, speaker.session, words)
                    log(HANDSFREE_LOG, f"{speaker.session[:24]}: its multiple-choice question texted to the phone")
                first = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the loop must outlive any one agent's files
            log(HANDSFREE_LOG, f"choices while away: {exc}")
        await asyncio.sleep(CHOICES_EVERY)


def deliver_reminder(rid: str) -> None:
    """One due reminder, claimed first (one cancelled meanwhile is never typed), then delivered, retried later, or
    given up once it is an hour late."""
    item = reminders.claim(rid)
    if item is None:
        return
    late = time.time() - item.at
    # One the user didn't set on the phone says who set it, and is never typed as a slash command
    got, note = to_agent(item.words, item.session, Heard.SCHEDULED, False,
                         sender=None if item.users else item.sender)
    if got:
        reminders.settle(item.id, reminders.ReminderState.DELIVERED,
                         f"to {got}" + (f", {late / 60:.0f} min late" if late > 120 else ""))
        log(HANDSFREE_LOG, f"reminder {item.id} delivered to {got}" + (f" ({late:.0f} s late)" if late > 30 else ""))
    elif late > reminders.RETRY_FOR:
        reminders.settle(item.id, reminders.ReminderState.FAILED, note)
        log(HANDSFREE_LOG, f"reminder {item.id} given up: {note}")
    else:
        reminders.later(item.id)
        log(HANDSFREE_LOG, f"reminder {item.id} not delivered yet ({note}): trying again later")


async def deliver_reminders(app: web.Application) -> None:
    """Due reminders typed into their agents, as a message from the phone is (paste, a pause, then Enter): tried
    until delivered, for an hour; meanwhile the laptop kept from sleeping for those that asked (only sleep: an idle inhibitor would also stop
    the screen from locking itself)."""
    loop = asyncio.get_running_loop()
    awake: list = [None]  # the sleep inhibitor, while one is wanted
    while True:
        try:
            for found in await loop.run_in_executor(None, reminders.due):
                await loop.run_in_executor(None, deliver_reminder, found.id)
            until = reminders.keep_awake_until()
            if until > time.time() and awake[0] is None:
                awake[0] = await asyncio.create_subprocess_exec(
                    "systemd-inhibit", "--what=sleep", "--who=Henchline", "--why=A scheduled message is due",
                    "--mode=block", "sleep", "infinity", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                log(HANDSFREE_LOG, "keeping the laptop awake for a scheduled message")
            elif until <= time.time() and awake[0] is not None:
                awake[0].terminate()
                awake[0] = None
                log(HANDSFREE_LOG, "no scheduled message needs the laptop awake any more")
        except asyncio.CancelledError:  # the server stopping: the laptop may sleep again
            if awake[0] is not None:
                awake[0].terminate()
            raise
        except Exception as exc:  # the loop must outlive any one reminder
            log(HANDSFREE_LOG, f"reminders: {exc}")
        try:
            await asyncio.sleep(REMIND_EVERY)
        except asyncio.CancelledError:
            if awake[0] is not None:
                awake[0].terminate()
            raise


async def start_watchers(app: web.Application) -> None:
    """The server's own loops: due reminders delivered, finished workflow runs and Claude's multiple-choice
    questions while away told to the phone."""
    await asyncio.get_running_loop().run_in_executor(None, own_name)  # its first lookup (tailscale, ≤2 s) off the loop
    app["reminders"] = asyncio.create_task(deliver_reminders(app))
    app["workflows"] = asyncio.create_task(watch_workflows(app))
    app["choices"] = asyncio.create_task(_text_choices_away(app))


async def stop_watchers(app: web.Application) -> None:
    app["reminders"].cancel()
    app["workflows"].cancel()
    app["choices"].cancel()


async def reminders_list(request: web.Request) -> web.Response:
    """The reminders for an agent's chat (?session=), soonest first: pending, delivered, failed, cancelled."""
    trusted(request)
    return web.json_response({"reminders": reminders.listed(request.query.get("session", ""))})


async def reminders_add(request: web.Request) -> web.Response:
    """The phone's /later: {session, words, at: seconds since the epoch, or "08:30" / "in 20m", keep_awake}."""
    trusted(request)
    try:
        body = await request.json()
        session, words = str(body.get("session", "")), str(body.get("words", "")).strip()
        at = body.get("at")
        at = float(at) if isinstance(at, (int, float)) else reminders.when(str(at or ""))
    except (ValueError, AttributeError) as exc:
        return web.json_response({"note": f"Not scheduled: {exc}"}, status=400)
    if not session or not words:
        return web.json_response({"note": "Nothing to schedule, or no agent named."}, status=400)
    item = reminders.add(at, session, words, "phone", bool(body.get("keep_awake")))
    log(HANDSFREE_LOG, f"reminder {item['id']} set from the phone for {time.strftime('%Y-%m-%d %H:%M', time.localtime(at))}")
    return web.json_response({"reminder": item})


async def reminders_cancel(request: web.Request) -> web.Response:
    trusted(request)
    try:
        rid = str((await request.json()).get("id", ""))
    except (ValueError, AttributeError):
        raise web.HTTPBadRequest(text="expected JSON")
    return web.json_response({"ok": reminders.cancel(rid)})


def listen_argument(text: str) -> tuple[str, int]:
    """--listen ADDRESS:PORT, as host_config.listen_address reads it."""
    try:
        return listen_address(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))


class Endpoint(NamedTuple):
    """Where the server listens and how it does https (Tls). host None: this machine's Tailscale address,
    looked up at start."""
    tls: Tls
    host: str | None
    port: int
    cert: Path | None
    key: Path | None


def endpoint(args: argparse.Namespace, config: HostConfig | None) -> Endpoint:
    """The command line first (--behind-proxy, --listen, --host, --port, --cert), then host.json's listen, tls,
    cert and key, then behind `tailscale serve` on the Tailscale address. ValueError when they clash (a
    certificate for a proxy host, a proxy off loopback, tailscale off the call's port)."""
    where = _endpoint(args, config)
    if where.tls is Tls.TAILSCALE:
        require_call_port(where.port)
    return where


def _endpoint(args: argparse.Namespace, config: HostConfig | None) -> Endpoint:
    """endpoint() before its port rule: the branches, one return each."""
    cert, key = args.cert, args.key
    if (cert is None) != (key is None):
        raise ValueError("--cert and --key go together")
    if args.behind_proxy:
        if cert is not None:
            raise ValueError("--behind-proxy serves plain http: https is the proxy's job")
        config_listen = config.listen if config is not None and config.tls is Tls.PROXY else None
        host, port = args.listen or config_listen or ("127.0.0.1", CALL_PORT)
        if host not in LOOPBACK:  # plain http reachable off this machine would bypass the proxy's TLS
            raise ValueError("--behind-proxy listens on loopback only (127.0.0.1 or [::1])")
        if args.listen is None and args.port:
            port = args.port
        return Endpoint(Tls.PROXY, host, port, None, None)
    if config is not None:  # host.json's own certificate holds wherever the command line puts the socket
        cert, key = cert or config.cert, key or config.key
    if args.listen is not None:
        return Endpoint(Tls.OWN, *args.listen, cert, key)
    # A certificate in hand is served as it is, never `tailscale serve` (which brings its own): tls own
    tailscale_or_own = Tls.OWN if cert is not None else Tls.TAILSCALE
    config_listen = config.listen if config is not None else None
    host, port = config_listen or (None, CALL_PORT)
    if args.port:
        port = args.port
    if args.host is not None:
        if args.host == "serve":
            return Endpoint(tailscale_or_own, None, port, cert, key)
        return Endpoint(Tls.OWN, None if args.host == "tailscale" else args.host, port, cert, key)
    if config is None:
        return Endpoint(tailscale_or_own, None, port, cert, key)
    if config.tls is Tls.PROXY:
        if cert is not None:
            raise ValueError(f"{args.config} says tls proxy (plain http, https is the proxy's job): no --cert")
        return Endpoint(Tls.PROXY, host or "127.0.0.1", port, None, None)
    if config.tls is Tls.TAILSCALE and tailscale_or_own is Tls.TAILSCALE:
        return Endpoint(Tls.TAILSCALE, host, port, None, None)
    return Endpoint(Tls.OWN, host, port, cert, key)


def certificate_mismatch(told: Path | None, where: Endpoint) -> str | None:
    """What to say at start-up when this run's https is not the one host.json's description tells the phones
    about. told: the certificate the description names (pair.served_certificate), None when it names none.
    None when they agree."""
    if told is not None and where.tls is not Tls.OWN:
        return ("host.json says tls own, so the description names its certificate, and this run serves none: a "
                "paired phone gets in only where an authority on the phone vouches for the address")
    if told is None and where.tls is Tls.OWN:
        return ("this run serves its own certificate, which the description doesn't name (host.json doesn't say "
                "tls own): a paired phone takes it only if an authority on the phone vouches for it")
    return None


def backup_main(argv: list[str]) -> int:
    """`voice-call backup --output FILE`: a consistent private copy of the host database, as the multi-host
    preflight takes before changing anything. Prints a JSON line: path, sha256, bytes."""
    from call.host_config import DEFAULT_CONFIG, DEFAULT_DATABASE, HostConfig
    from call.host_store import backup
    parser = argparse.ArgumentParser(prog="voice-call backup")
    parser.add_argument("--output", type=Path, required=True, help="where the copy goes (must not exist yet)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="host.json, for its database path (without it, the default database)")
    args = parser.parse_args(argv)
    try:
        database = HostConfig.load(args.config).database if args.config.exists() else DEFAULT_DATABASE
        print(json.dumps(backup(database, args.output)))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    return 0


class LocalHost:
    """This machine, as the signed API (call/api_v1.py) sees it: the same delivery and agent list the phone's
    legacy routes use."""

    def deliver(self, text: str, session_id: str) -> tuple[str, str]:
        # TEXTED, as the legacy /text route: typed in Henchline's chat, tagged [phone · text], answered by text.
        # Not TYPED: that is the call page's chat, tagged hands-free, and would tell the agent a call is up.
        # No switch: a message sent to one chat never moves where spoken words go.
        return to_agent(text, session_id, Heard.TEXTED, False)

    def chats(self) -> list[dict]:
        # As the laptop's own list has them: the running agents (with their boss, for nesting, and their hard hat),
        # then the ones heard lately that aren't running now (state gone or ended), as running: false
        listed = agents()
        running = [{"session_id": a["session"], "name": a["name"], "current": a["session"] == listed["current"],
                    "running": True, "state": "running", "agent": a["session"].split("-", 1)[0],
                    "boss": a.get("boss", ""), "team": a.get("team", "")} for a in listed["agents"]]
        return running + [{"session_id": o["session"], "name": o["name"], "current": False, "running": False,
                           "state": o["state"], "agent": o["session"].split("-", 1)[0]} for o in listed["others"]]

    def texts(self) -> list[dict]:
        found = []
        for path in TEXTS.glob("*.json"):
            record = read_json(path)
            if isinstance(record, dict):
                found.append(record)
        return found

    def mark_text(self, text_id: str, status: str) -> bool:
        return advance_text(text_id, status)

    def announce(self, words: str) -> None:
        log(HANDSFREE_LOG, words)
        subprocess.run([sys.executable, str(HERE.parent / "handsfree/handsfree.py"), "text", words],
                       capture_output=True, timeout=30)


STREAMED = frozenset({"/share/file", "/voice-note"})  # uploads read as they come: see api_v1.guard_legacy


def mount_api_v1(app: web.Application, config: HostConfig, heartbeats: bool = False, signed_only: bool = False) -> str:
    """The signed host API beside the legacy routes, for the host config (host.json) read. "" or why not.
    heartbeats (--directory-heartbeat): also keep this host listed in the directory it was enrolled with.
    signed_only (--signed-only, or host.json without browser_page): the legacy routes' Origin check lets in only
    requests a paired phone signed."""
    global SIGNED_ORIGIN, SIGNED_ONLY, CALL_LEDGER
    from call import api_v1
    from call.host_store import HostStore
    from call.pair import HostSigner
    try:
        config.validate_private_paths()
        signer = HostSigner.load_or_create(config.key_file)
        store = HostStore(config.database)
    except (OSError, ValueError, RuntimeError) as exc:
        return str(exc)
    if signed_only and not config.capabilities.get("legacy_routes"):
        return ('only paired phones get in (signed-only), which needs "legacy_routes": true in host.json\'s '
                'capabilities; or "browser_page": true to let the call page\'s Origin in')
    try:
        api = api_v1.setup(app, config, store, LocalHost(), signer)
    except ValueError as exc:  # its own certificate can't be read, so its description can't name it
        return str(exc)
    api_v1.guard_legacy(app, STREAMED)
    SIGNED_ORIGIN = config.base_url.rstrip("/")
    SIGNED_ONLY = signed_only
    if api.capabilities.get("chat"):
        CALL_LEDGER = lambda chat: api_v1.record_call_line(api, chat)  # noqa: E731
    if heartbeats:
        from call import directory_client

        async def start(app: web.Application) -> None:
            app["directory_heartbeats"] = asyncio.create_task(directory_client.keep_listed(
                api.descriptor, signer, lambda words: log(HANDSFREE_LOG, words)))

        async def stop(app: web.Application) -> None:
            app["directory_heartbeats"].cancel()
        app.on_startup.append(start)
        app.on_cleanup.append(stop)
    return ""


def main() -> int:
    if sys.argv[1:2] == ["backup"]:
        return backup_main(sys.argv[2:])
    if sys.argv[1:2] == ["directory"]:
        from call import directory_client
        return directory_client.main(sys.argv[2:])
    if sys.argv[1:2] in (["init"], ["pair"], ["devices"]):
        from call import pair
        return {"init": pair.init_main, "pair": pair.main, "devices": pair.devices_main}[sys.argv[1]](sys.argv[2:])
    parser = argparse.ArgumentParser(
        prog="voice-call", description="The call server: the phone's call page and the Henchline app's laptop side.",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog="""also (each with its own --help):
  voice-call init                     write this computer's host.json (its address for the phones), once
  voice-call pair [--json]            show a five-minute code that pairs a phone
  voice-call devices list | revoke ID the paired phones, and removing one
  voice-call backup --output FILE     a private copy of the host database
  voice-call directory enroll | status | heartbeat | withdraw
                                      this host in a directory of hosts (a preview)""")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="host.json: this computer's identity, address and network settings (voice-call init)")
    parser.add_argument("--port", type=int, help=f"default {CALL_PORT}, or host.json's listen")
    parser.add_argument("--cert", type=Path, help="serve https with this certificate (and --key): a self-signed one "
                        "works when `tailscale serve` is not available, for a browser, which accepts it once (without "
                        "host.json, or when it says browser_page); the app takes the one host.json's tls own names")
    parser.add_argument("--key", type=Path)
    parser.add_argument("--host",
                        help="serve: behind `tailscale serve`, at https://<this machine's Tailscale name>/ with a real "
                             "certificate, falling back to `tailscale` when this user may not configure Tailscale; "
                             "tailscale: this machine's Tailscale address, with its own certificate; ADDRESS: listen "
                             "there with its own certificate. Default: host.json's listen and tls, else serve")
    parser.add_argument("--listen", type=listen_argument, metavar="ADDRESS:PORT",
                        help="listen exactly here, with its own certificate (--behind-proxy for plain http), instead "
                             "of --host/--port or host.json; no `tailscale` lookup")
    parser.add_argument("--behind-proxy", "--behind-tailscale-serve", action="store_true", dest="behind_proxy",
                        help="plain http on loopback (default 127.0.0.1:%d) behind an https name someone else "
                             "serves (`tailscale serve`, Caddy, nginx...): never runs `tailscale`" % CALL_PORT)
    parser.add_argument("--api-v1", action="store_true",
                        help="the signed host API (/api/v1) for paired phones: on by itself once host.json exists")
    parser.add_argument("--directory-heartbeat", action="store_true",
                        help="with host.json: a signed heartbeat a minute to the directory this host was enrolled "
                             "with (voice-call directory enroll); nothing when not enrolled")
    parser.add_argument("--signed-only", action="store_true",
                        help="the server's own routes take only requests signed by a paired phone (host.json must "
                             "offer legacy_routes): on by itself with host.json, unless it says browser_page; "
                             "the browser call page stops working")
    args = parser.parse_args()
    config = None
    if args.config.exists():
        try:
            config = HostConfig.load(args.config)
        except ValueError as exc:
            print(f"{exc}: fix {args.config}", file=sys.stderr)
            return 1
    elif args.api_v1 or args.signed_only or args.directory_heartbeat:
        flag = "--api-v1" if args.api_v1 else "--signed-only" if args.signed_only else "--directory-heartbeat"
        print(f"{flag}: cannot read host config {args.config}: not there (voice-call init)", file=sys.stderr)
        return 1
    args.signed_only = args.signed_only or (config is not None and not config.browser_page)
    try:
        where = endpoint(args, config)
        if config is not None:
            from call.pair import served_certificate
            told = served_certificate(config)
            if told is not None and where.cert is not None and where.cert.resolve() != told.resolve():
                # The paired phones take the certificate host.json's description names, and no other
                raise ValueError(f"--cert {where.cert} is not the certificate {args.config} tells the phones about "
                                 f"({told}): put it there as \"cert\" and \"key\"")
            if (mismatch := certificate_mismatch(told, where)) is not None:
                print(mismatch, file=sys.stderr)
    except ValueError as exc:
        parser.error(str(exc))
    if in_call():  # another server has a call up: starting would repoint the proxy away from it
        print("a call is up on another call server; not starting", file=sys.stderr)
        return 1
    CALL.unlink(missing_ok=True)  # leftovers from a crash: the marker, a hang-up never done, the call's sinks
    CALL_HANGUP.unlink(missing_ok=True)
    for line in pactl("list", "short", "modules").splitlines():
        found = re.search(r"sink_name=(\S+)", line)
        if "module-null-sink" in line and found and found.group(1) in (PHONE_MIC, PHONE_SPEAKER):
            pactl("unload-module", line.split()[0])
    app = web.Application()
    app.router.add_get("/", lambda _: web.FileResponse(HERE / "page.html"))
    app.router.add_get("/call", call)
    app.router.add_post("/call/heard", heard_late)
    app.router.add_post("/share/file", share_file)
    app.router.add_post("/share/tell", share_tell)
    app.router.add_post("/share/snap", share_snap)
    app.router.add_post("/text", texted)
    app.router.add_post("/text-status", text_status)
    app.router.add_get("/texts/pending", texts_pending)
    app.router.add_post("/voice-note", voice_note)
    app.router.add_get("/voice-note/{nid}", voice_note_status)
    app.router.add_post("/crew", crew)  # it registers what it finds: a POST
    app.router.add_get("/crew/folders", crew_folders)
    app.router.add_get("/crew/cursor-chats", cursor_chats)
    app.router.add_get("/crew/usage", crew_usage)
    app.router.add_post("/crew/usage/tell", crew_usage_tell)
    app.router.add_get("/usage", usage_overview)
    app.router.add_get("/chat/workflows", chat_workflows)
    app.router.add_get("/chat/minions", chat_minions)
    app.router.add_get("/phone-voice/manifest", phone_voice_manifest)
    app.router.add_get("/phone-voice/file/{name:.+}", phone_voice_file)
    app.router.add_get("/phone-asr/manifest", phone_asr_manifest)
    app.router.add_get("/phone-asr/file/{name}", phone_asr_file)
    app.router.add_post("/chat/minions/view", chat_minion_view)
    app.router.add_post("/chat/minions/decide", chat_minion_decide)
    app.router.add_post("/away", away)
    app.router.add_get("/away", away_state)
    app.router.add_post("/ring-endpoint", ring_endpoint)
    app.router.add_get("/voices", voices_state)
    app.router.add_post("/voices", voices_save)
    app.router.add_post("/voices/preview", voices_preview)
    app.router.add_get("/show/windows", show_windows)
    app.router.add_post("/show", show_send)
    app.router.add_get("/chat/plan", chat_plan)
    app.router.add_post("/chat/plan/build", chat_plan_build)
    app.router.add_post("/crew/cursor-chats/open", cursor_chat_open)
    app.router.add_post("/crew/new", crew_new)
    app.router.add_post("/crew/end", crew_end)
    app.router.add_post("/crew/stop", crew_stop)
    app.router.add_post("/chat/answer", chat_answer)
    app.router.add_get("/chat/thoughts", chat_thoughts)
    app.router.add_get("/chat/working", chat_working)
    app.router.add_get("/crew/models", crew_models)
    app.router.add_post("/crew/plan", crew_plan)
    app.router.add_get("/crew/commands", crew_commands)
    app.router.add_get("/reminders", reminders_list)
    app.router.add_post("/reminders", reminders_add)
    app.router.add_post("/reminders/cancel", reminders_cancel)
    app.on_startup.append(start_watchers)
    app.on_cleanup.append(stop_watchers)
    app.router.add_post("/crew/model", crew_model)
    app.router.add_get("/files/{secret}/{name}", sent_file)
    if config is not None and (why := mount_api_v1(app, config, args.directory_heartbeat, args.signed_only)):
        print(f"{args.config}: {why}", file=sys.stderr)
        return 1
    host, cert, key = where.host, where.cert, where.key
    if host is None:  # the Tailscale address: the page is only for your own devices
        host = tailscale.ipv4_in(tailscale.self_node())
        if not host:
            if config is None:
                instead = "voice-call init --base-url URL --listen ADDRESS:PORT --tls own|proxy"
            elif config.tls is Tls.OWN:
                instead = f'"listen": "ADDRESS:PORT" in {args.config}'
            else:
                instead = f'"listen": "ADDRESS:PORT" and "tls": "own" or "proxy" in {args.config}'
            print(f"Tailscale has no address (or is not installed): sudo tailscale up, or {instead}", file=sys.stderr)
            return 1
    why_not = tailscale.serve(serve_target(host, where.port)) if where.tls is Tls.TAILSCALE else ""
    proxied = where.tls is Tls.PROXY or (where.tls is Tls.TAILSCALE and not why_not)
    certificate_fix = "host.json's cert and key, or --cert/--key"
    if cert is None and not proxied:  # plain http: the phone's browser would refuse the mic
        cert, key = CALL_TLS / "cert.pem", CALL_TLS / "key.pem"
        certificate_fix = "./install.sh call makes the pair"
    ssl_context = None
    if cert:
        for path in (cert, key):
            if not path.is_file():
                print(f"no such certificate file: {path} ({certificate_fix})", file=sys.stderr)
                return 1
        ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_context.load_cert_chain(cert, key)
    # How this server serves, said once it is about to (every refusal to start came before), in the journal too
    if config is None:  # the browser call page alone, let in by its Origin: every device that reaches it can type
        log(HANDSFREE_LOG, f"no {args.config}: the call page is open to every device that reaches this address; "
                           "voice-call init, then pair your phone, closes that", echo=True)
    if why_not and args.signed_only:
        log(HANDSFREE_LOG, f"{why_not}: own certificate instead, which the app refuses, and the page is signed-only: "
                           "nobody gets in until tailscale serve works "
                           "(sudo tailscale set --operator=$USER; systemctl --user restart call)", echo=True)
    elif why_not:
        log(HANDSFREE_LOG, f"{why_not}: own certificate instead")
    web.run_app(app, host=host, port=where.port, ssl_context=ssl_context, print=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
