#!/usr/bin/env -S sh -c 'exec "$HOME/.local/share/henchline/venv/bin/python3" -E -s "$0" "$@"'
"""Hands-free conversation with the talkback agents: no keys.

    handsfree on | off | status        (handsfree run is the service itself)
    handsfree switch AGENT [WORKSPACE] hand the user over to that agent, announced
    handsfree listen [SECONDS]         keep listening that long (default 180)
    handsfree close                    stop listening until the wake word
    handsfree voiceprint enrol | status
                                       build the user's voiceprint from their private recordings (a soft
                                       signal for talking over a clip and for wake words; see voiceprint.py)
    handsfree hangup                   end the phone call (call/), once talkback has finished speaking
    handsfree ring [--done] [--now] [--urgent] [--no-wait] [--check] [--as SESSION] [WHY]
                                       ring the user's phone (Henchline full-screen, else an ntfy notification
                                       whose Answer opens Henchline) and wait up to a minute for what happened:
                                       exit 0 answered, 2 rang but not answered, 3 declined, 4 answered but the
                                       call couldn't reach the laptop, 5 never reached the phone, 6 not rung
                                       because the user is away (text them instead), 1 not rung.
                                       Unless answered, a missed call with WHY is left in ntfy (the topic is
                                       read from ~/.config/ptt/ntfy-topic). --now: past the 2-minute limit,
                                       for a ring the user asked for. --urgent: past Away, for something that
                                       truly can't wait. --no-wait: ring and return. --done: the
                                       ring reports finished work. --check: the call asks after them if they
                                       go quiet (a wake-up, or an answer is needed). The usual call stays on.
                                       --as SESSION: ring as
                                       that agent (the call server calling back after a quiet call)
    handsfree text [--until-read MIN | --until-replied MIN] [--from NAME] WORDS
                                       a message to the user's phone, not a call: a notification they can
                                       reply to from the notification itself (the reply comes back tagged
                                       [phone · text]); on a call it goes to the chat.
                                       Prints its id. --until-read MIN: wait that long for the user to read
                                       it, then ring if they haven't; --until-replied MIN: the same, until
                                       they answer it (any message of theirs to this agent after it). The
                                       ring comes after the wait; while the phone is offline it may fail.
                                       --from NAME: a script's own name; run with no agent (a timer, a
                                       script) it shows as Reminders, a chat with a bell that takes no
                                       replies. When the phone's push address can't be reached (no
                                       network, not a refusal) and the call server is up, it prints
                                       "queued": it is pushed again every minute for 2 h, and the open
                                       app fetches it for two days. Don't send it again. Exit 0 sent or
                                       queued (or read, or answered), 1 not
    handsfree text-status ID            sent, delivered (on the phone) or read (opened, or replied to)
    handsfree password --for WHY [--file | --prompt TEXT] -- COMMAND... [--and -- COMMAND...]
                                       run COMMAND with a password the user types on the phone, which the agent
                                       never sees: the phone shows WHY, who asks and every command exactly as it
                                       runs (no shell; the program by its full path, refused if you could change
                                       it), and the user sends the password or refuses. It goes to COMMAND's
                                       stdin with a newline; to sudo on this computer only through its askpass
                                       (sudo -A -k, else refused: a face or fingerprint may let sudo in without
                                       reading stdin), with stdin /dev/null; to a remote sudo on stdin (ssh HOST
                                       sudo -S -k); with --file, into a private file whose
                                       path replaces {password_file} in the command; with --prompt, typed once
                                       when TEXT shows on the command's own terminal (kinit; killed if TEXT
                                       doesn't show in 30 s). The output is printed with the password removed.
                                       --and: more commands with the same password, run in order, stopping at the
                                       first that fails. Waits up to 5 minutes. Exit: the first failing command's
                                       code, else 0; 1 when refused, not answered or not asked
    handsfree remind [--keep-awake] [--to "AGENT [in WORKSPACE]" | --to NAME] TIME WORDS
                                       type WORDS into an agent at TIME (08:30, tomorrow 08:30,
                                       2026-11-18 08:30, in 20m), tagged [henchline · scheduled · from
                                       <you>]: yourself by default, or the agent named (from an agent: only
                                       its boss or its own helpers; NAME is a helper's deploy name or tmux
                                       pane, looked up among your own helpers first). Never typed as a slash
                                       command. The call server delivers it, through the same path as a
                                       phone message, even to Cursor. --keep-awake: the laptop
                                       doesn't sleep by itself until it is delivered (a wake-up call); a
                                       closed lid still suspends it. Prints its id
    handsfree remind list | cancel ID   the reminders set, and taking one back
    handsfree deploy --agent claude|cursor|codex|grok | --launcher NAME --folder PATH [--name LABEL] --ask WORDS
                                       start that agent in a new tmux pane in PATH
                                       (a folder that agent already trusts; never
                                       a resumed chat) and type WORDS. The
                                       caller is the boss. The child reports with
                                       `handsfree report`. LABEL (letters, digits,
                                       - and _, up to 32) names it for --to and
                                       end; without one it is AGENT-N. --launcher:
                                       through the user's own launcher of that name
                                       (not with --agent; never a grok one), refused
                                       when its own words give more than you have
    handsfree report WORDS             the caller is a child: WORDS go to the boss
                                       that started it, with corrections since the
                                       last report first. Exit 1 when it has no boss
    handsfree end SESSION|NAME         end that one agent: only its boss, or the
                                       agent itself, may. Siblings are left running.
                                       NAME: one of your helpers, by name or pane
    handsfree send FILE [FILE ...] [WORDS]
                                       show the user files on their phone: in the call's chat while a call
                                       is up, else a Henchline notification (an ntfy one if Henchline can't
                                       be pushed) that saves and opens it. Any type; kept 7 days. Exit 0 sent,
                                       1 not
    handsfree cursor-run (--shell PID[@START] | --cwd PATH) COMMAND
                                       for agents: type one COMMAND line, then Enter, into a Cursor terminal
                                       whose shell is waiting at its prompt (by its shell, PID@START from
                                       --list being the safe form, or by its folder: the one Cursor terminal
                                       in it, or of several, the one its window shows; never a hidden one,
                                       even alone), through that
                                       window's Henchline bridge. Refused when anything runs in that terminal,
                                       for newlines or control characters, or when the folder is ambiguous.
                                       Never the user's words. Exit 0 typed (then says what is in front)
    handsfree cursor-run --list         the Cursor terminals: shell pid@start, folder, what is in front, its
                                       window and whether it is that window's active terminal or hidden
    handsfree show [--screen | --window 0xID] [WORDS]
                                       "show me": a picture of this terminal pane (drawn from tmux's own text,
                                       works with the screen locked), with --window that window's own picture
                                       (also locked), or with --screen the whole screen (also when it isn't in
                                       tmux), sent as `handsfree send` does

The built-in mic runs through the echo canceller (sensing.py). The listener
(listener.py) records a turn when the user talks after a clip, over a clip,
after the wake word or an earbud tap, and routing.py types it, tagged with
how it was heard, into the agent that spoke last.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "core"), str(HERE.parent)]  # hands-free's modules (core/), and the repository for voice/

import routing  # noqa: E402
import tray  # noqa: E402
from callprobe import PhoneCalls  # noqa: E402
from listener import Listener  # noqa: E402
from sensing import EC_UNIT, start_canceller  # noqa: E402
from voice import files  # noqa: E402
from call.host_config import own_name  # noqa: E402
from voice.speech import whisper  # noqa: E402
from voice.state import (ANNOUNCE, AWAY, BY_HANDSFREE, CALL_CHECK, CALL_HANGUP, CALL_MIRROR, CALL_ORIGIN, CALL_RING, CALL_RINGER,  # noqa: E402
                         CHAT_KEY, CLOSE, HANDSFREE_LOG, HANDSFREE_ON, TEXTS, VOICE_NOTE_STALE, VOICE_NOTES, read_json,
                         recent_speakers, record_last,
                         LISTEN, SPEAKERS, Speaker, in_call, log,
                         release_phase, turn_on_handsfree, write_json)
from voice.agents import identity  # noqa: E402
from voice.state import HANDSFREE_UNIT as UNIT  # noqa: E402


RING_TOPIC = Path.home() / ".config/ptt/ntfy-topic"  # the user's own ntfy topic: never printed or logged
RING_SERVER = "https://ntfy.sh"
RING_EVERY = 120  # seconds: an agent can't keep ringing
RING_WAIT = 60  # seconds a ring waits for the answer: it rings for 30, and on a locked phone Answer connects
               # only once it is unlocked
RANG = Path.home() / ".local/state/ptt/call.rang"  # when the user was last rung


def ring(why: str, now: bool = False, wait: bool = True, done: bool = False, as_session: str = "",
         check: bool = False, urgent: bool = False) -> int:
    """An agent wants to talk: the phone rings (Henchline full-screen, or an ntfy notification whose Answer
    opens Henchline's call), then this waits for what happened. Henchline reports back on a one-time ntfy
    address carried in the ring (it works off Tailscale too):

        0 answered            2 rang, not answered       3 declined
        4 answered, but the call couldn't reach the laptop (the phone off Tailscale?)
        5 never reached the phone (offline?)             1 not rung (refused, or no way to ring)

    Without Henchline's push address (the ntfy notification), nothing reports back: no answer is 2. Unless
    answered, a "missed call" with the reason is left in ntfy, which the phone shows when it is online."""
    if in_call():
        print("a phone call is up already")
        return 1
    if AWAY.exists() and not now and not urgent:  # the user can't take a call: the agent learns it here
        print("not rung: the user is away and can't take a call. Text them instead (handsfree text \"…\"). "
              "If it truly can't wait, ring with --urgent.")
        return 6
    if check:  # this ring needs them: the call asks after them if they go quiet. The usual call stays on.
        CALL_CHECK.parent.mkdir(parents=True, exist_ok=True)
        CALL_CHECK.touch()
    if not now and RANG.exists() and time.time() - RANG.stat().st_mtime < RING_EVERY:
        print(f"rang less than {RING_EVERY} s ago; not again yet (--now if the user asked for it)")
        return 1
    try:  # only for the ntfy fallback and the missed call: Henchline's push address works without it
        topic = RING_TOPIC.read_text().strip()
    except OSError:
        topic = ""
    speaker = Speaker.load(SPEAKERS / f"{as_session}.json") if as_session else caller(register=True)
    if as_session and speaker is None:
        print(f"no agent {as_session} known to ring as")
        return 1
    who = (speaker.agent.capitalize() if speaker else "Your crew").encode("ascii", "ignore").decode()  # headers
    reply = f"henchline-{secrets.token_urlsafe(16)}"  # this ring's own, used once
    since = int(time.time()) - 1  # before the push: the phone may say "rang" before the push call returns
    pushed = ring_henchline(speaker.agent if speaker else "handsfree", why, f"{RING_SERVER}/{reply}", done)
    if not (pushed or topic and ntfy(topic, f"{who} is calling", why or "Tap Answer to talk.",
                                     {"Priority": "high", "Tags": "telephone", "Click": "henchline://call",
                                      "Actions": "view, Answer, henchline://call, clear=true"})):
        print("couldn't ring" + ("" if topic else f": no Henchline push address, and no ntfy topic in {RING_TOPIC}"))
        return 1
    RANG.parent.mkdir(parents=True, exist_ok=True)
    RANG.touch()
    if speaker:  # whenever the user answers, even after this stops waiting: the call server routes it there
        write_json(CALL_RINGER, {"session": speaker.session, "agent": speaker.agent, "reply": reply,
                                 "at": time.time()}, private=True)  # the reply name is the ring's secret
    else:  # a script's ring (a reminder): the call says why it rang and who the user's words go to now
        write_json(CALL_RINGER, {"session": "", "agent": "", "why": why, "reply": reply, "at": time.time()},
                   private=True)
    log(HANDSFREE_LOG, f"rang the user ({who})")
    print("rang", flush=True)
    if not wait:
        return 0
    heard: set[str] = set()
    deadline = time.time() + RING_WAIT
    while time.time() < deadline:
        if in_call():  # the call server has routed the user's words to the caller (CALL_RINGER)
            return ring_ended(who, "answered", 0)
        if pushed:
            heard |= replies(reply, since)
            if "declined" in heard:  # they saw it and said no: no missed call to remind them
                return ring_ended(who, "declined", 3)
            if "unreachable" in heard:
                return ring_ended(who, "answered, but the call couldn't reach the laptop (the phone off Tailscale?)",
                                  4, topic, why)
            if "missed" in heard:
                break
        time.sleep(2)
    if pushed and "rang" not in heard and "missed" not in heard:
        return ring_ended(who, "never reached the phone (offline?)", 5, topic, why)
    return ring_ended(who, "rang, not answered", 2, topic, why)


def caller(register: bool = False) -> Speaker | None:
    """The agent running `handsfree ring`: its henchman, its name, and where the call goes. Not whoever
    spoke last (a Cursor ring was announced and answered as Claude, 2026-11-15)."""
    agent, session = identity()
    known = Speaker.load(SPEAKERS / f"{session}.json")
    if known and known.tab:  # this very agent is calling: from its own tab now (resumed in another, say), its process
        from voice.agents import agent_where, vouched
        from voice.desktop import current as desktop
        here, where = desktop().terminals.tab_of_caller(), agent_where()
        moved = bool(here) and here != known.tab
        # A record written while the chat's folder was misread (a background chat named for its daemon's home
        # folder) would keep that name on the phone until the chat next spoke out loud: its texts take the folder
        # it runs in now
        renamed = where != known.where
        # Only the chat itself may change its own record: a process claiming another chat's id (a helper setting
        # its boss's) must not repoint where that chat's replies and rings are typed, refused or not
        if (moved or renamed) and vouched(agent, session) != "":
            moved = renamed = False
        if moved:
            known.tab, known.pid, known.born = here, 0, 0
        if renamed:
            known.where = where
        if known.pin() or moved or renamed:
            known.save(SPEAKERS / f"{session}.json")
    if known or agent == "agent":
        return known
    # Only a ring makes its caller known; a text or a file doesn't put it in the crew. Except a Cursor editor chat:
    # its own key comes only from its chat id, and the phone's reply must find it (and its window) again
    if not register and not CHAT_KEY.search(session):
        return Speaker(session, agent)
    # Never heard through talkback: found now, as talkback would (its workspace, its terminal tab), and kept, so an
    # answered ring can be put through to it (a Cursor ring was routed to Claude, 2026-11-15). Not made the one
    # spoken words go to: that is still whoever spoke last, until the ring is answered
    from voice.agents import agent_where, vouched
    from voice.desktop import current as desktop
    if vouched(agent, session):  # a claimed id the process tree doesn't back: not written down as that chat
        return Speaker(session, agent)
    speaker = Speaker(session, agent, agent_where(), desktop().terminals.tab_of_caller())
    speaker.pin()
    speaker.save(SPEAKERS / f"{session}.json")
    speaker.replaces_found()  # found running from a new chat before it texted: that chat follows it
    return speaker


def vouched_caller(register: bool = False) -> Speaker | None:
    """`caller`, refused (None, with why printed) when the process tree doesn't back its claim to be that session:
    for commands that act as one agent on others (deploy, report, end, remind), so a child can't pass for its boss
    by setting the boss's session id in its environment."""
    from voice.agents import vouched
    speaker = caller(register)
    if speaker is None:
        return None
    why = vouched(speaker.agent, speaker.session)
    if why:
        log(HANDSFREE_LOG, f"refused {speaker.session[:40]}'s command: {why}")
        print(f"refused: {why}")
        return None
    return speaker


def ring_ended(who: str, what: str, code: int, topic: str = "", why: str = "") -> int:
    """Says how the ring went (and logs it); unless answered, leaves a missed call in ntfy."""
    if code and topic:
        ntfy(topic, f"Missed call from {who}", why or "They wanted to talk.", {"Tags": "telephone_receiver"})
    log(HANDSFREE_LOG, f"{who}'s call: {what}")
    print(what + (" (a missed call was left in ntfy)" if code and topic else ""))
    return code


def send(args: list[str]) -> int:
    """Files for the user's phone, from the agent running this: `handsfree send FILE … [WORDS]` (the leading
    arguments that are files are the files; the rest are the words that come with them)."""
    paths = []
    while args and Path(args[0]).expanduser().is_file():
        paths.append(Path(args.pop(0)).expanduser())
    if refused := [p for p in paths if files.private(p)]:
        print(f"not sent: {', '.join(map(str, refused))} looks like keys or credentials, which stay on the laptop")
        return 1
    if not paths:
        print("usage: handsfree send FILE [FILE ...] [WORDS]  (no such file: " + (args[0] if args else "none given") + ")")
        return 1
    words = " ".join(args)
    speaker = caller()
    agent, session = (speaker.agent, speaker.session) if speaker else identity()
    metas = [files.post(p, words if i == len(paths) - 1 else "", agent, session) for i, p in enumerate(paths)]
    if in_call():  # the call server shows them in the chat within a moment
        print(f"sent to the call's chat: {', '.join(m['name'] for m in metas)}")
        log(HANDSFREE_LOG, f"{agent} sent {len(metas)} file(s) to the call's chat")
        return 0
    origin = CALL_ORIGIN.read_text().strip() if CALL_ORIGIN.exists() else ""
    if not origin:
        print("no call has connected yet, so the phone's address for files isn't known: call once, then send")
        return 1
    pushed = 0
    for meta in metas:
        url = origin + files.link(meta)
        body = {"agent": agent, "session": session, "why": meta["text"], "file": {"url": url, "name": meta["name"],
                                                             "type": meta["type"], "size": meta["size"]}}
        if CALL_RING.exists() and push(json.dumps(body).encode()):
            files.delivered(meta)
            pushed += 1
    if pushed < len(metas):  # kept for the next call's chat; ntfy only says so, the link (a secret) stays here
        topic = RING_TOPIC.read_text().strip() if RING_TOPIC.exists() else ""
        if topic:
            ntfy(topic, f"{agent.capitalize()} sent you {len(metas) - pushed} file(s)",
                 "They'll be in the chat when you next call from Henchline (kept a week).", {"Tags": "paperclip"})
    log(HANDSFREE_LOG, f"{agent} sent {len(metas)} file(s), {pushed} pushed to the phone")
    print(f"pushed {pushed} of {len(metas)} to the phone as notifications"
          + ("; the rest show in the chat on the next call" if pushed < len(metas) else ""))
    return 0 if pushed == len(metas) else 2


def show(args: list[str]) -> int:
    """A picture of what the agent running this sees, into the call's chat (or the phone): its own terminal pane,
    one window (`--window 0xID`, its own pixels, so a locked screen still shows that window), or `--screen` for
    the whole screen. The rest of the arguments are the words that go with it."""
    from voice import screenshot
    whole = "--screen" in args
    wid = ""
    if "--window" in args:
        at = args.index("--window")
        if at + 1 >= len(args):
            print("usage: handsfree show [--screen | --window 0xID] [WORDS]")
            return 1
        wid = args[at + 1]
        args = args[:at] + args[at + 2:]
    words = [a for a in args if a != "--screen"]
    if any(a.startswith("--") for a in words):
        print("usage: handsfree show [--screen | --window 0xID] [WORDS]")
        return 1
    if wid:
        match = next((item for item in screenshot.windows() if item["id"] == wid), None)
        label = (match["title"] or match["app"]) if match else "a window"
        path, why = screenshot.take("window", wid, of=label)
    elif whole:
        path, why = screenshot.take("screen", of="the whole screen")
    else:
        speaker = caller()
        tab = speaker.tab if speaker and speaker.tab and speaker.tab.owner == "tmux" else None
        pane = tab.address if tab else os.environ.get("TMUX_PANE", "")
        path, why = screenshot.take("pane", pane=pane)
        if path is None and not pane:  # not in tmux: the screen, as before
            path, why = screenshot.take("screen")
    if path is None:
        print(why)
        return 1
    return send([str(path), *words])


def taken_as(args: list[str]) -> tuple[list[str], str | None]:
    """`--as SESSION` out of the arguments: on that agent's behalf (talkback's own worker, for one). None: bad."""
    if "--as" not in args:
        return args, ""
    at = args.index("--as")
    if at + 1 >= len(args):
        print("--as needs an agent's session")
        return args, None
    session = args[at + 1]
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", session) or ".." in session:
        print("--as needs an agent's session (letters, digits, - _ .)")
        return args, None
    return args[:at] + args[at + 2:], session


def sender(name: str = "") -> tuple[str, str]:
    """A text with no agent behind it (a timer, a script, the class reminder over ssh): "reminders", under a key named
    for it (--from NAME), so the phone shows a Reminders chat with a bell, not a nameless "Agent" (the user's
    screenshot, 2026-11-21). Nothing reads replies to it."""
    slug = re.sub(r"[^a-z0-9_.-]+", "_", (name or "reminders").strip().lower()).strip("_") or "reminders"
    return "reminders", f"reminders-{slug}"[:120]


def text(words: str, until_read: float = 0, until: str = "read", as_session: str = "", sent_by: str = "") -> int:
    """A message for the user's phone from the agent running this: a notification with a reply box, or a line
    in the call's chat when a call is up. Its id is printed: `handsfree text-status ID` says how far it got,
    the way messaging apps do it (sent, delivered: on the phone, read: the user opened that chat or replied). until_read:
    minutes to wait for it to be read (until="read"), or answered (until="replied": any message of the user's to
    this agent after it), and then ring if it wasn't: a text first, a call when it goes unanswered (the user's
    idea, 2026-11-16)."""
    if not words.strip():
        print("usage: handsfree text [--until-read MINUTES | --until-replied MINUTES] [--from NAME] WORDS")
        return 1
    if as_session:
        agent, session = as_session.split("-", 1)[0], as_session
    elif sent_by:
        agent, session = sender(sent_by)
    else:
        speaker = caller()
        agent, session = (speaker.agent, speaker.session) if speaker else identity()
        if agent == "agent":  # no agent at all runs this: a timer or a script
            agent, session = sender()
    tid = secrets.token_hex(8)
    # The words kept too (private): the app fetches any text whose push never reached it (2026-11-18). Records
    # older than a week go, so the folder (read on every catch-up) stays small
    for old in TEXTS.glob("*.json"):
        try:
            if time.time() - old.stat().st_mtime > 7 * 86400:
                old.unlink()
        except OSError:
            pass
    expire_queued()
    write_json(TEXTS / f"{tid}.json", {"id": tid, "agent": agent, "session": session, "status": "sent",
                                       "at": time.time(), "words": words}, private=True)
    record_last(session, words, mine=False, agent=agent)
    sent = False
    if in_call():  # the chat shows it within a moment
        write_json(CALL_MIRROR / f"{time.time_ns()}.json", {"session": session, "from": agent.capitalize(),
                                                            "text": words, "tid": tid}, private=True)
        print(f"sent to the call's chat (id {tid})")
        sent = True
    outcome = ""
    if not sent and CALL_RING.exists():
        outcome = push_outcome(text_push(tid, agent, session, words), {"Priority": "high", "Tags": "speech_balloon"})
        if outcome == "sent":
            log(HANDSFREE_LOG, f"{agent} texted the phone")
            print(f"sent to the phone (id {tid})")
            sent = True
            start_detached("text-backup", tid)
        elif outcome == "refused":  # a dead or rejected address: waiting won't help, so it is not queued
            log(HANDSFREE_LOG, f"{agent} text {tid}: the push address refused it")
    if not sent and ntfy_text(tid, agent, words):
        print("sent as an ntfy notification (no reply box: Henchline couldn't be pushed)")
        return 0
    if not sent and outcome == "unreachable" and call_server_up():
        # Kept for the app's own catch-up (/texts/pending) and pushed again by a worker until it lands: a text on
        # its way, not a failure. Reported as one, a caller that retries (the class reminders) sent it again every
        # five minutes, and the phone got them all at once later (2026-11-26). Never the words in the log
        update_text(tid, queued=time.time())
        log(HANDSFREE_LOG, f"{agent} text {tid} queued: the phone couldn't be reached")
        print(f"queued (id {tid}): the phone can't be reached now; it is pushed again every minute for "
              f"{RETRY_FOR // 3600} h, and the app fetches it when opened")
        start_detached("text-retry", tid)
        sent = True
    if sent:
        if until_read <= 0:
            return 0
        deadline = time.time() + until_read * 60
        while time.time() < deadline:
            if until == "read" and text_status(tid) == "read" or until == "replied" and text_replied(tid):
                print(until)
                return 0
            time.sleep(5)
        print(f"not {until} in {until_read:g} min: ringing")
        return ring(words, now=False, wait=True)
    TEXTS.joinpath(f"{tid}.json").unlink(missing_ok=True)  # never shown: the app mustn't fetch it later either
    if outcome == "unreachable":
        print("not queued: the call server is down, and it is what the app fetches missed texts from")
    print("couldn't reach the phone")
    return 1


PASSWORD_USAGE = "usage: handsfree password --for WHY [--file | --prompt TEXT] -- COMMAND... [--and -- COMMAND...]"


def password(args: list[str]) -> int:
    """`handsfree password`: the commands run with a password the user sends from the phone (call/password_*.py).
    The agent running this never sees the password, only the commands' output with it removed. SIGTERM and SIGHUP
    (an agent's tool timeout, a closed terminal) end it through its cleanup, so no card is left for a request
    nobody waits for."""
    def interrupted(signum: int, frame: object) -> None:
        raise SystemExit(128 + signum)
    before = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        return _ask_and_run(args)
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)


