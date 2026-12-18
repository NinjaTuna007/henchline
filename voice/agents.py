"""Which agent is running us, where it lives, and whether it is still there.

Talkback asks this when an agent speaks (whose voice, which workspace); the
KDE desktop (voice/desktop/kde_x11.py) uses it to find the agent's Konsole tab. The
answers come from the process tree, because environment markers lie: an
editor started from a Claude shell inherits CLAUDECODE, and a session
moved into Claude's background daemon inherits another tab's Konsole address.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Agent programs by command line, checked nearest ancestor first. Node-based
# CLIs run as "node /path/to/codex", so the first two words are checked.
AGENT_PROCESSES = [
    (re.compile(r"(^|/)claude(/|$)"), "claude"),
    # A Claude conversation moved to the background runs as "claude bg-spare" (one word, 2.1.345) in the
    # conversation's own folder, under a daemon that sits in whatever folder it was started from: without its own
    # row the daemon is the nearest agent, and the conversation is named for the daemon's folder
    (re.compile(r"^claude bg-spare$"), "claude"),
    (re.compile(r"grok_acp"), "grok"),
    (re.compile(r"cursor-agent|(^|/)agent$|(^|/)cursor$"), "cursor"),
    (re.compile(r"(^|/)codex$"), "codex"),
    (re.compile(r"(^|/)gemini$"), "gemini"),
    (re.compile(r"(^|/)opencode$"), "opencode"),
]
# Each agent's talkback voice (Kokoro), so the user knows who speaks; any other agent gets the default
AGENT_VOICES = {"claude": "af_heart", "cursor": "af_bella", "codex": "bf_alice", "grok": "af_sky"}
DEFAULT_VOICE = "af_sky"
_GROK_PROGRAM = "agent-host"  # what `grok` execs: alone it is a Grok chat in a tab
SPOKEN_TO = ("claude", "cursor", "codex", "grok")  # agents hands-free can switch to by name
CURSOR_EDITOR = re.compile(r"(^|/)cursor$")  # the editor itself, not its CLI agent
CLAUDE_DAEMON = b"bg-pty-host"  # Claude Code's background-session host


@dataclass
class Process:
    pid: int
    words: list[str]  # the first two words of its command line

    @property
    def agent(self) -> str:
        # `grok` execs `agent-host`. The interactive chat is `agent-host` alone: that is Grok, in a tab. The ACP
        # helper's driver (grok_acp, matched below) starts `grok agent stdio`, which is `agent-host` then `agent`:
        # the driver is the agent there, not this child, and its second word is also the Cursor CLI's name.
        if self.words and Path(self.words[0]).name == "grok":
            return ""
        if self.words and Path(self.words[0]).name == _GROK_PROGRAM:
            return "" if len(self.words) > 1 and self.words[1] == "agent" else "grok"
        for word in self.words:
            for pattern, name in AGENT_PROCESSES:
                if pattern.search(word):
                    return name
        return ""

    @property
    def is_editor(self) -> bool:
        return any(CURSOR_EDITOR.search(word) for word in self.words)

    @property
    def folder(self) -> Path:
        return Path(os.readlink(f"/proc/{self.pid}/cwd"))


SHELLS = {"bash", "zsh", "fish", "sh", "dash", "ksh", "tcsh"}


def comm(pid: int | str) -> str:
    """A process's program name, e.g. "bash"."""
    return Path(f"/proc/{pid}/comm").read_text().strip()


def _stat(pid: int, field: int) -> int:
    """A number from /proc/<pid>/stat, counted from the field after the name."""
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[field])


def parent_of(pid: int) -> int:
    return _stat(pid, 1)


def terminal_foreground(pid: int) -> int:
    """The process group in the foreground of pid's terminal."""
    return _stat(pid, 5)


def ancestors(start: int | None = None) -> list[Process]:
    """Our parent, its parent, … up to init, nearest first."""
    chain, pid = [], start or os.getppid()
    while pid > 1 and (found := process(pid)):
        chain.append(found)
        try:
            pid = parent_of(pid)
        except (OSError, ValueError, IndexError):
            break
    return chain


def started(pid: int) -> int:
    """When a process started (clock ticks since boot): with its pid, it names that one process, never a later one
    given the same pid. 0 when it isn't running."""
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return 0


