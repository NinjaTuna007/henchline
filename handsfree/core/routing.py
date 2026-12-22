"""Who hands-free's words go to, and getting them there.

Replies go to the agent that spoke last (talkback records it). Fixed phrases
switch to another agent; there is no language model in the loop, by choice.
Delivery types into the agent's tmux pane, Konsole tab or Cursor terminal, or
into the Cursor editor's chat for an agent that lives there.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from enum import Enum
from pathlib import Path
from typing import Callable

from voice import snaps
from voice.delivery import Delivery, Refusal
from voice.launchers import HENCHLINE_LAUNCHER, read_launchers
from voice.agents import SPOKEN_TO, identity, process, started
from voice.desktop import Tab, current as desktop, cursor_bridge, cursor_titled, cursor_workspace
from voice.state import (AWAY, BY_HANDSFREE, CALL_CUT_IN, CALL_HANGUP, CALL_INTERRUPT, CALL_PINNED, CALL_RING_NOTE,
                         CALL_TOLD, CHAT_KEY, HANDSFREE_LOG, HEARD_FROM_SCRIPTS, INTRODUCED, LAST, LISTEN, SPEAKERS,
                         SPEAKER_MEMORY, STATE, Ears, Phase, Sent, Speaker, file_lock, in_call, last_speaker, log,
                         read_json, recent_speakers, record_last, renamed, set_phase, set_target)

SAY = Path(__file__).resolve().parents[2] / "talkback/scripts/say.py"
AFTER_SWITCH = 30.0  # seconds to start talking after "Now talking to …"
THINK_WINDOW = 180  # seconds after "give me a minute"
PHONE_EARS = "phone ears"  # the phone transcribed the words, not the laptop


class Heard(str, Enum):
    """How a message was heard, in its tag, so the agent can judge whether it was meant for it."""

    WOKE = "woke"  # "hey Claude" or an earbud tap
    REPLY = "reply"  # in the window right after a clip
    THINK = "think"  # after the user asked for time
    FOLLOW_ON = "follow-on"  # just after their own last message
    OVER_YOU = "over you"  # talked over a clip
    CALL = "call"  # on a phone call, where the user talks whenever they like
    PUSHED = "call, held the talk button"  # on a phone call, while holding the page's talk button
    TYPED = "call, typed"  # typed into the call page's chat, not spoken
    # From the phone off a call: tagged [phone · …], not hands-free (the user's call, 2026-11-16: a text isn't spoken
    # across the room), and answered with `handsfree text`
    SHARED = "shared"  # files or text shared to Henchline from another app
    TEXTED = "text"  # typed in Henchline's chat, or in an agent's text notification
    VOICE_NOTE = "voice message"  # recorded in Henchline off a call, transcribed here: may be misheard
    SCHEDULED = "scheduled"  # a reminder the user (or an agent) set for this time: `handsfree remind`, the phone's /later
    ARRIVAL = "arrival"  # the user just came home (welcome/welcome_home.py): a script's message, never the user's

    def tagged(self, sender: str) -> str:
        """Words a script or an agent sent, not the user: a reminder says who set it ("[henchline · scheduled · from
        claude in henchline]", a script's: no name); an arrival is always the welcome script's own."""
        if not self.by_script:  # any other tag says the user's own voice or phone
            raise ValueError(f"words a script or an agent sent can't be tagged as heard {self.value!r}")
        name = re.sub(r"[\[\]\s]+", " ", sender).strip()
        return f"[henchline · {self.value} · from {name}]" if name and self is Heard.SCHEDULED else self.tag

    @property
    def by_script(self) -> bool:
        return self.value in HEARD_FROM_SCRIPTS

    @property
    def tag(self) -> str:
        if self.by_script:
            return f"[henchline · {self.value}]"
        source = "phone" if self in (Heard.SHARED, Heard.TEXTED, Heard.VOICE_NOTE) else "hands-free"
        # Away (the user's design, 2026-11-17): the agent is told, and chooses a text over talking
        # (not on a call: there the user hears and talks)
        return f"[{source} · {self.value}{' · away' if AWAY.exists() and not in_call() else ''}]"


NAMES = "|".join(SPOKEN_TO)
AGENT = rf"({NAMES})"
WHERE = r"(?:\s+(?:in|from|on)\s+(?:the\s+)?(.+?))?"
SWITCH = re.compile(
    rf"^\W*(?:(?:okay|ok|alright|right|so|no|actually|hey)[\s,]+)?(?:(?:hey\s+)?(?:{NAMES})[\s,]+)?"
    rf"(?:please\s+)?(?:can\s+you\s+|could\s+you\s+)?(?:please\s+)?(?:just\s+)?"
    rf"(?:switch(?:\s+me)?(?:\s+back)?|(?:hand|pass)(?:\s+(?:me|it|this))?(?:\s+(?:over|back))?|"
    rf"(?:give|send)(?:\s+(?:me|it|this))?\s+(?:over|back)|go\s+back|(?:let\s+me\s+)?talk|connect\s+me|"
    rf"put\s+me\s+through|i\s+want\s+to\s+talk|back)\s+(?:over\s+)?to\s+{AGENT}{WHERE}(?:\s+please)?\W*$", re.I)
SEND_THAT = re.compile(rf"^\W*(?:please\s+)?(?:send|forward|give)\s+(?:that|this|it)(?:\s+message)?"
                       rf"\s+to\s+{AGENT}{WHERE}\W*$", re.I)
# "…actually, scratch that, hand this to Cursor": drop what came before, then switch
DISCARD = re.compile(r".*\b(?:never\s*mind|scratch\s+that|forget\s+(?:it|that|all\s+that|what\s+i\s+(?:just\s+)?said))"
                     r"\W+(.+)$", re.I | re.S)
# A short lead-in sentence before the request: a long message that merely ends that way is a message
LAST_SENTENCE = re.compile(r"^(.*[.!?])\s+([^.!?]+[.!?]?)\s*$", re.S)
LEAD_IN_WORDS = 8
CLAUSE = re.compile(r"^(.*[.,;!?])\s+([^.,;!?]+[.!?]?)\s*$", re.S)  # a lead-in, then the last clause
WHO = re.compile(r"^\W*who\s+(?:am\s+i|are\s+you)\s+(?:talking\s+to|speaking\s+to)?\W*$"
                 r"|^\W*who\s+is\s+(?:this|listening)\W*$", re.I)
THINK = re.compile(r"\b(give me a (minute|moment|second|sec)|let me think|hold on|hang on"
                   r"|one (sec|second|moment)|let me (get|come) back)\b", re.I)
JUST_TIME = 12  # words: "hold on, let me think about that" asks for time and says nothing else
CANCEL = re.compile(r"^\W*(never ?mind|cancel( that)?|scratch that)\W*$", re.I)
OFF = re.compile(r"\b(hands[- ]?free (mode )?off|stop hands[- ]?free|turn off hands[- ]?free)\b", re.I)
# On a phone call only: the whole turn is the request, so "how do I hang up?" is still a message
HANGUP = re.compile(r"^\W*(okay\W+|ok\W+|alright\W+)?(please\W+)?(hang up|end (the|this) call)(\s+(now|please))?\W*$",
                    re.I)
# One word is a real answer ("yes", "go", "stop"); only bare fillers are noise
FILLER = re.compile(r"\W*(um+|uh+|hmm+|mm+|ah+|oh|eh)\W*", re.I)


class Meaning(str, Enum):
    """What a transcribed turn asks for, before any agent sees it."""

    TIME = "time"  # only "give me a minute"
    ROUTING = "routing"  # who am I talking to, switch, send that
    OFF = "off"
    HANGUP = "hang up"  # end the phone call
    CANCEL = "cancel"
    NOTHING = "nothing"  # empty or a bare filler
    MESSAGE = "message"


def meaning(text: str) -> Meaning:
    if THINK.search(text) and len(text.split()) <= JUST_TIME:
        return Meaning.TIME
    if WHO.match(text) or switch_request(text):
        return Meaning.ROUTING
    if OFF.search(text):
        return Meaning.OFF
    if hangup_request(text) and in_call():
        return Meaning.HANGUP
    if CANCEL.match(text):
        return Meaning.CANCEL
    if not text.strip() or FILLER.fullmatch(text):
        return Meaning.NOTHING
    return Meaning.MESSAGE


