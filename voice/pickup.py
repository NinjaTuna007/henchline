"""Has the agent taken in a message the phone sent? The phone's ticks (the user's wish, 2026-11-16): one when the
laptop typed it in (it may wait in the agent's queue while the agent works), two once the agent has picked it up,
blue once it answered. Claude Code and Codex log each message they take in; for Cursor it isn't known (None).
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from voice.desktop import home_short
from voice.secret_shapes import hidden
from voice.state import CLAUDE_PERMISSIONS, read_json

KEY_WORDS = 12  # the first words of a message identify it in the log


def squash(words: str) -> str:
    """Words only, lower case, one space apart (punctuation and spacing differ between what was typed and logged)."""
    return " ".join(re.findall(r"[a-z0-9']+", words.lower()))


def key(words: str) -> str:
    """A message's first words: what identifies it in the log ("" for one with no Latin letters or digits)."""
    return " ".join(squash(words).split()[:KEY_WORDS])


def says(said: str, wanted: str) -> bool:
    """Those whole words, in that order: "ok" isn't found in "look"."""
    return bool(wanted) and f" {wanted} " in f" {squash(said)} "


def _when(entry: dict) -> float:
    try:
        return datetime.fromisoformat(str(entry.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


def _backwards(path: Path, most: int = 4 * 1024 * 1024):
    """A log's JSON lines, newest first, read from its end a block at a time (usually only the last block is
    needed), up to `most` bytes."""
    with path.open("rb") as f:
        end = f.seek(0, 2)
        tail, read = b"", 0
        while end > 0 and read < most:
            size = min(256 * 1024, end)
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


def claude_took(uuid: str, wanted: str, since: float, home: Path | None = None) -> float:
    """Claude Code took it in: a user turn with those words, or a queued message handed to it mid-turn. Not the
    "enqueue" of a message typed while it works: that one is still waiting. When it did (0.0: not yet)."""
    for log_file in ((home or Path.home()) / ".claude/projects").glob(f"*/{uuid}.jsonl"):
        for entry in _backwards(log_file):
            when = _when(entry)
            if when and when < since - 1:  # its own line can't be older than the moment it was typed
                break
            if entry.get("type") == "user":
                said = _text((entry.get("message") or {}).get("content"))
            elif entry.get("type") == "attachment" and (entry.get("attachment") or {}).get("type") == "queued_command":
                said = str(entry["attachment"].get("prompt", ""))
            else:
                continue
            if says(said, wanted):
                return when or time.time()
    return 0.0


def codex_took(folder_key: str, wanted: str, since: float, home: Path | None = None) -> float:
    """Codex took it in: a user message in the newest session log of that folder. When it did (0.0: not yet)."""
    root = (home or Path.home()) / ".codex/sessions"
    def mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:  # gone since it was listed
            return 0.0

    logs = sorted(root.glob("*/*/*/rollout-*.jsonl"), key=mtime, reverse=True)[:20]
    for log_file in logs:
        try:
            with log_file.open("rb") as f:
                meta = json.loads(f.readline(1024 * 1024) or b"{}")
        except (OSError, ValueError):
            continue
        cwd = str((meta.get("payload") or {}).get("cwd", "")) if isinstance(meta, dict) else ""
        if not cwd or re.sub(r"[^A-Za-z0-9_.-]+", "_", cwd)[-120:] != folder_key[-120:]:
            continue
        for entry in _backwards(log_file):
            when = _when(entry)
            if when and when < since - 1:
                break
            payload = entry.get("payload") or {}
            if entry.get("type") == "event_msg" and payload.get("type") == "user_message":
                if says(str(payload.get("message", "")), wanted):
                    return when or time.time()
        return 0.0
    return 0.0


def cursor_log(chat: str, home: Path | None = None) -> Path | None:
    """A Cursor chat's own record of what it was sent (its transcript), CLI or editor: one file per chat id."""
    found = list(((home or Path.home()) / ".cursor/projects").glob(f"*/agent-transcripts/{chat}/{chat}.jsonl"))
    return found[0] if len(found) == 1 else None


def cursor_took(log: Path, wanted: str, after: int) -> bool:
    """Cursor took it in: a user turn with those words written to its transcript after that byte offset (where
    the file ended when the words were typed). A queued follow-up is only written once it is sent."""
    try:
        with log.open("rb") as f:
            f.seek(after)
            fresh = f.read(2 * 1024 * 1024)
    except OSError:
        return False
    for raw in fresh.splitlines():
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("role") == "user" and says(_text((entry.get("message") or {}).get("content")), wanted):
            return True
    return False


def took(agent: str, session: str, words: str, since: float | None = None) -> float | None:
    """When that agent took in the message (0.0: it still waits); None when that agent can't say."""
    wanted = key(words)
    if not wanted:  # nothing to know it by (only emoji, another script): can't say
        return None
    since = since if since is not None else time.time() - 3600
    if agent == "claude":
        return claude_took(session.removeprefix("claude-"), wanted, since)
    if agent == "codex":
        return codex_took(session.removeprefix("codex-"), wanted, since)
    return None


COMMAND_TOOLS = ("Bash", "PowerShell")  # the tools that run a command line
TOOL_WORDS = {"Read": "reading", "Edit": "editing", "Write": "writing", "MultiEdit": "editing",
              "NotebookEdit": "editing", "Grep": "searching", "Glob": "looking for files",
              "WebFetch": "reading the web", "WebSearch": "searching the web", "Agent": "working with a helper",
              "Task": "working with a helper", "Skill": "using a skill", "TodoWrite": "planning"}


def _input(call: dict) -> dict:
    """A tool call's input: {} when the log's is missing or not an object."""
    given = call.get("input")
    return given if isinstance(given, dict) else {}


def tool_label(call: dict) -> str:
    """A few words for the phone on what a tool call does: a command's own description ("Run the unit tests"),
    else the tool's verb and the file's name ("editing routing.py"). Never the command itself, nor a path's
    folders: the phone shows it as it is."""
    name = str(call.get("name", ""))
    given = _input(call)
    if name in COMMAND_TOOLS:
        words = str(given.get("description") or "running a command")
    else:
        words = TOOL_WORDS.get(name, f"using {name}" if re.fullmatch(r"[A-Za-z_]{1,30}", name) else "using a tool")
        path = given.get("file_path") or given.get("notebook_path")
        if isinstance(path, str) and path and name in TOOL_WORDS:
            words += " " + Path(path).name
    words = " ".join(words.split())
    return words[:60] + ("…" if len(words) > 60 else "")


# How long before Claude's record says "permission prompt" its PermissionRequest hook may have kept the call:
# measured 0.0-0.2 s before the prompt was on screen (2.1.345), so a second's margin. Its sibling for the
# multiple-choice hook is handsfree/core/choices.py _KEPT_BEFORE_MS
_HOOK_LEAD_MS = 1000
ASKED_MOST = 2000  # our cap on tool_asked's characters: a longer action isn't read on a phone, so the laptop answers it


def _lines(text: object) -> str:
    """How many lines: "1 line", "3 lines"."""
    count = len(str(text or "").splitlines())
    return f"{count} line" if count == 1 else f"{count} lines"


def tool_asked(call: dict) -> str:
    """What a tool call will do, in full, for the user to allow or refuse it from the phone: a command with all
    its lines, a file's whole path and how much changes, a fetch's address, any other tool's whole input. The
    tool's name is not in it (the card names the tool apart). Secrets hidden (hidden()). "" for a helper's call
    (Agent, Task): the helper's own calls, the ones it may be asking about, are not in this log."""
    name = str(call.get("name", ""))
    if name in ("Agent", "Task"):
        return ""
    given = _input(call)
    path = home_short(str(given.get("file_path") or given.get("notebook_path") or ""))
    if name in COMMAND_TOOLS:
        asked = str(given.get("command", ""))
    elif name == "Edit":
        asked = f"{path}: {_lines(given.get('old_string'))} -> {_lines(given.get('new_string'))}"
    elif name == "MultiEdit":
        count = len(given["edits"]) if isinstance(given.get("edits"), list) else 0
        asked = f"{path}: " + (f"{count} edit" if count == 1 else f"{count} edits")
    elif name == "Write":
        there = Path(str(given.get("file_path") or "")).expanduser().is_file()
        asked = f"{path}: {'replaces file' if there else 'new file'}, {_lines(given.get('content'))}"
    elif name == "NotebookEdit":
        cell = next((given[key] for key in ("cell_id", "cell_number") if given.get(key) is not None), "new")
        asked = f"{path}: cell {cell}, {given.get('edit_mode') or 'replace'}"
    elif name == "WebFetch":
        asked = str(given.get("url", ""))
    elif name == "WebSearch":
        asked = str(given.get("query", ""))
    else:
        asked = json.dumps(given, ensure_ascii=False, separators=(",", ":"))
    return hidden(asked)


def tool_shown(call: dict) -> str:
    """What Claude's permission prompt shows of that call, to find it on the screen: a command's first line, a
    file's name, or a fetch's host (its prompt writes the address its own way: https://example.com/ for
    https://example.com); "" for a tool whose prompt shows nothing known here."""
    given = _input(call)
    if call.get("name") in COMMAND_TOOLS:
        return next((line.strip() for line in str(given.get("command", "")).splitlines() if line.strip()), "")
    if call.get("name") == "WebFetch":
        return urlsplit(str(given.get("url", ""))).hostname or ""
    path = given.get("file_path") or given.get("notebook_path")
    return Path(path).name if isinstance(path, str) and path else ""


def tool_said(call: dict) -> str:
    """A command's own description, as the agent wrote it (spacing collapsed, secrets hidden); "" for other tools
    or none given."""
    said = _input(call).get("description") if call.get("name") in COMMAND_TOOLS else ""
    return hidden(" ".join(str(said or "").split()))


def claude_hooked_call(session: str, since_ms: int) -> dict | None:
    """The call that Claude session's permission prompt asks about, as its PermissionRequest hook kept it
    (call/hooks/permission.sh): {"name", "input", "agent_id", "agent_type"} (a helper's call: its id and type).
    None when the hook kept none for a prompt up since since_ms (its record's statusUpdatedAt): one written up to
    _HOOK_LEAD_MS before that, or any time after, is taken. A later write may be a prompt queued behind this one or
    a stale one; the screen check (call/server.py _prompted_for) is what catches a call that isn't on screen."""
    kept = read_json(CLAUDE_PERMISSIONS / f"{session}.json")
    at = kept.get("at") if isinstance(kept, dict) else None
    if not isinstance(at, (int, float)) or at < since_ms - _HOOK_LEAD_MS:
        return None
    given = kept.get("tool_input")
    return {"name": str(kept.get("tool_name", "")), "input": given if isinstance(given, dict) else {},
            "agent_id": str(kept.get("agent_id") or ""), "agent_type": str(kept.get("agent_type") or "")}


def claude_waiting_calls(uuid: str, home: Path | None = None) -> list[dict]:
    """The tool calls of Claude Code's latest turn in that chat still without a result, oldest first (of several
    called at once, the first waits on its answer first). Empty when the log has none near its end."""
    for log_file in ((home or Path.home()) / ".claude/projects").glob(f"*/{uuid}.jsonl"):
        answered: set[str] = set()
        waiting: list[dict] = []
        for entry in _backwards(log_file, most=1024 * 1024):
            if entry.get("isSidechain"):  # a helper's own lines, in logs that kept them here
                continue
            content = (entry.get("message") or {}).get("content")
            parts = [part for part in content if isinstance(part, dict)] if isinstance(content, list) else []
            if entry.get("type") == "user":
                results = [part for part in parts if part.get("type") == "tool_result"]
                if not results and not entry.get("isMeta"):
                    break  # the user's own prompt: the turn began here
                answered.update(str(part.get("tool_use_id", "")) for part in results)
            elif entry.get("type") == "assistant":
                for part in reversed(parts):
                    if part.get("type") == "tool_use" and str(part.get("id", "")) not in answered:
                        waiting.insert(0, part)
        return waiting
    return []


def claude_last_tool(uuid: str, home: Path | None = None) -> str:
    """What Claude Code is asking to do in that chat, in tool_label's words: the oldest tool call of its latest
    turn still without a result. Empty when the log has none near its end."""
    waiting = claude_waiting_calls(uuid, home)
    if not waiting:
        return ""
    return tool_label(waiting[0])