def nearest_agent() -> Process | None:
    return next((p for p in ancestors() if p.agent), None)


def agent_folder() -> Path:
    """The workspace of the calling agent, wherever its shell happens to be."""
    agent = nearest_agent()
    if agent is None:
        return Path.cwd()
    if agent.is_editor:
        # One Cursor editor process serves every window, from whatever folder it
        # was first started in; the agent's own shell starts in the workspace
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True).stdout.strip()
        return Path(top) if top else Path.cwd()
    try:
        return agent.folder
    except OSError:
        return Path.cwd()


def agent_where() -> str:
    """The calling agent's place, as named out loud: its workspace folder's name ("home" for the home folder), or,
    for a Cursor editor chat (whose shell may sit in /tmp), its window's workspace label."""
    label = os.environ.get("CURSOR_WORKSPACE_LABEL", "")
    if label:
        return label
    # Sandbox tool calls sometimes omit the label; without it the speaker is named by the git folder
    # ("driver_pkg") while discover names the window ("robot (Workspace)"), so the window placeholder never
    # folds into the real chat and the phone's replies land in two chats.
    if in_cursor_sandbox():
        chat = os.environ.get("CURSOR_CONVERSATION_ID") or ""
        if chat:
            from voice.desktop import cursor_bridge
            if name := cursor_bridge.workspace_of(chat):
                return name
    folder = agent_folder()
    return "home" if folder == Path.home() else folder.name


def editor_workspace() -> str | None:
    """A Cursor editor chat runs its commands in a sandbox that hides the editor, so it is known by its folder:
    the editor window whose workspace is that folder or one above it gets the key hands-free found it under
    ("/<workspace>", as routing.discover names a window). Several windows matching, or none: None, never a guess
    (a guess sent a text to another Cursor's chat, the user's catch, 2026-11-16). Two chats in one window share it."""
    from voice.desktop import cursor_workspace, current as desktop  # here: the desktop imports this module

    try:
        names = {cursor_workspace(w.title) for w in desktop().windows("cursor")}
    except Exception:  # no display (a service), or X11 refusing: unknown
        return None
    names.discard("")
    folder = agent_folder()
    for place in (folder, *folder.parents):
        matches = [n for n in names if n == place.name]
        if len(matches) == 1:
            return f"/{matches[0]}"
        if matches:
            return None
    return None


def in_cursor_sandbox() -> bool:
    """Cursor runs an agent's commands confined by an AppArmor profile named cursorsandbox."""
    try:
        return "cursorsandbox" in Path("/proc/self/attr/current").read_text()
    except OSError:
        return False


def identity(agent: str = "", session: str = "") -> tuple[str, str]:
    """(agent kind, session key) of the caller; given values win."""
    if not agent:
        process = nearest_agent()
        if os.environ.get("TALKBACK_AGENT"):
            agent = os.environ["TALKBACK_AGENT"].lower()
        elif process is not None:
            agent = process.agent  # the process we really run under beats inherited markers
        elif os.environ.get("CLAUDECODE"):
            agent = "claude"
        elif "cursor" in os.environ.get("AI_AGENT", "").lower() or any(k.startswith("CURSOR_") for k in os.environ):
            agent = "cursor"
        elif in_cursor_sandbox():  # Cursor's sandbox hides its process tree and environment: "agent" before
            agent = "cursor"
        else:
            agent = "agent"
    if not session:
        # A Cursor editor chat runs its commands with its own chat id: each chat is its own agent (the user's wish,
        # 2026-11-16: several chats in one window, each talked to apart)
        session = ((os.environ.get("CLAUDE_CODE_SESSION_ID") if agent == "claude" else None)
                   or (os.environ.get("CURSOR_CONVERSATION_ID") if agent == "cursor" else None)
                   or (_grok_tab_chat() if agent == "grok" else None)
                   or (os.environ.get("CURSOR_TRACE_ID") if agent == "cursor" else None)
                   or (editor_workspace() if agent == "cursor" and in_cursor_sandbox() else None)
                   or str(agent_folder()))
    return agent, _key(agent, session)