def _ask_and_run(args: list[str]) -> int:
    from call import password_commands, password_requests, password_seal
    from call.host_config import HostConfig
    from call.password_commands import NotAsked
    from call.password_requests import Mode, Outcome
    if "--" not in args:
        print(PASSWORD_USAGE)
        return 1
    options, rest = args[:args.index("--")], args[args.index("--") + 1:]
    why, mode, prompt = "", Mode.STDIN, ""
    while options:
        flag = options.pop(0)
        if flag == "--for" and options:
            why = options.pop(0).strip()
        elif flag == "--file" and mode is Mode.STDIN:
            mode = Mode.FILE
        elif flag == "--prompt" and options and mode is Mode.STDIN:
            mode, prompt = Mode.PROMPT, options.pop(0)
        else:
            print(PASSWORD_USAGE)
            return 1
    if not why or (mode is Mode.PROMPT and not prompt):
        print(PASSWORD_USAGE + "  (--for needs words, --prompt the text the command asks with)")
        return 1
    # "--and --" starts the next command; any other "--and" is the command's own
    commands: list[list[str]] = [[]]
    while rest:
        if rest[:2] == ["--and", "--"]:
            commands.append([])
            rest = rest[2:]
        else:
            commands[-1].append(rest.pop(0))
    speaker = vouched_caller(register=True)
    if speaker is None:
        print("not asked: couldn't tell which agent is asking")
        return 1
    try:
        commands = password_commands.resolve_commands(commands, mode, os.environ.get("PATH"))
        key_file = HostConfig.load(HOST_CONFIG).key_file
    except NotAsked as exc:
        print(f"not asked: {exc}")
        return 1
    except (OSError, ValueError):
        print("not asked: this computer has no usable host.json (voice-call init), so no paired phone can answer")
        return 1
    try:
        host_key = password_seal.load_host_key(password_seal.host_key_path(key_file))
    except (OSError, ValueError) as exc:
        print(f"not asked: no usable password key ({exc}); the call server makes it as it starts")
        return 1
    folder = os.getcwd()
    try:
        request_id = password_requests.register(
            asker=speaker.spoken(), folder=folder, why=why, commands=commands,
            writable=password_commands.writable_paths(commands, folder),
            askpass=[password_commands.uses_askpass(argv) for argv in commands], mode=mode, prompt=prompt,
            now=time.time())
    except RuntimeError as exc:
        print(f"not asked: {exc}")
        return 1
    log(HANDSFREE_LOG, f"{speaker.agent} asked the phone for a password ({request_id[:8]})")
    try:
        # Only WHY goes in the text (it may leave by ntfy): the commands are shown on the card, over the signed API
        # The app looks for the card again on a text starting "Needs a password:" (PasswordRequestCard.ASKING_TEXT)
        if text(f"Needs a password: {why}. Answer it in Henchline within {password_requests.LIFETIME_S // 60} "
                "minutes.", as_session=speaker.session):
            print("the phone wasn't told; the card still shows when Henchline is opened")
        print(f"waiting up to {password_requests.LIFETIME_S // 60} minutes for the phone", flush=True)
        outcome, sealed = password_requests.wait_for_answer(request_id)
    finally:
        password_requests.delete(request_id)
    log(HANDSFREE_LOG, f"{speaker.agent}'s password request {request_id[:8]}: {outcome.value}")
    if outcome is Outcome.REFUSED:
        print("refused")
        return 1
    if outcome is not Outcome.SEALED:
        print("nobody answered in time" if outcome is Outcome.EXPIRED else "the request was taken away unanswered")
        return 1
    try:
        aad = password_seal.aad_of(request_id, commands, folder, mode, prompt)
        secret = password_seal.open_sealed(host_key, sealed, aad)
    except ValueError as exc:
        print(f"not run: {exc}")
        return 1
    try:
        if b"\n" in secret or b"\r" in secret:  # it would end the line a prompt or stdin reads early
            print("not run: the password had a line break")
            return 1
        print(f"answered: running {len(commands)} command{'s' if len(commands) > 1 else ''}", flush=True)
        return password_commands.run_commands(commands, secret, mode, prompt, sys.stdout.buffer, sys.stderr.buffer)
    finally:
        password_seal.wipe(secret)


