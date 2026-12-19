"""The one-shot socket a sudo on this computer gets the password from (sudo -A), through its askpass helper
handsfree/henchline-askpass. run_commands (call/password_commands.py) opens one for each command whose sudo runs
here, and passes its path and the helper's in the command's environment.
"""

from __future__ import annotations

import os
import shutil
import socket
import struct
import tempfile
import threading
from pathlib import Path

# sudo on this computer gets the password from this helper (sudo -A), which reads it from a one-shot socket: PAM may
# let a face or a fingerprint in first, and then a sudo -S would leave the password on the command's stdin
# Its file name is matched by this computer's PAM rule (~/pc_diagnostics/scripts/pam-henchline-password-run.sh,
# HELPER_NAME), which turns face and fingerprint off for a sudo whose SUDO_ASKPASS ends in it: renaming it here
# alone silently brings them back
ASKPASS_HELPER = Path(__file__).resolve().parents[1] / "handsfree/henchline-askpass"
ASKPASS_SOCKET_VARIABLE = "HENCHLINE_ASKPASS_SOCKET"

class _Askpass:
    """A one-shot unix socket (0600, in a 0700 folder under $XDG_RUNTIME_DIR) that hands the password to the first
    process descended from this one that connects: sudo -A's helper (handsfree/henchline-askpass), run by the
    command. sudo closes inherited descriptors above 2 before it runs the helper, so the socket's path goes in the
    environment (env). A connection from anyone else (another program of the agent's, watching the folder) is
    turned away and doesn't count. Closed, and its folder removed, by close()."""

    def __init__(self, password: bytearray) -> None:
        self.folder = tempfile.mkdtemp(prefix="henchline-askpass-", dir=os.environ["XDG_RUNTIME_DIR"])
        self.path = os.path.join(self.folder, "socket")
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        os.chmod(self.path, 0o600)
        self.listener.listen(4)
        self.listener.settimeout(0.2)
        self.password, self.done = password, threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        self.env = {**os.environ, "SUDO_ASKPASS": str(ASKPASS_HELPER), ASKPASS_SOCKET_VARIABLE: self.path}

    def _serve(self) -> None:
        while not self.done.is_set():
            try:
                connection, _ = self.listener.accept()
            except TimeoutError:  # a look at done every 0.2 s
                continue
            except OSError:  # the socket is closed or broken: nothing more can be served
                return
            with connection:
                peer = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                                 struct.calcsize("3i")))[0]
                if not _descends_from(peer, os.getpid()):
                    continue
                connection.sendall(self.password)  # the bytearray itself: no copy of it is made
                connection.sendall(b"\n")
            self._shut()  # served once: a second connection finds no socket

    def _shut(self) -> None:
        self.done.set()
        self.listener.close()
        Path(self.path).unlink(missing_ok=True)

    def close(self) -> None:
        self._shut()
        self.thread.join(2)
        shutil.rmtree(self.folder, ignore_errors=True)


def _descends_from(pid: int, ancestor: int) -> bool:
    while pid > 1:
        if pid == ancestor:
            return True
        try:  # the parent is the 4th field, after the command's name in parentheses (which may hold spaces)
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return False
    return False
