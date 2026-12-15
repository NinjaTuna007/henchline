#!/usr/bin/env -S sh -c 'exec "$HOME/.local/share/henchline/venv/bin/python3" -E -s "$0" "$@"'
"""While a phone call is up, the terminal side of a Claude Code conversation in the phone's chat too.

    a Claude Code hook (UserPromptSubmit and Stop) runs call/hooks/mirror.sh, which runs this only during a call

Key blocks, tokens and other secret-looking values are replaced by [hidden] first: the phone keeps its
chats (90 days), and a pasted secret has no business there.

What you type in the terminal and Claude's written replies (not its tool calls or their output) go into a
spool the call server empties into the chat of that agent. Off a call it does nothing: the phone keeps only
what it was shown. Words that came from the call itself (tagged [hands-free …]) are not sent back to it.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # the repository, for voice/
from voice.agents import identity  # noqa: E402
from voice.secret_shapes import hidden  # noqa: E402
from voice.state import CALL_MIRROR, in_call, write_json  # noqa: E402

# Prompts that are not the user's typing: a subagent's or another session's report, a task's notice (one
# arrived as the user's own message in the chat, 2026-11-15)
NOT_THE_USER = ("<agent-message", "<task-notification", "<system-reminder", "<cross-session-message", "[SYSTEM",
                "<local-command", "<command-")
LONGEST = 4000  # characters of one line in the chat
TAIL = 512 * 1024  # bytes of the transcript read for the reply: a long session's whole file would be megabytes


def reply(transcript: Path) -> str:
    """Claude's written reply to the last prompt: its text blocks since then, in order."""
    try:
        with transcript.open("rb") as f:
            start = max(0, f.seek(0, 2) - TAIL)
            f.seek(start)
            lines = f.read().decode(errors="replace").splitlines()[1 if start else 0:]  # a cut first line: dropped
    except OSError:
        return ""
    said = []
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        message = entry.get("message") or {}
        content = message.get("content")
        if entry.get("type") == "user":
            blocks = content if isinstance(content, list) else [{"type": "text"}]
            if any(b.get("type") == "text" for b in blocks if isinstance(b, dict)):
                break  # the prompt: the reply is everything after it
        elif entry.get("type") == "assistant" and isinstance(content, list):
            said += [b.get("text", "") for b in reversed(content) if isinstance(b, dict) and b.get("type") == "text"]
    return "\n\n".join(t.strip() for t in reversed(said) if t.strip())


def main() -> int:
    if not in_call():
        return 0
    try:
        hook = json.load(sys.stdin)
    except ValueError:
        return 0
    _, session = identity("claude", str(hook.get("session_id", "")))
    event = hook.get("hook_event_name", "")
    if event == "UserPromptSubmit":
        text, who = str(hook.get("prompt", "")), "you"
        if text.lstrip().startswith(("[hands-free", "[phone")):  # from the call or the phone: shown there already
            return 0
        if text.lstrip().startswith(NOT_THE_USER):  # another agent's report or a notice, delivered as a prompt
            return 0
    elif event == "Stop":
        text, who = reply(Path(str(hook.get("transcript_path", "")))), "Claude"
    else:
        return 0
    if text.strip():
        if len(text) > LONGEST:
            text = text[:LONGEST] + " …"
        text = hidden(text)
        write_json(CALL_MIRROR / f"{time.time_ns()}.json", {"session": session, "from": who, "text": text},
                   private=True)
    return 0


if __name__ == "__main__":
    try:
        main()
    except Exception:  # a hook must never get in Claude Code's way
        pass
    sys.exit(0)