def text_replied(tid: str) -> bool:
    """Has the user answered that text: any message of theirs to its agent since (the call server marks it)."""
    return bool(read_json(TEXTS / f"{tid}.json").get("replied")) if tid else False


def text_status(tid: str) -> str:
    """sent, delivered (it reached the phone) or read (the user opened that chat, or replied); "" if unknown."""
    return str(read_json(TEXTS / f"{tid}.json").get("status", "")) if tid else ""


RETRY_EVERY = 60  # seconds between a queued text's pushes
RETRY_FOR = 2 * 3600  # how long a queued text is pushed again before only the app's catch-up is left
PENDING_FOR = 2 * 86400  # the call server's /texts/pending window: a queued text unseen after it is gone


def text_push(tid: str, agent: str, session: str, words: str) -> bytes:
    return json.dumps({"agent": agent, "session": session, "text": words, "id": tid}).encode()


def update_text(tid: str, **fields) -> None:
    record = read_json(TEXTS / f"{tid}.json")
    if record:
        write_json(TEXTS / f"{tid}.json", {**record, **fields}, private=True)


def ntfy_text(tid: str, agent: str, words: str, headers: dict | None = None) -> bool:
    """The text as a plain ntfy notification. When it went, the record says so, and the call server no longer
    offers it to the app's catch-up: that would show the same words as a second new notification."""
    topic = RING_TOPIC.read_text().strip() if RING_TOPIC.exists() else ""
    if not (topic and ntfy(topic, agent.capitalize(), words, {"Tags": "speech_balloon", **(headers or {})})):
        return False
    update_text(tid, ntfy_at=time.time())
    return True


