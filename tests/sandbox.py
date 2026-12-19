"""Imported first by every unit test: HOME is a throwaway folder, so nothing reads or writes the real
~/.local/state, ~/.config or ~/Downloads, and the repository's modules are importable. tmux, too, is a throwaway
server of its own (TMUX_TMPDIR, the caller's TMUX gone): a test that reaches real tmux by mistake starts its window
there, never in the user's session, and that server is ended when the tests are."""

import atexit
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HOME = tempfile.mkdtemp(prefix="henchline-tests-")
os.environ["HOME"] = HOME
os.environ["TMUX_TMPDIR"] = HOME  # short: a tmux socket path over 107 bytes is refused
os.environ["XDG_RUNTIME_DIR"] = os.path.join(HOME, "run")  # never the user's own (password requests live there)
os.makedirs(os.environ["XDG_RUNTIME_DIR"], mode=0o700)
for name in ("TMUX", "TMUX_PANE"):  # inside tmux, TMUX names the user's own server, whatever TMUX_TMPDIR says
    os.environ.pop(name, None)
atexit.register(lambda: subprocess.run(["tmux", "kill-server"], capture_output=True, check=False))
REPO = Path(__file__).resolve().parents[1]
for path in (REPO / "handsfree/core", REPO / "call/hooks", REPO):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
assert Path.home() == Path(HOME), "HOME must be swapped before anything reads it"
from voice import state  # noqa: E402

assert str(state.STATE).startswith(HOME) and str(state.SHARE).startswith(HOME), "state must live in the sandbox"