def _grok_tab_chat() -> str | None:
    """The session id Grok gives its tools (under Cursor's name for it), when the Grok this command runs under is a
    chat in a tab. An ACP helper's tools carry one too, but the helper stays on its folder's key: its driver is the
    agent process, and that holds no lease vouched() could check the id against."""
    mine = nearest_agent()
    if mine is None or Path(mine.words[0]).name != _GROK_PROGRAM:
        return None
    return os.environ.get("CURSOR_CONVERSATION_ID")


def run_by_agent() -> bool:
    """Is an agent behind this command, by the process tree (or Cursor's sandbox, which hides it)? Never by the
    environment: a variable anyone can set must not make an agent's command pass for a timer's or a script's."""
    return nearest_agent() is not None or in_cursor_sandbox()


def vouched(agent: str, session: str) -> str:
    """"" when the process tree backs the caller's claim to be that agent session, else why not. The session comes
    from environment variables a child can set to another's (CLAUDE_CODE_SESSION_ID), so the agent process this
    command runs under must itself be that chat: Claude's own record of its pid, or the id the process carries
    (resume._is_chat), or, for a folder key, that process's folder."""
    from voice import resume
    if agent == "cursor" and in_cursor_sandbox():
        # Cursor's editor sandbox hides the tree; nothing started outside it (a terminal agent) runs inside it
        return ""
    mine = nearest_agent()
    if mine is None:
        return "not run by an agent"
    if mine.agent != agent:
        return f"run by {mine.agent}, not {agent}"
    if mine.is_editor:  # one Cursor editor process serves all its chats: the chat can't be told from the tree
        return ""
    wrong = f"this command runs under another {agent} session than {session}"
    chat = resume.chat_id(session)
    if chat:
        if agent == "claude":
            # The nearest Claude that keeps a record decides (a background-session host may keep none of its own)
            for up in (p for p in ancestors() if p.agent == "claude"):
                if (record := resume.claude_record(up.pid)) is not None:
                    return "" if record == chat else wrong
        try:
            environ = Path(f"/proc/{mine.pid}/environ").read_bytes()
        except OSError:
            environ = b""
        try:
            command = Path(f"/proc/{mine.pid}/cmdline").read_bytes()
        except OSError:
            command = b""
        if resume._is_chat(agent, chat, mine.pid, environ, command):
            return ""
        return "" if agent == "cursor" and _pane_vouches(mine, session) else wrong
    try:
        folder = mine.folder
    except OSError:  # the Cursor CLI hides its folder like its environment
        folder = None
    if folder is not None and session == _key(agent, str(folder)):
        return ""
    return "" if agent == "cursor" and _pane_vouches(mine, session) else wrong


def tree_pane(pid: int | None = None) -> tuple[str, int]:
    """The tmux pane this process runs in, from the tree, never the environment: (pane id, the pane's first
    process), the nearest ancestor (or pid itself) that tmux started a pane with. ("", 0) outside tmux."""
    from voice.desktop import tmux
    panes = tmux.pane_pids() or {}
    by_pid = {first: pane for pane, first in panes.items()}
    for up in ancestors(pid):
        if up.pid in by_pid:
            return by_pid[up.pid], up.pid
    return "", 0


def _pane_vouches(mine: Process, session: str) -> bool:
    """A Cursor CLI keeps its environment and open files from us (it is not dumpable), so a fresh one, not started
    with --resume, can't show its chat id. Its tmux pane, found from the tree, stands in: the pane must be the one
    the chains recorded for that session (its launch, its bound line, or the pane it deployed from), and, when
    nothing is recorded for it yet, must be neither a helper's pane started by that session nor a pane another
    session is bound to. Outside tmux nothing backs it."""
    from voice import chains
    pane, first = tree_pane(mine.pid)
    if not pane:
        return False
    recorded = chains.places(session)
    if recorded:
        return any(p == pane and (not pid or pid == first) for p, pid in recorded)
    parents, owners = chains.launched_at(pane, first)
    names = chains.aliases(session)
    return not (names & parents) and not (owners - names)


def _key(agent: str, session: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{agent}-{session}")[-120:]


def process(pid: int) -> Process | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:2]
    except OSError:
        return None
    return Process(pid, [w.decode(errors="replace") for w in raw])


def cmdline_has(pid: int, needle: bytes) -> bool:
    try:
        return needle in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
