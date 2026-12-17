#!/usr/bin/env python3
"""Add or remove Henchline's Claude Code hooks in ~/.claude/settings.json (install.sh call does this):
call/hooks/mirror.py for a call's chat, call/hooks/choices.sh, which keeps Claude's multiple-choice questions
for the phone, and call/hooks/permission.sh, which keeps the call its permission prompt asks about.

    call/hooks/claude_hooks.py add | remove

Only this repository's own hook entries are touched; anything else in the settings stays as it was.
"""
import json
import sys
from pathlib import Path

SETTINGS = Path.home() / ".claude/settings.json"
MIRROR = str(Path(__file__).resolve().parent / "mirror.sh")
CHOICES = str(Path(__file__).resolve().parent / "choices.sh")
PERMISSION = str(Path(__file__).resolve().parent / "permission.sh")
# What earlier versions added, taken out on add and remove: before call/hooks/, the hook lived in call/
OLD = tuple(str(Path(__file__).resolve().parents[1] / name) for name in ("mirror.sh", "mirror.py"))
# Each event's group of this repository's hooks: its matcher ("" for none) and command
EVENTS = {"UserPromptSubmit": ("", MIRROR), "Stop": ("", MIRROR), "PreToolUse": ("AskUserQuestion", CHOICES),
          "PermissionRequest": ("", PERMISSION)}


def main() -> int:
    if sys.argv[1:] not in (["add"], ["remove"]):
        print(__doc__)
        return 1
    settings = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
    hooks = settings.setdefault("hooks", {})
    for event, (matcher, command) in EVENTS.items():
        kept = [group for group in hooks.get(event, [])
                if not any(h.get("command") in (MIRROR, CHOICES, PERMISSION, *OLD) for h in group.get("hooks", []))]
        if sys.argv[1] == "add":
            kept.append({**({"matcher": matcher} if matcher else {}),
                         "hooks": [{"type": "command", "command": command, "timeout": 5}]})
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if not hooks:
        settings.pop("hooks")
    target = SETTINGS.resolve()  # a linked settings file stays linked: its target is what changes
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n")  # its own text kept as written
    if target.exists():
        tmp.chmod(target.stat().st_mode & 0o777)  # it can hold tokens: as private as it was
    tmp.replace(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