def say(text: str, voice: str = "") -> subprocess.Popen:
    """A hands-free notice, in its own voice (or `voice`, a Kokoro voice name); it never takes the user's replies.
    The process ends once the notice is in talkback's queue (the worker renders it), so waiting for it means it
    will be said."""
    return subprocess.Popen([str(SAY), "--agent", BY_HANDSFREE, "--session", BY_HANDSFREE,
                             *(["--voice", voice] if voice else []), text],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def squash(words: str) -> str:
    return re.sub(r"[^a-z0-9]", "", words.lower())


AGENT_IN = re.compile(r"\s+in\s+")  # "AGENT in WORKSPACE", as `remind --to` and welcome's home_chat name an agent


def find_by_name(name: str, exact: bool = False) -> Speaker | None:
    """`find` for an agent named "AGENT [in WORKSPACE]" ("claude in home")."""
    parts = AGENT_IN.split(name.strip(), maxsplit=1)
    return find(parts[0].strip(), parts[1].strip() if len(parts) > 1 else None, exact)


def find(agent: str, where: str | None = None, exact: bool = False) -> Speaker | None:
    """The most recent agent of that kind to speak, in that workspace if named; one still running first (agents are
    remembered for weeks, and an old one long gone mustn't win over the one open now). The workspace matches loosely
    ("pc diagnostics" finds pc_diagnostics-2), or with exact only as a whole ("home" is not henchline-home)."""
    def matches(folder: str) -> bool:
        if exact:
            return squash(where) == squash(folder)
        return squash(where) in squash(folder) or squash(folder) in squash(where)
    found = [s for s in recent_speakers() if s.agent == agent.lower() and (not where or matches(s.where))]
    running = [s for s in found if reachable(s)]
    return max(running or found, key=lambda s: s.at) if found else None


def discover(agent: str, where: str | None, tabs: list | None = None, windows: list | None = None) -> list[Speaker]:
    """An agent the user asks for that hasn't spoken through talkback yet, found running (the user's idea,
    2026-11-16): in a terminal tab whose foreground program is that agent, or for Cursor its editor window, by
    its workspace's name. route() registers it when it is the only one (several are not guessed between)."""
    agent = agent.lower()
    found = []
    for tab, pid in (desktop().terminals.agent_tabs() if tabs is None else tabs):
        p = process(pid)
        if not p or p.agent != agent:
            continue
        try:
            folder = p.folder
        except OSError:
            continue
        if where and not (squash(where) in squash(folder.name) or squash(folder.name) in squash(where)):
            continue
        from voice import resume
        try:
            marks = resume.marked(Path(f"/proc/{pid}/environ").read_bytes())
        except OSError:
            marks = {}
        session = ""
        if agent == "claude":
            # Claude's live record follows --continue, --resume and /resume. Its environment may carry no id (or
            # the id Claude started with), which left a real chat known only by its folder and therefore unable to
            # be reached in a Cursor terminal.
            session = resume.claude_record(pid) or marks.get(resume.MARK["claude"], "")
        _, key = identity(agent, session or str(folder))
        # A launcher's chat says so in its environment (voice/launchers.py): then it is resumed only through it
        found.append(Speaker(key, agent, "home" if folder == Path.home() else folder.name, tab, pid=pid,
                             born=started(pid), launcher=marks.get(HENCHLINE_LAUNCHER, "")))
    if agent == "cursor":  # the editor: its window title names its workspace
        for window in (desktop().windows("cursor") if windows is None else windows):
            name = cursor_workspace(window.title)
            if name and (not where or squash(where) in squash(name) or squash(name) in squash(where)):
                found.append(Speaker(identity("cursor", f"/{name}")[1], "cursor", name))
                if where:
                    break
    return found


def discover_all() -> int:
    """Every agent running that the crew doesn't know yet, found and registered (Henchline's pull-to-refresh):
    how many were new. A known chat discovered in one terminal is rebound to that terminal; one already known in
    that tab (or that Cursor window) isn't added again."""
    known = [s for s in (Speaker.load(p) for p in SPEAKERS.glob("*.json")) if s]  # every record, not just recent
    tabs, windows = desktop().terminals.agent_tabs(), desktop().windows("cursor")  # the desktop looked at once
    new, rebound = 0, 0
    for agent in SPOKEN_TO:
        running = discover(agent, None, tabs, windows)
        copies = {s.session: sum(other.session == s.session for other in running) for s in running}
        for found in running:
            exact = next((k for k in known if k.agent == found.agent and k.session == found.session), None)
            if exact is not None:
                # A chat open twice goes to the copy started last, whichever copy was enumerated first: the user
                # works in the one they opened last. One live copy is authoritative, including after Cursor
                # restored its shell.
                if copies[found.session] > 1:
                    before = (exact.tab, exact.pid)
                    exact.follow_newest()
                    moved = (exact.tab, exact.pid) != before  # the other copies find it followed already
                    # As for one copy: a launcher's mark from any copy is kept, and a quiet chat comes back to the
                    # phone's list
                    marked = bool(found.launcher) and not exact.launcher
                    stale = time.time() - exact.at >= SPEAKER_MEMORY
                    if marked or stale:
                        if stale:
                            exact.at = found.at
                        exact.launcher = exact.launcher or found.launcher
                        exact.save(SPEAKERS / f"{exact.session}.json")
                    rebound += moved or marked or stale
                    continue
                if found.tab:
                    changed = ((exact.where, exact.tab, exact.pid, exact.born)
                               != (found.where, found.tab, found.pid, found.born))
                    marked = bool(found.launcher) and not exact.launcher  # once a launcher's, always: never cleared
                    stale = time.time() - exact.at >= SPEAKER_MEMORY
                    if changed or marked or stale:
                        exact.where, exact.tab = found.where, found.tab
                        exact.at, exact.pid, exact.born = found.at, found.pid, found.born
                        exact.launcher = exact.launcher or found.launcher
                        exact.save(SPEAKERS / f"{exact.session}.json")
                        rebound += 1
                continue

            def same(k: Speaker) -> bool:
                if k.agent != found.agent:
                    return False
                # A live terminal's real chat id is not an older chat in the same folder. Folder matching remains
                # the fallback only when discovery itself could not identify the live chat. It is also not a
                # folder placeholder already in that tab: save the real chat, then fold the placeholder into it.
                if found.tab and CHAT_KEY.search(found.session):
                    return False
                if found.tab and k.tab:
                    return k.tab == found.tab
                return k.where == found.where  # a record without its tab: the same folder is the same agent
            if any(same(k) for k in known):
                continue
            found.save(SPEAKERS / f"{found.session}.json")
            known.append(found)
            new += 1
    folded = fold_placeholders(known)
    notes = []
    if new:
        notes.append(f"found {new} agent(s) running, not yet heard: registered")
    if rebound:
        notes.append(f"reattached {rebound} known agent(s) to their live terminal")
    if folded:
        notes.append(f"{folded} folder placeholder(s) folded into the real chat")
    if notes:
        log(HANDSFREE_LOG, "; ".join(notes))
    return new


def fold_placeholders(known: list | None = None) -> int:
    """A folder placeholder and the real chat in the same tab are one agent. The placeholder goes, and the phone
    follows the real chat. Discover often cannot read the session id (the process hides its environment), so it
    records the folder, and the real id is saved later without removing that record."""
    if known is None:
        known = [s for s in (Speaker.load(p) for p in SPEAKERS.glob("*.json")) if s]
    folded = 0
    for real in known:
        if not real.tab or not CHAT_KEY.search(real.session):
            continue
        for other in list(known):
            if other.agent != real.agent or other.session == real.session or not other.tab:
                continue
            if other.tab == real.tab and other.where == real.where and not CHAT_KEY.search(other.session):
                (SPEAKERS / f"{other.session}.json").unlink(missing_ok=True)
                renamed(other.session, real.session)
                known.remove(other)
                folded += 1
    return folded


def switch_to(speaker: Speaker) -> None:
    """Replies go to this agent now, with time to start talking."""
    speaker.save(LAST)
    if in_call():  # the user's pick, kept for the call (Speaker.remember)
        CALL_PINNED.write_text(speaker.session)
    LISTEN.write_text(str(time.time() + AFTER_SWITCH))
    log(HANDSFREE_LOG, f"switched to {speaker.agent} in {speaker.where or '?'}")


def hangup_request(text: str) -> bool:
    """The turn asks to end the call: all of it, or its last clause after a short lead-in ("I'm in, hang up").
    The lead-in is everything before that clause, at most LEAD_IN_WORDS words, an agent's name included."""
    if HANGUP.match(text):
        return True
    last = CLAUSE.match(text)
    return bool(last) and len(last.group(1).split()) <= LEAD_IN_WORDS and bool(HANGUP.match(last.group(2)))


def switch_request(text: str) -> tuple[str, str | None, bool] | None:
    """(agent, workspace, forward the last message?) if the words ask for a switch."""
    match = SWITCH.match(text) or SEND_THAT.match(text)
    if not match and (tail := DISCARD.match(text)):
        match = SWITCH.match(tail.group(1))
    if not match and (last := LAST_SENTENCE.match(text)) and len(last.group(1).split()) <= LEAD_IN_WORDS:
        match = SWITCH.match(last.group(2))  # "Yeah, I'm talking to you now. Please switch me to Cursor."
    if not match:
        return None
    return match.group(1).lower(), match.group(2), bool(SEND_THAT.match(text))


def route(text: str, last_message: tuple[str, Heard] | None) -> bool:
    """Who am I talking to, switch, send that; True when something was sent along."""
    if WHO.match(text):
        current = last_speaker()
        say(f"You're talking to {current.spoken()}." if current else "Nobody yet: no agent has spoken.")
        return False
    agent, where, forward = switch_request(text)
    target = find(agent, where)
    if target is None:  # not heard yet: running, though? Found, registered, switched to (2026-11-16)
        running = discover(agent, where)
        if len(running) > 1:
            say(f"I see {len(running)} of {agent.capitalize()}{' in ' + where if where else ''}, so I won't guess. "
                "Say the folder, or talk to the one you want from its tab once.")
            return False
        if running and forward and not where:
            # Found by itself, no folder named: say which first, before your words go there
            say(f"I found {running[0].spoken()}. Say send that to {running[0].agent} in {running[0].where} to send it.")
            return False
        if running:
            target = running[0]
            target.save(SPEAKERS / f"{target.session}.json")
            log(HANDSFREE_LOG, f"found {target.agent} in {target.where or '?'} running, not yet heard: registered")
    if target is None:
        log(HANDSFREE_LOG, f"heard: route to {agent}, none found")
        say(f"I can't find {agent.capitalize()}{' in ' + where if where else ''} running.")
        return False
    if not reachable(target):
        current = last_speaker()
        log(HANDSFREE_LOG, f"heard: route to {target.agent} in {target.where or '?'}, not running any more")
        say(f"{target.spoken()} isn't running any more, so I can't switch you there. "
            + (f"You're still talking to {current.spoken()}." if current else ""))
        return False
    switch_to(target)
    if not forward:
        say(f"Now talking to {target.spoken()}.")
    elif not last_message:
        say(f"Now talking to {target.spoken()}, but there's nothing to send yet.")
    elif deliver(*last_message):
        say(f"Sent to {target.spoken()}.")
        return True
    return False


_tabs: tuple[float, list] = (0.0, [])  # every agent tab with its program's pid, asked again after a moment


def open_editor(speaker: Speaker) -> bool:
    """A Cursor editor chat whose window isn't open: open that project, then the chat. False when it still isn't."""
    if not speaker.in_editor or cursor_window(speaker.where):
        return bool(speaker.in_editor and cursor_window(speaker.where))
    chat = cursor_bridge.chat_of(speaker.session)
    found = next((c for c in cursor_bridge.all_chats() if c["chat"] == chat), None) if chat else None
    if not found:
        return False
    log(HANDSFREE_LOG, f"opening Cursor for {speaker.where} so {chat[:8]} can be reached")
    return cursor_bridge.open_anywhere(chat, found["folder"]) and bool(cursor_window(speaker.where))


_RESUMING = STATE / "resuming"  # one file per chat id, shared by the call server and hands-free


def _load(handle) -> dict:
    handle.seek(0)
    try:
        data = json.loads(handle.read() or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _booted() -> float:
    """When this machine last started, from the kernel; 0 when that can't be read."""
    try:
        line = next(l for l in Path("/proc/stat").read_text().splitlines() if l.startswith("btime "))
        return float(line.split()[1])
    except (OSError, StopIteration, ValueError, IndexError):
        return 0.0


def _written(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _from_this_boot(path: Path) -> bool:
    """A reservation from before the last boot: its pid may now be some other process."""
    return _written(path) >= _booted()


def _pane_of_this_server(path: Path) -> bool:
    """A pane recorded before the running tmux server started names a pane of an earlier server, and that id may
    now be another chat's pane. A pane is recorded only once its server runs, so a current one is never older.
    No server, or tmux not answering: the pane check itself says gone or unknown."""
    from voice.desktop import tmux
    started = tmux.server_started()
    return not started or _written(path) >= started


def _pane_open(tab: Tab) -> bool | None:
    """True when the pane exists, False when it is gone, None when tmux could not be asked. None stays blocked."""
    from voice.desktop import tmux
    if not tab or tab.owner != tmux.OWNER:
        return False
    return tmux.pane_there(tab)


def _reserved_tab(chat: str) -> Tab | None:
    """The pane a resume already recorded, if it named one."""
    path = _RESUMING / chat
    try:
        data = json.loads(path.read_text() or "{}")
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not _pane_of_this_server(path):
        return None
    owner, address = str(data.get("owner") or ""), str(data.get("address") or "")
    return Tab(owner, address) if owner and address else None


def _claim(chat: str) -> tuple[str, str]:
    """Take the shared resume, or ("still starting", ""). The token is this attempt. A live holder blocks, including
    this process, until that attempt records the pane as up or clears its own token. A pane that still exists blocks
    too, even while the agent is not yet the foreground."""
    path = _RESUMING / chat
    _RESUMING.mkdir(parents=True, exist_ok=True)
    if not path.exists():  # create only: touching an old reservation would make it look new, and its age matters
        path.touch()
    with file_lock(path, "r+") as handle:
        data = _load(handle)
        owner, address = str(data.get("owner") or ""), str(data.get("address") or "")
        tab = Tab(owner, address) if owner and address else Tab()
        try:
            holder = int(data.get("pid") or 0)
        except (TypeError, ValueError):
            holder = 0
        holder_alive = bool(holder) and _from_this_boot(path) and Path(f"/proc/{holder}").exists()
        waiting = data.get("phase") != "up"
        pane = _pane_open(tab) if tab and _pane_of_this_server(path) else False
        if pane is not False or (waiting and holder_alive):
            return "That chat is still starting.", ""
        token = f"{os.getpid()}-{time.time_ns()}"
        handle.seek(0)
        handle.truncate()
        json.dump({"pid": os.getpid(), "token": token, "phase": "wait", "owner": "", "address": ""}, handle)
        handle.flush()
    return "", token


def _write_reservation(chat: str, tab: Tab, token: str, phase: str = "wait") -> None:
    path = _RESUMING / chat
    if not path.exists():
        return
    with file_lock(path, "r+") as handle:
        data = _load(handle)
        if data.get("token") != token:
            return
        handle.seek(0)
        handle.truncate()
        json.dump({"pid": os.getpid(), "token": token, "phase": phase,
                   "owner": tab.owner, "address": tab.address}, handle)
        handle.flush()


def _clear_reservation(chat: str, token: str = "", *, force: bool = False) -> None:
    """Drop the resume. A token only drops its own attempt: a later claim must not be erased by the earlier call.
    force: the chat is running, so whatever attempt is recorded is done."""
    path = _RESUMING / chat
    if not path.exists():
        return
    with file_lock(path, "r+") as handle:
        if not force and _load(handle).get("token") != token:
            return
        handle.seek(0)
        handle.truncate()
        handle.flush()


def place(speaker: Speaker) -> str:
    """Point the speaker at the process that is its chat id. "" when that process is there (started in tmux if it
    wasn't). A note when the id is known but can't be reached. A folder placeholder, which has no id, is left on
    its saved tab."""
    from voice import resume
    from voice.desktop import tmux
    chat = resume.chat_id(speaker.session)
    # The copy started last is the one the user works in, while an older copy of the chat may still run elsewhere
    pinned = (speaker.tab, speaker.pid)
    running = speaker.follow_newest()
    if running and (speaker.tab, speaker.pid) != pinned:
        _clear_reservation(chat, force=True)  # the chat is running: a leftover resume must not block the next one
    if speaker.tab and speaker.process_runs() and desktop().terminals.agent_pid(speaker.tab) == speaker.pid:
        return ""  # already the process we pinned for this id
    if speaker.in_editor:
        if cursor_window(speaker.where) or open_editor(speaker):
            return ""
        return "That Cursor chat isn't open, and its window didn't start."
    if not chat:
        return ""
    if running:  # a copy runs, and none in a terminal: starting another would run the chat twice
        return "That chat is running, but not in a terminal I can type into."
    folder = resume.folder_of(speaker.agent, chat)
    if folder is None:
        return "That chat isn't running, and I don't know which folder to start it in."
    from voice.permissions import resume_refusal
    refused = resume_refusal(speaker.agent, chat)
    if refused:
        return refused  # reopened, it would run with more than it had
    launcher = None
    if speaker.launcher:
        # A launcher's chat comes back only through that launcher: the agent's own program could reopen a local
        # chat on the cloud. Read again now: the file may have changed or gone since the chat started
        launcher = next((one for one in read_launchers()[0]
                         if one.name == speaker.launcher and one.agent == speaker.agent), None)
        if launcher is None:
            return (f"That chat ran on {speaker.launcher}, which isn't a launcher for {speaker.agent.capitalize()} "
                    "any more, so I didn't reopen it: resume it by hand.")
    note, token = _claim(chat)
    if note:
        held = _reserved_tab(chat)
        if held and _pane_open(held) is True:
            speaker.tab = held
            if not speaker.pin():
                speaker.pid, speaker.born = 0, 0
            speaker.save(SPEAKERS / f"{speaker.session}.json")
            return ""  # type into the pane already reserved, instead of starting another
        return note
    published = False
    try:
        tab = tmux.resume(speaker.agent, folder, chat, launcher)
        if not tab:
            return "That chat isn't running, and it didn't start in tmux."
        _write_reservation(chat, tab, token)
        published = True
        previous = (speaker.tab, speaker.pid, speaker.born)
        speaker.tab = tab  # pin() looks at this tab; put the old one back if the process never appears
        speaker.pid, speaker.born = 0, 0  # the chat isn't the saved process (it wasn't found): pin() takes the new one
        pinned = False
        until = time.monotonic() + 12
        while time.monotonic() < until:
            if speaker.pin():  # pin() is true only the time the process is first noted
                pinned = True
                break
            time.sleep(0.3)
        if not pinned:
            speaker.tab, speaker.pid, speaker.born = previous
            if _pane_open(tab) is False:
                _clear_reservation(chat, token)
            else:
                _write_reservation(chat, tab, token, "up")  # still there, or tmux could not be asked
            log(HANDSFREE_LOG, f"{speaker.agent} {chat[:8]} did not come up in tmux {tab.address}")
            return "That chat didn't come up in tmux."
        _write_reservation(chat, tab, token, "up")  # saved below: the other service adopts this pid instead of starting one
        speaker.save(SPEAKERS / f"{speaker.session}.json")
        log(HANDSFREE_LOG, f"started {speaker.agent} {chat[:8]} in tmux {tab.address}")
        say(f"{speaker.spoken()} wasn't running. I started that chat.")
        return ""
    finally:
        if token and not published:
            _clear_reservation(chat, token)


def reachable(speaker: Speaker) -> bool:
    """Is that agent still running where its words would be typed: its terminal tab, or its Cursor window? In a tab,
    the same kind of agent in the same folder: agents are remembered for weeks, and a tab id can be reused (tmux
    numbers panes from 0 again after a restart) by another agent, which must not get this one's messages.
    A Claude chat is first followed to its newest copy in a terminal (Speaker.follow_newest), and that record saved."""
    global _tabs
    if speaker.agent == "claude":
        # The chat may have been opened again in another terminal, or its own tab closed while another copy runs.
        # Claude's own records make this cheap enough for every listing; other agents are followed in place()
        speaker.follow_newest()
    if speaker.tab:
        if not desktop().terminals.agent_running(speaker.tab):
            return False
        if time.monotonic() - _tabs[0] > 2:
            _tabs = (time.monotonic(), desktop().terminals.agent_tabs())
        pid = next((pid for tab, pid in _tabs[1] if tab == speaker.tab), 0)
        if speaker.pid:  # its own process, known: there exactly while that one runs in its tab
            return pid == speaker.pid and speaker.process_runs()
        running = process(pid) if pid else None
        if not running or running.agent != speaker.agent:
            return False
        try:
            folder = running.folder
        except OSError:
            return False
        return not speaker.where or speaker.where == ("home" if folder == Path.home() else folder.name)
    return speaker.in_editor and bool(cursor_window(speaker.where))


def cursor_window(where: str) -> str:
    """The Cursor editor window for a workspace, by its title (cursor_titled knows how Cursor ends one)."""
    for window in desktop().windows("cursor"):
        if cursor_titled(window.title, where):
            return window.id
    return ""


def type_into_cursor(wid: str, message: str) -> bool:
    """Bring the window forward, focus its agent chat, paste, Enter.

    ctrl+alt+shift+F12 runs composer.focusComposer (a user keybinding that
    install.sh agents adds). Run in a child process: Xlib from the listening
    thread, beside the Qt tray thread, crashed hands-free (SIGSEGV).
    """
    if desktop().paste_into(wid, message, ("ctrl", "alt", "shift", "f12"), ("ctrl", "v"), ("return",)):
        return True
    log(HANDSFREE_LOG, f"Cursor's window did not stay in front (focus: {desktop().focused().app.strip()})")
    return False


SNIPPET = Path(__file__).resolve().parents[2] / "agents/AGENTS-snippet.md"
PHONE = (Heard.TEXTED, Heard.VOICE_NOTE, Heard.SHARED)
INTRO = ("(Henchline, said once: I'm writing from my phone and can't see this screen. Answer [phone …] messages with "
         '`handsfree text "…"` (short; detail can stay here). `handsfree ring "why"` calls me when you need me, '
         f"`handsfree send FILE` sends me a file. How it all works: {SNIPPET}) ")


def introduce(speaker: Speaker | None, heard: Heard) -> str:
    """The first phone message an agent session gets says how to answer it (the user's idea, 2026-11-16: a Cursor
    CLI started from the phone answered only in its terminal, not knowing the phone can't see it)."""
    if speaker is None or heard not in PHONE or not speaker.session or "/" in speaker.session \
            or (INTRODUCED / speaker.session).exists():
        return ""
    return INTRO


CALL_NOTE = ("(Henchline, once per call: we're on a phone call, so stay responsive. Say out loud at once that you've "
             "got it and what you'll do, then do it, and while you work tell me in a sentence what you're up to "
             "every minute or so, until it's done. Run anything longer than half a minute in the background, so my next words "
             "reach you at once. If I say not to talk, stay quiet; if I hang up, carry on and text "
             "me or ring me back when it's done.) ")
CALLED = (Heard.CALL, Heard.PUSHED, Heard.TYPED)


def on_a_call(speaker: Speaker | None, heard: Heard) -> str:
    """The first words an agent gets in a call carry how to be on a call (the user's wish, 2026-11-16: acknowledge,
    say what you'll do, then keep them posted), once per call: the call server empties CALL_TOLD as a call starts."""
    if speaker is None or heard not in CALLED or not speaker.session or "/" in speaker.session \
            or not in_call() or (CALL_TOLD / speaker.session).exists():
        return ""
    return CALL_NOTE


def told_on_call(speaker: Speaker, heard: Heard) -> None:
    if heard in CALLED and speaker.session and "/" not in speaker.session and in_call():
        CALL_TOLD.mkdir(parents=True, exist_ok=True)
        (CALL_TOLD / speaker.session).touch()


def introduced(speaker: Speaker, heard: Heard) -> None:
    """Marked once delivered: a file per session, so the call server and hands-free never write over each other."""
    if heard in PHONE and speaker.session and "/" not in speaker.session:
        INTRODUCED.mkdir(parents=True, exist_ok=True)
        (INTRODUCED / speaker.session).touch()


def refuse(refusal: Refusal, words: str, quiet: bool = False) -> Delivery:
    """A delivery that can't happen: said out loud, and returned with its reason for the phone too (it said only
    "the laptop says why", out of the user's earshot, 2026-11-16). quiet: a scheduled message or a report, whose
    failure is logged and retried, never said in the room."""
    # The user away (the phone shows why): never said aloud either
    if not quiet and not (AWAY.exists() and not in_call()):
        say(words)
    return Delivery.refused(refusal, words)


_interrupted: dict[str, float] = {}  # tab → when "send now" last interrupted its agent
INTERRUPT_FOR = 20.0  # seconds a held send on the call covers the turn being spoken


def arm_interrupt() -> None:
    """The call's send button was held with nothing typed: stop the agent now, and the next spoken turn cuts in
    instead of waiting in its queue. At a permission prompt its Escape answers "no": that is the stop asked for."""
    CALL_INTERRUPT.parent.mkdir(parents=True, exist_ok=True)
    CALL_INTERRUPT.write_text(str(time.time()))
    speaker = last_speaker()
    tab = speaker.tab if speaker and not speaker.in_editor else None
    if tab and time.time() - _interrupted.get(tab.address, 0.0) > 2 and desktop().terminals.interrupt(tab):
        _interrupted[tab.address] = time.time()
        log(HANDSFREE_LOG, f"send now: interrupted {speaker.agent} {tab.address} from the call")


def interrupt_waiting() -> bool:
    """A held send on this call is still waiting for the turn it belongs to."""
    try:
        return time.time() - float(CALL_INTERRUPT.read_text()) < INTERRUPT_FOR
    except (OSError, ValueError):
        return False


def clear_interrupt() -> None:
    CALL_INTERRUPT.unlink(missing_ok=True)


def cuts_in(speaker: Speaker | None) -> bool:
    """A spoken turn on a call cuts into the agent's work. Chosen on the phone when the file says so; otherwise
    Cursor and a Grok chat in a tab do (they park words until they finish) and Claude and Codex wait."""
    try:
        choice = CALL_CUT_IN.read_text().strip()
    except OSError:
        choice = ""
    if choice == "1":
        return True
    if choice == "0":
        return False
    who = speaker or last_speaker()
    return bool(who and (who.agent == "cursor" or who.in_cli_screen))


def is_command(text: str, speaker: Speaker | None) -> bool:
    """A slash command that agent has (a built-in, or its user's or project's command or skill): typed exactly,
    since an agent runs a line as a command only when it starts with "/". Not any line that starts with a path
    ("/tmp is full" is words: typed bare, Claude would refuse it as an unknown command and drop it)."""
    found = re.fullmatch(r"/([A-Za-z0-9_.:-]+)(?:\s.*)?", text.strip(), re.S)
    if not found or speaker is None:
        return False
    project = None
    if speaker.pid:
        try:
            project = Path(f"/proc/{speaker.pid}/cwd").resolve()
        except OSError:
            project = None
    from voice import commands
    return found.group(1) in {c["name"] for c in commands.listed(speaker.agent, project) if c["kind"] != "phone"}


def deliver(text: str, heard: Heard, to: Speaker | None = None, urgent: bool = False,
            sender: str | None = None, ear: Ears = Ears.LAPTOP, said_at: float | None = None) -> Delivery:
    """`deliver_words`, with the photos the user took on the call screen since the last turn going along with these
    words (a spoken or typed turn on a call; a command, a text or a share carries none). Put back if not delivered.
    ear: Ears.PHONE when the phone, not the laptop, transcribed the words; said_at: when a turn the phone kept
    through a dropped line was said (both said in their tag)."""
    from voice import chains
    # A child's report is not the user's turn: no call photos, and it does not move the pinned call.
    if chains.is_report(text) or sender is not None:
        return deliver_words(text, heard, to, urgent, sender=sender)
    speaker = to or last_speaker()
    # A late turn (said_at) was said long before this call's photos and ring note: they wait for a turn of now
    if not in_call() or heard in PHONE or heard is Heard.SCHEDULED or speaker is None or said_at is not None \
            or is_command(text, speaker):
        return deliver_words(text, heard, to, urgent, ear=ear, said_at=said_at)
    photos = snaps.take(speaker.session)
    claimed = claim_ring_note()  # this turn's alone: two turns delivered at once can't both carry it
    delivered: Delivery | None = None
    try:
        delivered = deliver_words(text, heard, to, urgent, snaps.words(photos), before=ring_note(claimed), ear=ear,
                                  said_at=said_at)
    finally:
        if photos and not delivered:
            snaps.put_back(photos)
        if claimed:  # told once; back for the next turn if this one didn't arrive
            if delivered:
                claimed.unlink(missing_ok=True)
            else:
                claimed.rename(CALL_RING_NOTE)
    return delivered


def claim_ring_note() -> Path | None:
    """The ring's reason taken for one turn: renamed to this process's own name (atomic, so only one turn gets it).
    None when there is none, or another turn took it first."""
    mine = CALL_RING_NOTE.with_name(f"{CALL_RING_NOTE.name}.{os.getpid()}.{threading.get_ident()}")
    try:
        CALL_RING_NOTE.rename(mine)
    except OSError:
        return None
    return mine


def ring_note(claimed: Path | None) -> str:
    """Why the phone rang, when no agent rang it (a script's reminder; the call server keeps it as the call is
    answered): the agent the user talks to learns it with their first turn, before their words."""
    if claimed is None:
        return ""
    why = str(read_json(claimed).get("why") or "")
    return (f'(This call began as a ring from a reminder: "{why}") ' if why
            else "(This call began as a ring from a reminder, with no reason given.) ")


def with_ears(tag: str, heard: Heard, ear: Ears, said_at: float | None = None) -> str:
    """A spoken call turn's tag, saying the phone's ears heard it (only such a turn: a text is the phone's anyway),
    and when, if it was said a while ago."""
    more = [PHONE_EARS] if ear == Ears.PHONE and heard in ON_THE_CALL else []
    if said_at:
        more.append(f"late, said {time.strftime('%H:%M', time.localtime(said_at))}")
    return f"{tag[:-1]} · {' · '.join(more)}]" if more else tag


_unrecorded: set[int] = set()  # Claude processes logged once as having no record of their own


def claude_pid(speaker: Speaker, tab: Tab) -> int:
    """The Claude process behind a speaker: its own while it lives (deliver_words has checked it is the tab's),
    else the agent in that tab now. 0: none."""
    return speaker.pid if speaker.process_runs() else desktop().terminals.agent_pid(tab)


def claude_question(speaker: Speaker, tab: Tab) -> str:
    """What this Claude waits on the user to answer on its screen, said for the user ("Claude is asking your
    permission on its screen (Run tests)"), by its own record (resume.claude_waiting). Empty when it waits on
    nothing, or it isn't a Claude. Without a record it is typed to as before; that is logged once per process, so a
    changed record format shows in the log."""
    if speaker.agent != "claude":
        return ""
    from voice import pickup, resume
    pid = claude_pid(speaker, tab)
    if not pid:
        return ""
    record = resume.claude_session(pid)
    if record is None and pid not in _unrecorded:
        _unrecorded.add(pid)
        log(HANDSFREE_LOG, f"claude {pid} has no record of its own in ~/.claude/sessions: can't tell if it is asking")
    waiting = resume.claude_waiting(pid, record) if record else ""
    if not waiting:
        return ""
    if waiting != "permission prompt":
        return "Claude is waiting for your answer to a question on its screen"
    chat = str(record.get("sessionId") or "")
    tool = pickup.claude_last_tool(chat) if chat else ""
    return f"Claude is asking your permission on its screen{f' ({tool})' if tool else ''}"


def claude_asking(speaker: Speaker, tab: Tab) -> str:
    """Why nothing may be typed to this Claude now (claude_question), as a refusal for the user. Empty when it
    asks nothing."""
    question = claude_question(speaker, tab)
    return (f"{question}, so I didn't type that: the Enter would answer it. Answer it on the laptop first, then send "
            "it again.") if question else ""


HOLD_FOR = 600.0  # seconds held words wait for the agent's question to be answered before they are dropped
HOLD_EVERY = 1.0  # seconds between looks at a held agent's record
HOLD_TRIES = 3  # failed looks at one held item (an exception) before it is dropped


class Held:
    """The user's words for a Claude that was asking on its screen: deliver_words' arguments, tried again. Kept
    in this process's memory only: a restart of its service loses them (they were told "for up to 10 minutes"),
    and words held in the call server don't wait behind hands-free words held in the hands-free service."""

    def __init__(self, speaker: Speaker, at: float, words: dict) -> None:
        self.speaker, self.at, self.words, self.failures, self.sent = speaker, at, words, 0, False


_held: list[Held] = []
_held_lock = threading.Lock()
_holder: threading.Thread | None = None


def held(item: Held) -> None:
    """Kept until its Claude is answered (then typed, in the order said), gone, or HOLD_FOR passes (dropped and
    the user told). One thread per process watches them while any are held."""
    global _holder
    with _held_lock:
        if not _held and _holder is None and not _farewell:
            import atexit
            atexit.register(_drop_all)  # a service stopping cleanly tells the user what it was still holding
            _farewell.append(True)
        _held.append(item)
        if _holder is None:
            _holder = threading.Thread(target=_hold, name="held-words", daemon=True)
            _holder.start()


_farewell: list[bool] = []  # the exit handler is registered once


def _drop_all() -> None:
    with _held_lock:
        waiting = list(_held)
        _held.clear()
    for item in waiting:
        _dropped(item, "Henchline was stopped or restarted")


def holding(session: str) -> bool:
    """Words for that session wait in this process to go in once its question is answered."""
    with _held_lock:
        return any(item.speaker.session == session for item in _held)


def _forget(item: Held) -> None:
    with _held_lock:
        _held[:] = [other for other in _held if other is not item]  # by identity: place() updates its speaker


def _dropped(item: Held, why: str) -> None:
    """Held words given up, and the user told why: out loud (unless away), and on the phone when they came from
    it (a text, a voice message, a share, or the call)."""
    words = " ".join(str(item.words["text"]).split())
    log(HANDSFREE_LOG, f"held words for {item.speaker.session[:24]} dropped: {why}")
    note = f"I didn't send your words to Claude: {why}. They were: {words[:200]}"
    if not (AWAY.exists() and not in_call()):
        say(note)
    if item.words["heard"] in (*PHONE, *CALLED, *ON_THE_CALL):
        subprocess.Popen([sys.executable, str(Path(__file__).resolve().parents[1] / "handsfree.py"), "text",
                          "--from", "Henchline", note], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _look(item: Held) -> bool:
    """One look at a held item: True when it is finished with (typed, or dropped with the user told)."""
    speaker, tab = item.speaker, item.speaker.tab
    if not tab or not claude_pid(speaker, tab):
        _dropped(item, "it stopped running")
        return True
    if time.time() - item.at > HOLD_FOR:
        _dropped(item, f"its question wasn't answered within {HOLD_FOR // 60:.0f} minutes")
        return True
    if claude_question(speaker, tab):
        return False
    item.sent = True  # from here it may be typed: a failure after this is never tried again
    got = deliver_words(**item.words, hold=False)
    if got.refusal is Refusal.AGENT_ASKING:  # it asked again in between: still held
        return False
    if got:
        log(HANDSFREE_LOG, f"held words for {speaker.session[:24]}: typed")
    else:
        _dropped(item, f"it couldn't be typed after the answer ({got.why})")
    return True


def _hold() -> None:
    global _holder
    while True:
        time.sleep(HOLD_EVERY)
        with _held_lock:
            waiting = list(_held)
            if not waiting:
                _holder = None  # under the lock: the next held() starts another thread
                return
        stuck: set[str] = set()  # sessions whose earlier words still wait: later ones keep their place behind
        for item in waiting:
            if item.speaker.session in stuck:
                continue
            try:
                done = _look(item)
            except Exception as error:  # noqa: BLE001 - the thread must outlive one bad look, or all words strand
                item.failures += 1
                log(HANDSFREE_LOG, f"held words for {item.speaker.session[:24]}: look failed ({error!r})")
                done = item.failures >= HOLD_TRIES or item.sent
                if done:
                    try:
                        _dropped(item, "something went wrong as it was typed, so it may or may not have arrived"
                                 if item.sent else "something went wrong while it waited")
                    except Exception:  # noqa: BLE001
                        pass
            if done:
                _forget(item)
            else:
                stuck.add(item.speaker.session)


_read_out: dict[str, object] = {}  # session → the question last said out loud to the user (its statusUpdatedAt)
# Words around a spoken pick that don't change it ("the second one, please")
_FILLER = frozenset("the a an option number choice please and i ill id pick choose take go with want lets let say "
                    "ok okay um uh just".split())
_SPOKEN_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                   "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7}
_ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "last")


def _said_words(words: str) -> list[str]:
    """Words as compared for a spoken pick: lower case, letters and digits, without a tone mark's [tone: …]."""
    return re.findall(r"[a-z0-9]+", re.sub(r"\[[^\]]*\]", " ", words).lower().replace("'", ""))


def _spoken_picks(words: str, questions: list[dict]) -> list[list[int]] | None:
    """What the user's words pick, when they clearly pick, as answer_choices' picks: one question only, and the
    words name its choices (a label, "the second one", "option 2", "last") with nothing else but filler around
    them ("Green, please"). One choice for a pick-one question, one or more for a pick-several one. None
    otherwise: those words are for Claude, not an answer."""
    if len(questions) != 1:
        return None
    options = questions[0]["options"]
    labels = sorted(((_said_words(o["label"]), n) for n, o in enumerate(options, 1)), key=lambda kept: -len(kept[0]))
    said, chosen, at = _said_words(words), [], 0
    while at < len(said):
        label = next(((len(spoken), n) for spoken, n in labels if spoken and said[at:at + len(spoken)] == spoken), None)
        if label:
            chosen.append(label[1])
            at += label[0]
            continue
        word = said[at]
        if word == "last" or word in _SPOKEN_NUMBERS or word.isdigit():
            chosen.append(len(options) if word == "last" else _SPOKEN_NUMBERS.get(word) or int(word))
            # "the first one": the "one" names no choice of its own
            at += 2 if word in _ORDINALS and said[at + 1:at + 2] == ["one"] else 1
        elif word in _FILLER:
            at += 1
        else:
            return None
    picked = sorted(set(chosen))
    if not picked or any(not 1 <= n <= len(options) for n in picked):
        return None
    if not questions[0]["multiSelect"] and len(picked) != 1:
        return None
    return [picked]


def _spoken_question(questions: list[dict]) -> str:
    """Claude's questions said out loud, for a user who can't see its screen."""
    def choices(question: dict) -> str:
        labels = [f"{n}, {o['label']}" for n, o in enumerate(question["options"], 1)]
        return "; ".join(labels[:-1]) + f"; or {labels[-1]}" if len(labels) > 1 else labels[0]
    if len(questions) == 1:
        question = questions[0]["question"]
        return (f"Claude asks: {question}{'' if question.endswith(('?', '.', '!')) else '.'} "
                f"{'You can pick several of' if questions[0]['multiSelect'] else 'The choices are'} "
                f"{choices(questions[0])}. Say which; anything else you say goes to Claude to chat about it. "
                "I didn't pass on what you just said.")
    return (f"Claude asks {len(questions)} questions. "
            + " ".join(f"{q['header'] or q['question']}: {choices(q)}." for q in questions)
            + " Answer them on the phone or the laptop; anything else you say goes to Claude to chat about them. "
              "I didn't pass on what you just said.")


def _answer_by_words(speaker: Speaker, questions: list[dict], asked: object, words: dict) -> Delivery:
    """The user's words for a Claude showing its multiple-choice questions (the user's design, 2026-12-09): words
    that clearly pick answer them (_spoken_picks). Else, spoken words for questions not yet said out loud get them
    said, and are not passed on; any other words go in through "Chat about this", which ends the questions, then
    typed as a message. words: deliver_words' arguments, for that message."""
    from choices import answer_choices
    picks = _spoken_picks(words["text"], questions)
    if picks:
        why = answer_choices(speaker, picks, asked)
        if why:
            return refuse(Refusal.AGENT_ASKING, why)
        note = "Answered Claude: " + ", ".join(questions[0]["options"][n - 1]["label"] for n in picks[0]) + "."
        if not (AWAY.exists() and not in_call()):
            say(note)
        return Delivery.done(note)
    # Typed words come from someone looking at the question on the phone's card: said out loud only to a voice
    if words["heard"] not in (*PHONE, Heard.TYPED) and _read_out.get(speaker.session) != asked:
        _read_out[speaker.session] = asked
        return refuse(Refusal.AGENT_ASKING, _spoken_question(questions))
    why = answer_choices(speaker, [[len(questions[0]["options"]) + 2]], asked)
    if why:
        return refuse(Refusal.AGENT_ASKING, why)
    log(HANDSFREE_LOG, f"{speaker.session[:24]}: its question ended with Chat about this, for the user's words")
    return deliver_words(**words, hold=False)


def deliver_words(text: str, heard: Heard, to: Speaker | None = None, urgent: bool = False,
                  extra: str = "", sender: str | None = None, before: str = "", ear: Ears = Ears.LAPTOP,
                  said_at: float | None = None, hold: bool = True) -> Delivery:
    """Type the words, tagged with how they were heard, to `to`, or else to the agent that spoke last. When it
    can't, says why out loud and returns the reason, for the phone to show too. urgent: the phone's
    "send now" (held send button): the agent's work is interrupted first, so the words reach it at once instead of
    waiting in its queue (Escape in a terminal; in a Cursor chat, Enter again, which sends a queued message now).
    sender: the words are a reminder an agent (or a script, "") set, not the user: tagged with who set it and never
    typed as a slash command, so one agent can't run another's commands or pass for the user. ear: Ears.PHONE when
    the phone transcribed a turn on a call: "[hands-free · call · phone ears]" (no tone marks, names may be
    misheard). said_at: a turn the phone kept through a dropped line, delivered late: "· late, said 14:05".
    hold: the user's own words for a Claude asking on its screen wait (held) and go in once it is answered;
    False when they are that waiting itself, tried again."""
    from voice import chains
    from voice.desktop import typeable
    # No control characters from anywhere (a shared web page, a child's report, a reminder): an ESC or a carriage
    # return would act in the agent's terminal as keys. Each typing path strips them again on its own.
    text, extra, before = (typeable(text) if text else text), typeable(extra), typeable(before)
    # A report is typed as itself (it already carries its marker). A failure isn't spoken: nobody in the room asked.
    report = sender is None and bool(text) and chains.is_report(text)
    # A scheduled message is retried later by the call server; an arrival's failure is the welcome script's to log
    quiet = heard.by_script or report
    speaker = to or last_speaker()
    # A slash command ("/compact", "/rename …") is typed exactly as it is: an agent runs a line as a command only
    # when it starts with "/", so no tag, introduction or call note in front of it (none of those is then given)
    command = report or (sender is None and is_command(text, speaker))
    tag = heard.tag if sender is None else heard.tagged(sender)
    if sender is None:
        tag = with_ears(tag, heard, ear, said_at)
    message = text.strip() if command \
        else f"{tag} {introduce(speaker, heard)}{on_a_call(speaker, heard)}{before}{text}{extra}"
    if speaker is None:
        log(HANDSFREE_LOG, "nobody to send to")
        return refuse(Refusal.NOBODY, "I heard you, but no agent has spoken yet.", quiet)
    missing = place(speaker)
    if missing:
        log(HANDSFREE_LOG, f"place {speaker.session[:24]}: {missing}")
        return refuse(Refusal.NOT_PLACED, missing, quiet)
    tab = speaker.tab
    if speaker.in_editor:
        # That very chat brought to the front first, by Henchline's bridge in Cursor; without it, the window's
        # chat on screen gets the words, as before
        chat = cursor_bridge.chat_of(speaker.session)
        route = cursor_bridge.keyless_route(speaker.where) if chat else None
        if route:
            # Into that chat's own box and sent there (Cursor's accessibility bus, or its debugging port where it
            # still opens one): no keys on the desktop and no window raised, so it works with the screen locked.
            # Never then typed with keys: no second copy.
            opened = cursor_bridge.open_chat(speaker.where, chat)
            why = opened.why or ("" if opened else "the bridge couldn't open that chat")
            why = why or route.send(speaker.where, chat, message, urgent=urgent)
            log(HANDSFREE_LOG, f"sent to cursor chat {chat[:8]} in {speaker.where} ({route.ROUTE})" if not why
                else f"Cursor chat {chat[:8]} in {speaker.where}: {why}; nothing typed with keys")
            if why:
                return refuse(Refusal.CURSOR_REFUSED, f"Cursor didn't take that: {why}.", quiet)
            if not report:  # a child's report is not the user answering, and not a line in the call chat
                Sent(speaker.agent, heard.value, session=speaker.session, words=text if in_call() else "").save()
                record_last(speaker.session, text, mine=True, agent=speaker.agent)
            if not command:
                introduced(speaker, heard)
                told_on_call(speaker, heard)
            return Delivery.done()
        # Neither: that chat to the front, then keys into the raised window (needs the screen unlocked)
        if not chat:
            # A window/folder key has no composer id. Typing into the window lands in whichever chat is focused,
            # and that chat's handsfree text comes back under its own id: the question would stay in the
            # window's phone chat and the answer arrive in another.
            log(HANDSFREE_LOG, f"Cursor session {speaker.session[:48]} has no chat id: nothing typed into the window")
            return refuse(Refusal.CURSOR_NO_CHAT_ID,
                          "That phone chat is the Cursor window, not one composer chat. "
                          "Text the agent chat itself so the reply stays in the same conversation.", quiet)
        if not cursor_bridge.open_chat(speaker.where, chat, strict=True):
            # Never into whatever chat is open instead: that may be another agent's
            log(HANDSFREE_LOG, f"Cursor bridge couldn't open chat {chat[:8]} in {speaker.where}: nothing typed")
            return refuse(Refusal.CURSOR_CHAT_NOT_OPENED,
                          "I couldn't open that Cursor chat, so nothing was typed. Is its window still open?", quiet)
        wid = cursor_window(speaker.where)
        if not wid:
            log(HANDSFREE_LOG, f"no Cursor window for {speaker.where}")
            return refuse(Refusal.NO_CURSOR_WINDOW, "I heard you, but I can't find Cursor's window for that project.",
                          quiet)
        ok = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / "handsfree.py"),
                             "type-into-cursor", wid, message], timeout=20).returncode == 0
        log(HANDSFREE_LOG, f"sent to cursor window {speaker.where}" if ok else "Cursor delivery failed")
        if ok and not report:
            Sent(speaker.agent, heard.value, session=speaker.session, words=text if in_call() else "").save()
            record_last(speaker.session, text, mine=True, agent=speaker.agent)
        if ok and not command:
            introduced(speaker, heard)
            told_on_call(speaker, heard)
        if ok:
            return Delivery.done()
        if desktop().locked():
            return refuse(Refusal.SCREEN_LOCKED, "The computer's screen is locked, so I can't type into Cursor. "
                          "Agents in a terminal still get your words.", quiet)
        return refuse(Refusal.NOT_RAISED, "I couldn't bring Cursor's window to the front, so I didn't type that "
                      "anywhere. Click Cursor's window and say it again.", quiet)
    if not tab:
        log(HANDSFREE_LOG, f"no terminal tab for {speaker.agent}")
        return refuse(Refusal.NO_TAB, "I heard you, but I don't know which terminal to type that into.", quiet)
    if not desktop().terminals.agent_running(tab):
        log(HANDSFREE_LOG, f"no agent running in {tab.address}")
        return refuse(Refusal.AGENT_GONE, "I heard you, but the agent I was talking to isn't running any more, so I "
                      "didn't type it anywhere.", quiet)
    if speaker.process_runs() and desktop().terminals.agent_pid(tab) != speaker.pid:
        # Its own process still runs, but not in this tab: another agent is there (a tab taken from an inherited
        # environment, 2026-11-23). Typing would hand that agent these words as its own.
        log(HANDSFREE_LOG, f"{speaker.agent} {speaker.pid} isn't the agent in {tab.address}: not typed")
        return refuse(Refusal.AGENT_GONE, "I heard you, but another agent is in that terminal now, so I didn't type "
                      "it anywhere.", quiet)
    # A Claude asking on its screen (a tool's permission, another dialog): the words' Enter would answer it, as
    # "1. Yes" ran a tool in a live test (2026-11-28). Checked before "send now", whose Escape would answer it "no".
    # Checked once, here: a question Claude raises in the moment until the Enter lands (a fraction of a second, a
    # Cursor terminal's bridge pastes and presses Enter in one go) is not caught.
    if asking := claude_asking(speaker, tab):
        log(HANDSFREE_LOG, f"claude in {tab.address} is asking on its screen: not typed")
        if quiet or sender is not None or not hold:  # a reminder or a report never waits to go in after an answer
            return refuse(Refusal.AGENT_ASKING, asking, quiet)
        from choices import claude_choices
        from voice import resume
        # Its record read first: a question changed before its questions are read is refused as stale by
        # answer_choices, never answered with picks made from the other one's labels
        asked = (resume.claude_session(claude_pid(speaker, tab)) or {}).get("statusUpdatedAt")
        if questions := claude_choices(speaker, tab):  # the words answer them, or go in as a chat; never held
            return _answer_by_words(speaker, questions, asked, dict(
                text=text, heard=heard, to=speaker, urgent=False, extra=extra, before=before, ear=ear, said_at=said_at))
        # Never "send now" once answered: its Escape would stop the tool the user just allowed
        held(Held(speaker, time.time(), dict(text=text, heard=heard, to=speaker, urgent=False, extra=extra,
                                                before=before, ear=ear, said_at=said_at)))
        note = f"{claude_question(speaker, tab) or 'Claude is asking on its screen'}. Your words go in once it's " \
            f"answered, on the phone or the laptop, if that is within {HOLD_FOR // 60:.0f} minutes."
        if not (AWAY.exists() and not in_call()):
            say(note)
        return Delivery.done(note)
    if hold and not quiet and sender is None and holding(speaker.session):
        # Its question was just answered, but earlier words still wait to go in: these keep their place after them
        held(Held(speaker, time.time(), dict(text=text, heard=heard, to=speaker, urgent=False, extra=extra,
                                                before=before, ear=ear, said_at=said_at)))
        return Delivery.done("Your earlier words go in first; these follow them.")
    # Not twice within 2 s: a second Escape opens the agent's history picker (Claude) or edits the last message
    # (Codex), and the words would land there. Cursor is steered after the words are typed, not stopped.
    if (urgent and not speaker.in_cli_screen and time.time() - _interrupted.get(tab.address, 0.0) > 2
            and desktop().terminals.interrupt(tab)):
        _interrupted[tab.address] = time.time()
        log(HANDSFREE_LOG, f"send now: interrupted {speaker.agent} {tab.address} first")
        time.sleep(0.5)  # its prompt back before the words
    again = urgent and speaker.in_cli_screen  # Cut in: Enter again. Let it wait: one Enter, so it queues
    if speaker.in_cli_screen:
        from voice import cursor_cli
        from voice.desktop import tmux
        if tab.owner == tmux.OWNER:  # its screen is read only there
            cursor_cli.clear_picker(tab.address)  # a leftover `/model` would swallow this message into its filter
        if not command:
            message = cursor_cli.disarm(message)
    in_box = None  # where the typed words are, by the pane's screen, when that was looked at
    taken = None
    if again:  # cut in: steered until Cursor's own transcript shows these words taken in, not by reading the screen
        from voice import pickup
        chat = cursor_bridge.chat_of(speaker.session)
        record = pickup.cursor_log(chat) if chat else None
        wanted = pickup.key(text)
        if record and wanted:
            try:
                start = record.stat().st_size
            except OSError:
                start = 0
            taken = lambda: pickup.cursor_took(record, wanted, start)  # noqa: E731
    terminals = desktop().terminals
    from voice.desktop import tmux
    # A Grok helper's pane is an ACP transcript. The words are one prompt, not keystrokes. A Grok chat in a tab is
    # typed into like any other.
    prompted = speaker.agent == "grok" and not speaker.in_cli_screen
    # A tmux pane takes one message at a time, from the paste until its words are seen to have left the box: a
    # second message pasted onto a first that is still there would go in as one with it (2026-11-17)
    one_at_a_time = tab.owner == tmux.OWNER and not prompted
    with contextlib.ExitStack() as pane:
        if one_at_a_time:
            try:
                pane.enter_context(tmux.locked_pane(tab.address))
            except TimeoutError:
                log(HANDSFREE_LOG, f"{tab.address}: another message was still being typed there after "
                    f"{tmux.PANE_WAIT:.0f} s")
                return refuse(Refusal.PANE_BUSY, "I heard you, but another message is still being typed into that "
                              "terminal, so I didn't type this one. Say it again in a moment.", quiet)
        # A child's successful type and its correction journal line share the close lock. Ending either sees and
        # reports these words, or closes first and makes type_line fail: there is no accepted-but-unreported gap.
        # (The look at the box afterwards is outside it: reports, deploys and the phone's team list don't wait
        # for that.)
        with chains.delivery_guard(speaker.session, tab.address, speaker.pid) as remember:
            if prompted:
                from voice.grok_acp import send_prompt
                why = send_prompt(tab.address, message)
                typed = not why
                if why:
                    log(HANDSFREE_LOG, f"grok {tab.address}: {why}")
                    return refuse(Refusal.AGENT_GONE, f"I heard you, but {why}.", quiet)
            else:
                # tmux, Konsole and a Cursor terminal steer with "again"; a plain X11 terminal types just the words
                typed = terminals.type_line(tab, message, again=again, taken=taken) if again \
                    else terminals.type_line(tab, message)
            if typed and remember:
                remember(text)
        if typed and one_at_a_time and not again:  # (a cut-in presses its own Enters until Cursor has them)
            # Enter again while the box still holds them, never into a question: the screen is read before each
            # press, and a Claude's own record must say it isn't asking
            in_box = tmux.press_enter_while_in_box(tab, message, lambda: not claude_question(speaker, tab))
    from voice.desktop import cursor_term
    if not typed:
        log(HANDSFREE_LOG, f"typing into {tab.address} failed")
        if tab.owner == cursor_term.OWNER and (why := cursor_term.why_not(tab)):
            # Its bridge said why (an older bridge in a window that is working, another program in front, …)
            log(HANDSFREE_LOG, f"Cursor terminal {tab.address}: {why}")
            return refuse(Refusal.BRIDGE_SAID, f"I didn't type that into the Cursor terminal: {why}.", quiet)
        return refuse(Refusal.TERMINAL_GONE, "I heard you, but that terminal is gone.", quiet)
    log(HANDSFREE_LOG, f"sent to {speaker.agent} {tab.address}" + (" (enter until the queue is clear)" if again else ""))
    if not report:
        Sent(speaker.agent, heard.value, session=speaker.session, words=text if in_call() else "").save()
        record_last(speaker.session, text, mine=True, agent=speaker.agent)
    if not command:
        introduced(speaker, heard)
        told_on_call(speaker, heard)
    if tab.owner == cursor_term.OWNER and (unsure := cursor_term.why_not(tab)):
        # The bridge got the words but never answered: they may be in, so not sent again, and the user told so
        log(HANDSFREE_LOG, f"Cursor terminal {tab.address}: {unsure}")
        note = f"I may have typed that: {unsure}. Check before sending it again."
        if not quiet and not (AWAY.exists() and not in_call()):
            say(note)
        return Delivery.done(note)
    if in_box is not None and in_box is not tmux.InBox.LEFT and in_box is not tmux.InBox.NO_BOX:
        # Typed, and not taken: said as that, with the one reason Henchline can read from the agent's own records
        log(HANDSFREE_LOG, f"{speaker.agent} {tab.address}: typed, but {in_box.value}")
        from voice import usage
        why = ("it is still sitting in its box: the Enter wasn't taken" if in_box is tmux.InBox.STILL_THERE
               else "a question is on its screen, and my Enter may have answered it")
        # (what the agent's own records already say of its limits: reading them anew can take Cursor 20 s)
        note = " ".join(part for part in (
            f"I typed that to {speaker.spoken()}, but {why}.",
            usage.exhausted_note(speaker.agent, speaker.session, ask=False),
            "Look at its screen before sending it again.") if part)
        if not quiet and not (AWAY.exists() and not in_call()):
            say(note)
        return Delivery.done(note)
    return Delivery.done()


