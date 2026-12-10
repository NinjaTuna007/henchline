"""Your own launchers: a program of yours that New chat can start in place of an agent's own.

A launcher is one file, ~/.config/henchline/launchers/NAME.json (NAME: letters, digits, - and _):

    {"command": ["my-local-claude"], "agent": "claude"}

`command` is the program (on PATH) and its fixed words. `agent` is the Henchline agent it ends up running: the
program must exec that agent's own program and pass on the words it is given (Henchline adds the agent's
permission words, and a resume's words). After that the chat is that agent in every way. A window started from a
launcher carries HENCHLINE_LAUNCHER=NAME in its environment, and a wrapper the user starts by hand exports it too,
so the chat is known as that launcher's and is only ever resumed with its command.

The files are read again at each use: a new or fixed file counts without a restart. `python -m voice.launchers`
lists every file and why it is or isn't offered.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

_FOLDER = Path.home() / ".config/henchline/launchers"
_NAME = re.compile(r"[A-Za-z0-9_-]+")
_KEYS = {"command", "agent"}
HENCHLINE_LAUNCHER = "HENCHLINE_LAUNCHER"  # the environment mark of a launcher's chat: its value is the NAME


@dataclass(frozen=True)
class Launcher:
    name: str  # the file's name without .json: what the phone shows, and the chat's mark
    command: tuple[str, ...]  # the program and its fixed words; the agent's words go after these
    agent: str  # the Henchline agent the program execs (a key of tmux.COMMANDS)


def read_launchers() -> tuple[list[Launcher], dict[str, str]]:
    """The launchers offered, by name, and why each other file in the folder isn't one: {file name: why}.
    Nothing and {} when the folder isn't there."""
    from voice.desktop.tmux import COMMANDS  # here: tmux imports this module
    offered: list[Launcher] = []
    skipped: dict[str, str] = {}
    try:
        paths = sorted(p for p in _FOLDER.iterdir() if p.is_file())
    except OSError:
        return [], {}
    for path in paths:
        try:
            offered.append(_launcher_in(path, set(COMMANDS)))
        except ValueError as why:
            skipped[path.name] = str(why)
    return offered, skipped


def _launcher_in(path: Path, agents: set[str]) -> Launcher:
    """The launcher that file describes. Raises ValueError saying what is wrong with it, in words for its author."""
    if path.suffix != ".json":
        raise ValueError("not a .json file")
    name = path.stem
    if not _NAME.fullmatch(name):
        raise ValueError("its name must be letters, digits, - and _ only")
    if name in agents:  # the phone tells its chips apart by name: one can't be an agent's own
        raise ValueError(f"{name} is one of Henchline's own agents: give it another name")
    try:
        data = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"can't be read: {e}") from None
    except json.JSONDecodeError as e:
        raise ValueError(f"isn't JSON: {e}") from None
    if not isinstance(data, dict):
        raise ValueError('must be an object: {"command": [...], "agent": "..."}')
    if extra := sorted(set(data) - _KEYS):
        raise ValueError(f"unknown key {', '.join(extra)}: only command and agent")
    command, agent = data.get("command"), data.get("agent")
    if not isinstance(command, list) or not command or not all(isinstance(w, str) and w for w in command):
        raise ValueError("command must be a list of words, the program first")
    if agent not in agents:
        raise ValueError(f"agent must be one of {', '.join(sorted(agents))}")
    if not shutil.which(command[0]):
        raise ValueError(f"{command[0]} isn't a program on PATH")
    return Launcher(name, tuple(command), agent)


def _main() -> int:
    offered, skipped = read_launchers()
    if not offered and not skipped:
        print(f"No launcher files in {_FOLDER}.")
        return 0
    for launcher in offered:
        print(f"{launcher.name}.json: offered as {launcher.name}, starts {launcher.agent} with: "
              f"{' '.join(launcher.command)}")
    for file, why in skipped.items():
        print(f"{file}: not offered: {why}")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