def start_detached(command: str, tid: str) -> None:
    subprocess.Popen(  # not a thread: `handsfree text` must return now, and the worker outlives it
        [sys.executable, str(Path(__file__).resolve()), command, tid],
        start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def call_server_up() -> bool:
    """The call server serves /texts/pending and takes the phone's delivered/read: without it nothing is queued."""
    return subprocess.run(["systemctl", "--user", "is-active", "--quiet", "call.service"]).returncode == 0


def _retry_text(tid: str, every: float = RETRY_EVERY, retry_for: float = RETRY_FOR) -> str:
    """A queued text pushed again until it lands: every minute, push and then ntfy, until the phone confirms it
    (its status leaves "sent"), a push or ntfy goes through, or `retry_for` is up. How it ended."""
    deadline = time.time() + retry_for
    while True:
        time.sleep(every)
        record = read_json(TEXTS / f"{tid}.json")
        agent = str(record.get("agent") or "Henchline")
        if record.get("status") != "sent":
            return "confirmed" if record else "gone"
        words = str(record.get("words") or "")
        outcome = push_outcome(text_push(tid, agent, str(record.get("session") or ""), words),
                               {"Priority": "high", "Tags": "speech_balloon"}) if CALL_RING.exists() else "refused"
        if outcome == "sent":
            log(HANDSFREE_LOG, f"{agent} text {tid} pushed after being queued")
            return "pushed"
        if ntfy_text(tid, agent, words, {"Priority": "high"}):
            log(HANDSFREE_LOG, f"{agent} text {tid} sent by ntfy after being queued")
            return "ntfy"
        if outcome == "refused":
            log(HANDSFREE_LOG, f"{agent} text {tid} queued, then the push address refused it: left to the app")
            return "refused"
        if time.time() >= deadline:
            log(HANDSFREE_LOG, f"{agent} text {tid} still not pushed after {retry_for / 3600:g} h: left to the "
                               "app's catch-up")
            return "gave up"


def expire_queued() -> None:
    """A queued text the phone never fetched within the call server's window is gone unseen: said once in the log."""
    for path in TEXTS.glob("*.json"):
        record = read_json(path)
        if (record.get("queued") and record.get("status") == "sent" and not record.get("expired")
                and time.time() - float(record.get("at", 0)) > PENDING_FOR):
            log(HANDSFREE_LOG, f"{record.get('agent') or 'Henchline'} text {record.get('id')} expired unseen: "
                               "the phone never fetched it")
            write_json(path, {**record, "expired": time.time()}, private=True)


def _backup_text(tid: str) -> None:
    """The app push can be accepted and still never shown (the phone asleep, or its address stale). If the phone
    hasn't confirmed the text, say it as a normal notification too. Run as its own process: the text command
    itself must return at once."""
    time.sleep(20)  # the app fetches unconfirmed texts every 15 s; sooner, a text about to be confirmed is also pushed
    record = read_json(TEXTS / f"{tid}.json")
    if record.get("status") != "sent":
        return
    agent = str(record.get("agent") or "Henchline")
    if ntfy_text(tid, agent, str(record.get("words") or ""), {"Priority": "high"}):
        log(HANDSFREE_LOG, f"{agent} text not confirmed by the phone: sent the backup notification")


HOST_CONFIG = Path.home() / ".config/henchline/host.json"  # this computer's identity for paired phones, if set up


def with_host(body: bytes) -> bytes:
    """A push names the computer it comes from (host.json's host_id), when it has one: a phone paired with more
    than one computer then knows whose agent it is. Unchanged without host.json, or if it can't be read."""
    try:
        host_id = json.loads(HOST_CONFIG.read_text()).get("host_id")
        message = json.loads(body)
    except (OSError, ValueError, AttributeError):
        return body
    if not isinstance(host_id, str) or not host_id or not isinstance(message, dict):
        return body
    return json.dumps({**message, "host_id": host_id}).encode()


def push(body: bytes, headers: dict | None = None, to: str = "") -> bool:
    """Henchline's own push address (the ntfy app wakes it): never printed. `to`: that address as already read
    (a call probe goes only to the one checked as understanding it)."""
    return push_outcome(body, headers, to) == "sent"


def push_outcome(body: bytes, headers: dict | None = None, to: str = "") -> str:
    """push, saying how it went: "sent"; "unreachable" (no network, DNS, a timeout: worth trying again later); or
    "refused" (the push server answered with an HTTP error, or the address is unusable: trying again won't help)."""
    body = with_host(body)
    try:
        urllib.request.urlopen(urllib.request.Request(to or CALL_RING.read_text().strip(), data=body,
                                                      headers={"Content-Type": "application/json", **(headers or {})}),
                               timeout=10).close()
        return "sent"
    except urllib.error.HTTPError as exc:  # before OSError: an HTTPError is one
        print(f"Henchline's push address refused it (HTTP {exc.code})")
        return "refused"
    except ValueError as exc:
        print(f"Henchline's push address failed ({exc.__class__.__name__})")
        return "refused"
    except OSError as exc:  # URLError (DNS, refused connection), a timeout
        print(f"Henchline's push address failed ({exc.__class__.__name__})")
        return "unreachable"


def replies(reply: str, since: int) -> set[str]:
    """What Henchline has posted to this ring's reply address so far: rang, declined, missed, unreachable."""
    try:
        with urllib.request.urlopen(f"{RING_SERVER}/{reply}/json?poll=1&since={since}", timeout=10) as answer:
            events = [json.loads(line) for line in answer.read().decode().splitlines() if line.strip()]
    except (OSError, ValueError):
        return set()
    return {e.get("message", "").strip() for e in events if e.get("event") == "message"}


def ring_henchline(agent: str, why: str, reply: str, done: bool = False) -> bool:
    """Henchline's own push address, if it gave one: a full-screen call with the agent's henchman and tone,
    which posts what happens to it (rang, declined, missed, unreachable) to `reply`."""
    if not CALL_RING.exists():
        return False
    if push(json.dumps({"agent": agent, "why": why, "reply": reply, "kind": "done" if done else "need"}).encode()):
        return True
    print("an ntfy notification instead")
    return False


def ntfy(topic: str, title: str, message: str, headers: dict[str, str]) -> bool:
    """A notification on the user's phone; the topic is never printed."""
    try:
        urllib.request.urlopen(urllib.request.Request(f"{RING_SERVER}/{topic}", data=message.encode(),
                                                      headers={"Title": title, **headers}), timeout=10).close()
        return True
    except (OSError, ValueError) as exc:
        print(f"ntfy failed: {exc.__class__.__name__}")
        return False


def run() -> int:
    # A desktop-restored copy, on top of the service. It would be a second listener and a second headset.
    if any(a == "-session" or a.startswith("-session=") for a in sys.argv[1:]):
        return 0
    cfg = whisper.Config.load(HANDSFREE_LOG)
    canceller_since = start_canceller()
    transcriber = whisper.Transcriber(cfg, HANDSFREE_LOG)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    listener = Listener(cfg, transcriber, stop, canceller_since, phone=PhoneCalls(push, replies, RING_SERVER))
    threading.Thread(target=listener.run, daemon=True).start()
    threading.Thread(target=voice_notes, args=(transcriber, stop), daemon=True).start()
    log(HANDSFREE_LOG, "on")
    if ANNOUNCE.exists():  # only when the user turned it on, not on every restart
        ANNOUNCE.unlink(missing_ok=True)
        routing.say("Hands-free is on.")
    try:
        tray.show(listener, stop)
    finally:
        stop.set()
        release_phase(BY_HANDSFREE)
        HANDSFREE_ON.unlink(missing_ok=True)
        log(HANDSFREE_LOG, "off")
    return 1 if listener.crashed else 0  # non-zero: systemd starts it again


def voice_notes(transcriber: whisper.Transcriber, stop: threading.Event) -> None:
    """Voice messages recorded in Henchline off a call (the call server keeps them in VOICE_NOTES): each one
    transcribed with hands-free's own Whisper and typed into the agent whose chat it was recorded in, tagged
    [phone · voice message]; what was heard, or why not, goes back for the phone to show."""
    while not stop.wait(1.0):
        for meta_path in sorted(VOICE_NOTES.glob("*.json")):
            try:  # one bad note never stops the rest
                voice_note(transcriber, meta_path)
            except Exception as exc:
                log(HANDSFREE_LOG, f"voice message {meta_path.stem} failed: {exc!r}")
                write_json(meta_path, {**read_json(meta_path), "status": "failed", "note": f"{own_name()} failed on it."},
                           private=True)
                meta_path.with_suffix(".wav").unlink(missing_ok=True)


def voice_note(transcriber: whisper.Transcriber, meta_path: Path) -> None:
    meta = read_json(meta_path)
    age = time.time() - meta.get("at", 0)
    wav = meta_path.with_suffix(".wav")
    if meta.get("status") != "waiting":
        if age > 86400:  # the phone has long since asked: gone after a day
            meta_path.unlink(missing_ok=True)
        return
    if age > VOICE_NOTE_STALE:  # the phone has given up on it: never typed late
        late = f"Not sent: {own_name()} didn't transcribe it in time."
        write_json(meta_path, {**meta, "status": "failed", "note": late}, private=True)
        wav.unlink(missing_ok=True)
        return
    # Taken: the call server's status check no longer drops it as stale while it is transcribed
    write_json(meta_path, {**meta, "status": "transcribing"}, private=True)
    try:
        plain, rich = transcriber.file(wav)
    except Exception as exc:  # a bad file, or Whisper failing: said, not left waiting
        plain, rich = "", ""
        log(HANDSFREE_LOG, f"voice message not transcribed: {exc}")
    # By equality with an agent hands-free knows, as the call server checks: the session never becomes a path
    target = next((s for s in recent_speakers() if s.session == meta.get("session")), None)
    if not plain.strip():
        result = {"status": "failed", "note": "Nothing heard in it."}
    elif time.time() - meta.get("at", 0) > VOICE_NOTE_STALE + 25:  # transcribed after the phone gave up (180 s)
        result = {"status": "failed", "text": plain, "note": "Not sent: transcribed too late."}
    elif not target or (why := routing.place(target)) or not routing.reachable(target):
        result = {"status": "failed", "text": plain, "note": why if target and why else "That agent isn't reachable."}
    elif delivery := routing.deliver(rich or plain, routing.Heard.VOICE_NOTE, to=target):
        # Typed, or held for a Claude asking on its screen: then the note says so
        result = {"status": "done", "text": plain, **({"note": delivery.why} if delivery.why else {})}
    else:
        result = {"status": "failed", "text": plain, "note": "It couldn't be typed to the agent."}
    write_json(meta_path, {**meta, **result}, private=True)
    wav.unlink(missing_ok=True)
    log(HANDSFREE_LOG, f"voice message: {result['status']}")


def switch(words: list[str]) -> int:
    if not words:
        sys.exit("usage: handsfree switch claude|cursor|codex [workspace words]")
    target = routing.find(words[0], " ".join(words[1:]) or None)
    if target is None:
        print(f"no {words[0]} has spoken through talkback in the last day")
        return 1
    routing.switch_to(target)
    routing.say(f"Now talking to {target.spoken()}.")
    print(f"now talking to {target.spoken()}")
    return 0


def remind(args: list[str]) -> int:
    """`handsfree remind …`: a scheduled message (voice/reminders.py), delivered by the call server."""
    from voice import reminders

    if args[:1] == ["list"]:
        for r in reminders.listed():
            at = time.strftime("%a %d %b %H:%M", time.localtime(r["at"]))
            print(f"{r['id']}  {at}  {r['state']:9}  {r['session']}  {r['words'][:60]}"
                  + (f"  ({r['note']})" if r.get("note") else ""))
        return 0
    if args[:1] == ["cancel"]:
        if len(args) < 2 or not reminders.cancel(args[1]):
            print("no pending reminder with that id (handsfree remind list)")
            return 1
        print("cancelled")
        return 0
    keep_awake = "--keep-awake" in args
    args = [a for a in args if a != "--keep-awake"]
    to = ""
    if "--to" in args:
        at = args.index("--to")
        if at + 1 >= len(args):
            print('--to needs an agent or a helper\'s name, e.g. --to "cursor in physical health" or --to tests')
            return 1
        to, args = args[at + 1], args[:at] + args[at + 2:]
    # The time is the first one or two words ("tomorrow 08:30", "in 20m"), the rest the message
    for n in (3, 2, 1):
        try:
            due = reminders.when(" ".join(args[:n]))
            words = " ".join(args[n:]).strip()
            break
        except ValueError:
            continue
    else:
        print("usage: handsfree remind [--keep-awake] [--to AGENT|NAME] TIME WORDS  "
              "(TIME: 08:30, tomorrow 08:30, in 20m)")
        return 1
    if not words:
        print("nothing to say: handsfree remind TIME WORDS")
        return 1
    from voice import chains
    from voice.agents import run_by_agent
    # The process tree, not the environment, says whether an agent is asking: a timer or a script may send to anyone
    me = vouched_caller(register=True) if run_by_agent() else None
    if run_by_agent() and me is None:
        print("couldn't tell which agent is asking, so no reminder was set")
        return 1
    # A name (or tmux pane) from the caller's own deploys first: it never reaches outside the caller's chain
    from voice.minions import helper
    named = helper(me.session, to) if to and me is not None else {}
    if named and not named["live"]:
        print(f"{to} has ended, so no reminder was set")
        return 1
    if named and not named["session"]:
        print(f"{to} (tmux {named['pane']}) hasn't spoken yet, so it has no chat to remind: "
              "try again once it has reported")
        return 1
    if named:
        session = named["session"]
    elif to:
        target = routing.find_by_name(to)
        if target is None:
            print(f"no agent heard lately matches {to!r}")
            return 1
        session = target.session
        # An agent reaches only its own chain: itself, the boss that started it, or a child it started
        if me is not None:
            mine, boss = chains.aliases(me.session), chains.parent_of(me.session)
            own = session in mine or (boss and session in chains.aliases(boss)) \
                or chains.parent_of(session) in mine
            if not own:
                print(f"an agent can only remind itself, its boss or its own helpers, not {target.spoken()}")
                return 1
    else:
        if me is None:
            print("couldn't tell which agent is asking: use --to")
            return 1
        session = me.session
    # Always an agent's (or a script's) reminder, never the user's: tagged with who set it, and never typed as a
    # slash command when it is due
    item = reminders.add(due, session, words, "agent", keep_awake, sender=(f"{me.agent} in {me.where}" if me.where else me.agent) if me else "")
    print(f"reminder {item['id']} for {time.strftime('%a %d %b %H:%M', time.localtime(due))} to {session}"
          + (" (the laptop stays awake until then)" if keep_awake else ""))
    if subprocess.run(["systemctl", "--user", "is-active", "--quiet", "call.service"]).returncode != 0:
        print("note: the call server is down, and it is what delivers reminders (./install.sh call)")
    return 0


def cursor_run(args: list[str]) -> int:
    """`handsfree cursor-run`: one command line into a Cursor terminal's waiting shell, asked for by an agent."""
    from voice.desktop import cursor_term
    if args == ["--list"]:
        listing = cursor_term.windows_listing()
        for shell in cursor_term.shells():
            print(cursor_term.describe(shell, listing))
        return 0
    if len(args) != 3 or args[0] not in ("--shell", "--cwd"):
        print("usage: handsfree cursor-run (--shell PID[@START] | --cwd PATH) COMMAND, or --list")
        return 1
    how, where, line = args
    listing = None  # what the windows say about their terminals: asked only when it is needed
    if how == "--shell":
        found = re.fullmatch(r"(\d+)(?:@(\d+))?", where)
        if not found:
            print("--shell takes a pid, or pid@start as --list shows it")
            return 1
        shell = int(found.group(1))
        if found.group(2) and cursor_term.born(shell) != int(found.group(2)):
            print(f"terminal {where} is gone: its shell isn't that process any more")
            return 1
        others = [shell]
    else:
        # The one its window shows, never a hidden one: a restart brings back hidden terminals (Cursor's own
        # agent's shells) and old ones, in the same folders
        matching = cursor_term.shells_in(where)
        if not matching:
            print(f"no Cursor terminals are in {where}")
            return 1
        listing = cursor_term.windows_listing()
        picked = cursor_term.preferred(matching, listing)
        if len(picked) != 1:
            why = ("hidden in its window, so you wouldn't see what runs" if len(matching) == 1 else
                   "all of them hidden in their windows" if not picked else
                   f"{len(picked)} of them could be the one shown")
            print(f"{len(matching)} Cursor terminal{'s are' if len(matching) > 1 else ' is'} in {where}, {why}; "
                  "name one with --shell:\n" + "\n".join(cursor_term.describe(m, listing) for m in matching))
            return 1
        shell, others = picked[0], matching
    tab = cursor_term.tab_of_shell(shell)
    why = cursor_term.run_line(tab, line) if tab else "that isn't a Cursor terminal's shell"
    listing = cursor_term.windows_listing() if listing is None else listing
    if why:
        print(f"not typed: {why}\n" + "\n".join(cursor_term.describe(m, listing) for m in others))
        return 1
    print(f"typed into terminal {tab.address} ({cursor_term.cwd_of(shell)}), "
          + cursor_term.where_shown(listing.get(shell, [])))
    for _ in range(30):  # what the command started, to look at: the shell gives the terminal to it
        time.sleep(0.1)
        if not cursor_term.shell_waiting(shell):
            break
    print("in front now: " + cursor_term.in_front(shell))
    return 0


def main() -> int:
    if {"-h", "--help"} & set(sys.argv[1:]):  # anywhere: never a ring or a text with "--help" as its words
        print(__doc__)
        return 0
    command, args = (sys.argv[1], sys.argv[2:]) if len(sys.argv) > 1 else ("status", [])
    if command == "type-into-cursor":  # internal: routing.deliver runs it in a child process
        return 0 if routing.type_into_cursor(*args) else 1
    if command == "run":
        return run()
    if command == "on":
        return turn_on_handsfree()
    if command == "off":
        HANDSFREE_ON.unlink(missing_ok=True)
        return subprocess.call(["systemctl", "--user", "stop", UNIT, EC_UNIT])
    if command == "switch":
        return switch(args)
    if command == "listen":
        LISTEN.write_text(str(time.time() + float(args[0] if args else 180)))
        return 0
    if command == "ring":
        now = "--now" in args  # the user asked for this ring: past the limit meant for agents
        wait = "--no-wait" not in args
        done = "--done" in args
        check = "--check" in args
        urgent = "--urgent" in args  # past Away: something that truly can't wait
        args, as_session = taken_as(args)
        if as_session is None:
            return 1
        return ring(" ".join(a for a in args if a not in ("--now", "--no-wait", "--done", "--check", "--urgent")), now,
                    wait, done, as_session, check, urgent)
    if command == "remind":
        return remind(args)
    if command == "deploy":
        from voice.minions import deploy
        return deploy(args, vouched_caller)
    if command == "report":
        from voice.minions import report
        return report(args, vouched_caller)
    if command == "end":
        from voice.minions import end
        return end(args, vouched_caller)
    if command == "send":
        return send(args)
    if command == "show":
        return show(args)
    if command == "cursor-run":
        return cursor_run(args)
    if command == "text":
        args, as_session = taken_as(args)
        if as_session is None:
            return 1
        minutes, until = 0.0, "read"
        for flag in ("--until-read", "--until-replied"):
            if flag in args:
                at = args.index(flag)
                try:
                    minutes = float(args[at + 1])
                except (IndexError, ValueError):
                    print(f"{flag} needs minutes")
                    return 1
                args = args[:at] + args[at + 2:]
                until = flag.removeprefix("--until-")
        sent_by = ""
        if "--from" in args:  # a script's own name, for its Reminders chat on the phone
            at = args.index("--from")
            if at + 1 >= len(args) or not args[at + 1].strip():
                print("--from needs a name")
                return 1
            sent_by = args[at + 1]
            args = args[:at] + args[at + 2:]
        return text(" ".join(args), minutes, until, as_session, sent_by)
    if command == "password":
        return password(args)
    if command == "text-backup" and args:  # internal: the backup, detached so `handsfree text` returns now
        _backup_text(args[0])
        return 0
    if command == "text-retry" and args:  # internal: a queued text's pushes, detached the same way
        _retry_text(args[0])
        return 0
    if command == "text-status":
        status = text_status(args[0] if args else "")
        down = not call_server_up()
        print((status or "unknown id") + (" (the call server is down: the phone can't report back)"
                                         if status == "sent" and down else ""))
        return 0 if status else 1
    if command == "hangup":
        if not in_call():
            print("no phone call is up")
            return 1
        CALL_HANGUP.touch()
        return 0
    if command == "close":
        CLOSE.touch()
        return 0
    if command == "voiceprint":
        import voiceprint
        return voiceprint.main(args)
    active = subprocess.run(["systemctl", "--user", "is-active", UNIT], capture_output=True, text=True).stdout
    print(f"hands-free {'on' if active.strip() == 'active' else 'off'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