ON_THE_CALL = (Heard.CALL, Heard.PUSHED, Heard.OVER_YOU, Heard.FOLLOW_ON, Heard.REPLY)
# Hands-free, including the wake word and "give me a minute": the words are the turn, and the Cursor CLI parks
# them until it finishes. Push-to-talk does not come through here, so it still queues.
HANDS_FREE = (Heard.WOKE, Heard.REPLY, Heard.THINK, Heard.FOLLOW_ON, Heard.OVER_YOU)


def cut_in(heard: Heard, to: Speaker | None) -> bool:
    """A spoken turn cuts into the Cursor CLI, on a call or over hands-free, or it sits in the follow-up queue.
    On a call the phone can choose to let it wait. Off a call, hands-free to that CLI steers, wake word included.
    Claude and Codex wait unless the call says to cut in."""
    if not in_call():
        if heard not in HANDS_FREE:
            return False
        return bool(to and to.in_cli_screen)
    if heard is Heard.WOKE or heard not in ON_THE_CALL:
        return False
    return interrupt_waiting() or cuts_in(to)


def _none(*_args) -> None:
    return None


def act_on_turn(text: str, rich: str, heard: Heard, last: tuple[str, Heard] | None = None, *,
                ear: Ears = Ears.LAPTOP, ding: Callable[[], None] = _none, off: Callable[[], None] = _none,
                off_words: str = "Hands-free off.", phase: bool = True,
                echo: Callable[[str], None] = _none, sent: Callable[[tuple[str, Heard]], None] = _none,
                unsent: Callable[[Delivery], None] = _none) -> float | None:
    """Act on a finished turn's words (`text` plain, `rich` with tone marks): give them time, switch, hang up, drop
    them, or deliver them. Shared by every ear that hears a turn. `last` is the last message sent ("send that to …");
    `ding` confirms a switch or a delivery, `off` stops hands-free (then `off_words` are said), `echo` is told nothing
    said over a clip cut it, `sent` gets the message delivered, `unsent` why it wasn't. `phase`: False leaves the
    phase alone (the phone has opened a newer turn since). Returns seconds to keep listening (0: the default), None
    for none."""
    kind = meaning(text)
    # Before anything is said or sent: talkback may speak again, and knows whether an agent got words
    to = last_speaker() if kind is Meaning.MESSAGE else None  # who deliver() will type it to
    set_target(kind is Meaning.MESSAGE, to.session if to else "")
    if phase:
        set_phase(Phase.IDLE, BY_HANDSFREE)
    if kind is Meaning.TIME:
        log(HANDSFREE_LOG, "heard: give me a minute")
        say("Take your time.")
        return THINK_WINDOW
    if kind is Meaning.ROUTING:
        if route(text, last):
            ding()
        return 0.0
    if kind is Meaning.HANGUP:
        log(HANDSFREE_LOG, "heard: hang up")
        if in_call():  # it may have ended while the words were transcribed
            goodbye = say("Bye! Hanging up.")
            # Only once the goodbye is queued: the server ends the call when talkback has nothing left to say,
            # and until say.py has run, there is nothing in the queue yet
            threading.Thread(target=lambda: (goodbye.wait(timeout=15), CALL_HANGUP.touch()), daemon=True).start()
        return None
    if kind is Meaning.OFF:
        log(HANDSFREE_LOG, "heard: hands-free off")
        off()
        say(off_words)
    elif kind is Meaning.CANCEL:
        log(HANDSFREE_LOG, "heard: never mind")
    elif kind is Meaning.NOTHING:
        log(HANDSFREE_LOG, f"ignored {len(text.split())} words")
        if heard is Heard.OVER_YOU:  # nothing said over a clip: our echo cut it; no cut-resume-cut loop
            echo("echo cut a clip")
        return None
    elif delivered := deliver(rich, heard, to=to, urgent=cut_in(heard, to), ear=ear):  # the target noted above
        ding()
        sent((rich, heard))
        if interrupt_waiting():
            clear_interrupt()
    else:
        unsent(delivered)
    return THINK_WINDOW if THINK.search(text) else 0.0
