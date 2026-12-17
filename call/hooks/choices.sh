#!/bin/sh
# Claude Code's PreToolUse hook for its AskUserQuestion tool (call/hooks/claude_hooks.py adds it): the questions,
# and when they were asked, kept in voice/state.py's CLAUDE_CHOICES for the phone's card and for answering by voice.
# Claude's own log holds the call only once it is answered (measured on 2.1.332). Files over a day old go as a new
# one is written; Henchline ignores any not written just before its Claude's question came up. Whatever happens it
# never blocks the tool or prints anything to Claude Code.
[ -n "$HENCHLINE_USAGE_PROBE" ] && exit 0  # Henchline's hidden Claude reading /usage: not a chat
"$HOME/.local/share/henchline/venv/bin/python3" -E -s -c '
import json, re, sys, time
sys.path.insert(0, sys.argv[1])
from voice.state import CLAUDE_CHOICES, write_json
asked = json.load(sys.stdin)
session = str(asked.get("session_id", ""))
questions = (asked.get("tool_input") or {}).get("questions")
if asked.get("tool_name") == "AskUserQuestion" and re.fullmatch(r"[0-9a-f-]{36}", session) and questions:
    write_json(CLAUDE_CHOICES / f"{session}.json", {"questions": questions, "at": round(time.time() * 1000)},
               private=True)
    for old in CLAUDE_CHOICES.glob("*.json"):  # after the write: a hook of another session may unlink one meanwhile
        try:
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
' "$(dirname "$(dirname "$(dirname "$(readlink -f "$0")")")")" >/dev/null 2>&1
exit 0
