#!/bin/sh
# Claude Code's PermissionRequest hook (call/hooks/claude_hooks.py adds it): the call Claude's permission prompt asks
# about, kept in voice/state.py's CLAUDE_PERMISSIONS (one file per session) for the phone's card. It runs a moment
# before the prompt is on screen and holds the exact call, a helper's own (agent_id, agent_type) included; Claude's
# log may hold it only much later (2.1.345: a Write or a session's first call not in 60 s). Files over a day old go
# as a new one is written. Whatever happens it never blocks the tool, decides nothing and prints nothing.
[ -n "$HENCHLINE_USAGE_PROBE" ] && exit 0  # Henchline's hidden Claude reading /usage: not a chat
"$HOME/.local/share/henchline/venv/bin/python3" -E -s -c '
import json, os, re, sys, time
sys.path.insert(0, sys.argv[1])
from voice.state import CLAUDE_PERMISSIONS
asked = json.load(sys.stdin)
session = str(asked.get("session_id", ""))
if asked.get("hook_event_name") == "PermissionRequest" and re.fullmatch(r"[0-9a-f-]{36}", session):
    CLAUDE_PERMISSIONS.mkdir(parents=True, exist_ok=True)
    for old in CLAUDE_PERMISSIONS.glob("*.json"):
        if time.time() - old.stat().st_mtime > 86400:
            old.unlink(missing_ok=True)
    kept = {"tool_name": str(asked.get("tool_name", "")), "tool_input": asked.get("tool_input") or {},
            "agent_id": str(asked.get("agent_id") or ""), "agent_type": str(asked.get("agent_type") or ""),
            "at": round(time.time() * 1000)}
    aside = CLAUDE_PERMISSIONS / f".{session}.{os.getpid()}"
    aside.write_text(json.dumps(kept))
    os.chmod(aside, 0o600)
    aside.replace(CLAUDE_PERMISSIONS / f"{session}.json")
' "$(dirname "$(dirname "$(dirname "$(readlink -f "$0")")")")" >/dev/null 2>&1
exit 0
