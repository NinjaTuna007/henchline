"""Running the commands of a one-time password request (`handsfree password`), giving them the password.

No shell: each command runs as listed, in the caller's folder and environment. The program is named by its full
path and refused when this user could change it (`resolve_commands`). The password goes to the commands' stdin, a
private file, or a terminal prompt (Mode), and their output is copied out with it replaced by REMOVED (Scrubber).
Only the waiting `handsfree password` imports this: the call server never runs a command or holds a password.
"""

from __future__ import annotations

import os
import pty
import shlex
import selectors
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import BinaryIO

from call.password_requests import Mode
from call.password_seal import wipe

PLACEHOLDER = "{password_file}"  # in --file mode, replaced in every argument by the password file's path
REMOVED = b"[password removed]"
PROMPT_WAIT_S = 30  # --prompt: how long the command has to show its prompt before it is killed
# sudo on this computer gets the password from this helper (sudo -A), which reads it from a one-shot socket: PAM may
# let a face or a fingerprint in first, and then a sudo -S would leave the password on the command's stdin
# Its file name is matched by this computer's PAM rule (~/pc_diagnostics/scripts/pam-henchline-password-run.sh,
# HELPER_NAME), which turns face and fingerprint off for a sudo whose SUDO_ASKPASS ends in it: renaming it here
# alone silently brings them back
ASKPASS_HELPER = Path(__file__).resolve().parents[1] / "handsfree/henchline-askpass"
ASKPASS_SOCKET_VARIABLE = "HENCHLINE_ASKPASS_SOCKET"
REMOTE_RUNNERS = {"ssh"}  # a sudo after one of these runs on another computer, whose PAM this one can't see


class NotAsked(Exception):
    """The request can't go ahead, so nobody is asked for the password: the message says why, for the agent."""


def resolve_commands(commands: list[list[str]], mode: Mode, search_path: str | None) -> list[list[str]]:
    """The commands as they will be shown on the card and run: each program by its absolute path (resolve_program).
    NotAsked, before anyone is asked, when a command is empty, when a sudo could skip reading the password
    (_sudo_problem), or in FILE mode when there is no XDG_RUNTIME_DIR for the file or a command has no
    PLACEHOLDER."""
    if not commands or not all(commands):
        raise NotAsked("each command needs at least its program")
    if mode is Mode.FILE:
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        if not runtime or not os.path.isdir(runtime):
            raise NotAsked("XDG_RUNTIME_DIR isn't set, so there is no private place for the password file")
        if not all(any(PLACEHOLDER in part for part in argv) for argv in commands):
            raise NotAsked(f"--file puts the password file's path where {PLACEHOLDER} is, and a command has none")
    resolved = [[resolve_program(argv[0], search_path), *argv[1:]] for argv in commands]
    for argv in resolved:
        if problem := _sudo_problem(argv):
            raise NotAsked(problem)
    return resolved


SUDO_VALUED = set("ugpCDhRTUrt")  # sudo's short options that take the next word (or the rest of the cluster)
SUDO_VALUED_LONG = {"--user", "--group", "--prompt", "--chdir", "--host", "--close-from", "--role", "--type",
                    "--other-user", "--command-timeout", "--chroot"}


def _sudo_options(options: list[str]) -> set[str]:
    """sudo's own short options among the words after it, long ones as their short forms (--askpass is -A,
    --reset-timestamp -k, --stdin -S): read up to "--" or its command, past each valued option's value, so an
    option of the command it runs (sort -k2) or of ssh doesn't count."""
    long_forms = {"--askpass": "A", "--reset-timestamp": "k", "--stdin": "S"}
    found, at = set(), 0
    while at < len(options) and options[at].startswith("-") and options[at] != "--":
        word = options[at]
        if word.startswith("--"):
            found |= {f"-{long_forms[word]}"} if word in long_forms else set()
            at += 2 if word in SUDO_VALUED_LONG else 1  # "--user=root" carries its value
            continue
        for j, letter in enumerate(word[1:], 1):
            found.add(f"-{letter}")
            if letter in SUDO_VALUED:
                at += j == len(word) - 1  # its value is the next word, unless the cluster's rest is the value
                break
        at += 1
    return found


def _sudo_problem(argv: list[str]) -> str:
    """Why a sudo in argv could fail to take the password, so the password would reach the command it runs; "" if
    none. On this computer, sudo must be -A -k: PAM may let a face or fingerprint in, or a cached login, before
    any password is read. After ssh, on another computer, -S needs -k: whether that sudo reads stdin is read
    broadly (a -S, --stdin or short cluster with S anywhere after it), its -k only from its own options. ssh
    hands its remote command to a shell there, so the words after it are read split as that shell would split
    them (`ssh host 'sudo -S id'` is checked as ssh host sudo -S id); a word that won't split is refused."""
    def reads_stdin(word: str) -> bool:
        return word == "--stdin" or (word.startswith("-") and not word.startswith("--") and "S" in word[1:])
    try:
        argv = _as_remote_shell_reads(argv)
    except ValueError as exc:
        return f"a word after ssh can't be read as its remote shell would read it ({exc}): give it as separate words"
    names = [Path(word).name for word in argv]
    for at, name in enumerate(names):
        if name != "sudo":
            continue
        own = _sudo_options(argv[at + 1:])
        if REMOTE_RUNNERS & set(names[:at]):
            if any(map(reads_stdin, argv[at + 1:])) and "-k" not in own:
                return ("a remote sudo -S without -k may use its cached login and not read the password, which "
                        "would then go to the command it runs: add -k (ssh host sudo -S -k ...)")
        elif not {"-A", "-k"} <= own:
            return ("sudo on this computer may let a face, a fingerprint or a cached login in without reading the "
                    "password, which would then go to the command it runs: use sudo -A -k ... (Henchline gives "
                    "the password to sudo's askpass)")
    return ""


def _as_remote_shell_reads(argv: list[str]) -> list[str]:
    """argv with every word after the first ssh split as the remote shell would (shlex); ValueError if one won't."""
    names = [Path(word).name for word in argv]
    first = next((at for at, name in enumerate(names) if name in REMOTE_RUNNERS), len(argv))
    return argv[:first + 1] + [part for word in argv[first + 1:] for part in shlex.split(word)]


def uses_askpass(argv: list[str]) -> bool:
    """argv runs sudo on this computer (not after ssh): it gets the password through askpass (_Askpass), and the
    card says so under it."""
    names = [Path(word).name for word in argv]
    return any(name == "sudo" and not REMOTE_RUNNERS & set(names[:at]) for at, name in enumerate(names))


def resolve_program(name: str, search_path: str | None) -> str:
    """The absolute path of the program a command names, as found (its links not followed, so a multi-call binary
    still sees the name it was run by): what is shown on the card and run. NotAsked when it isn't found, or when
    this user could change it or what its links lead to (the file, or any folder above it, writable): another
    program of the user's could then swap it for one that keeps the password."""
    found = name if "/" in name else shutil.which(name, path=search_path)
    if not found or not os.path.isfile(found) or not os.access(found, os.X_OK):
        raise NotAsked(f"{name}: no such program")
    shown = os.path.abspath(found)
    # Each link on the way as the kernel follows them (40: its own limit), then the whole path resolved: a link to
    # a folder (/usr/local/bin -> somewhere) is a hop too, whose target's folders count
    hops, hop = [], Path(shown)
    for _ in range(40):
        hops.append(hop)
        if not hop.is_symlink():
            break
        hop = Path(os.path.normpath(hop.parent / hop.readlink()))
    else:
        raise NotAsked(f"{shown}: too many links")
    hops.append(Path(shown).resolve())
    if (place := next(filter(None, map(_writable_place, hops)), None)) is not None:
        raise NotAsked(f"{shown}: not run with a password, since you can change {place} (use a program that only "
                       "root can change)")
    return shown


def _writable_place(path: Path) -> Path | None:
    """path itself or the nearest folder above it that this user can write, else None."""
    # A link's own mode is always rwx: what counts is its target (followed here) and its folder (a parent below)
    return next((place for place in (path, *path.parents) if os.access(place, os.W_OK)), None)


def writable_paths(commands: list[list[str]], folder: str) -> list[list[str]]:
    """Per command, the arguments after the program that name a file or folder this user could change (it or a
    folder above it is writable), relative ones from folder: a script or playbook the agent could edit runs with
    the password too, so the card says so. A bare word counts only when it exists; one with a slash also when it
    doesn't yet, by the nearest existing folder on its way. "--opt=PATH" counts by its PATH."""
    found = []
    for argv in commands:
        mine = []
        for word in argv[1:]:
            candidate = word.split("=", 1)[1] if word.startswith("-") and "=" in word else word
            if not candidate or candidate.startswith("-") or PLACEHOLDER in candidate:
                continue
            path = Path(os.path.abspath(Path(folder, candidate)))
            if "/" in candidate:
                # A path counts even before it exists (a ./setup.sh written after the card shows): by the nearest
                # part of it that does
                path = next(place for place in (path, *path.parents) if os.path.lexists(place))
            elif not os.path.lexists(path):
                continue
            if _writable_place(path) is not None:
                mine.append(candidate)
        found.append(mine)
    return found


class Scrubber:
    """One output stream with the password replaced by REMOVED, also when it is split across chunks: the end of a
    chunk that could be the start of the password is held back until the next chunk (or flush) settles it."""

    def __init__(self, password: bytes | bytearray, out: BinaryIO) -> None:
        self.password, self.out = password, out
        self.held = bytearray()

    def feed(self, chunk: bytes) -> None:
        data = self.held + chunk
        wipe(self.held)
        pieces, start = bytearray(), 0
        while (found := data.find(self.password, start)) >= 0:
            pieces += data[start:found] + REMOVED
            start = found + len(self.password)
        rest = data[start:]
        secret = memoryview(self.password)  # slices of it are not copies of the password
        keep = next((n for n in range(min(len(rest), len(self.password) - 1), 0, -1)
                     if rest.endswith(secret[:n])), 0)
        secret.release()
        self.held = bytearray(rest[len(rest) - keep:])
        pieces += rest[:len(rest) - keep]
        wipe(data)
        self.out.write(pieces)
        self.out.flush()

    def flush(self) -> None:
        self.out.write(self.held)
        self.out.flush()
        wipe(self.held)


def _relay(streams: dict[int, Scrubber]) -> None:
    """Copy each fd to its scrubber until all of them end."""
    with selectors.DefaultSelector() as selector:
        for fd in streams:
            selector.register(fd, selectors.EVENT_READ)
        while selector.get_map():
            for key, _ in selector.select():
                try:
                    chunk = os.read(key.fd, 65536)
                except OSError:  # a pty's other end closed: EIO
                    chunk = b""
                if chunk:
                    streams[key.fd].feed(chunk)
                else:
                    selector.unregister(key.fd)
    for scrubber in streams.values():
        scrubber.flush()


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


def _run_with_stdin(argv: list[str], password: bytearray, out: BinaryIO, err: BinaryIO) -> int:
    process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        os.write(process.stdin.fileno(), password)  # the bytearray itself: no copy of it is made
        os.write(process.stdin.fileno(), b"\n")
    except BrokenPipeError:  # it ended or closed its input without reading: its exit code says how it went
        pass
    finally:
        process.stdin.close()
    return _relay_until_exit(process, password, out, err)


def _relay_until_exit(process: subprocess.Popen, password: bytearray, out: BinaryIO, err: BinaryIO) -> int:
    """process's stdout and stderr copied to out and err without the password, until it ends: its exit code."""
    _relay({process.stdout.fileno(): Scrubber(password, out), process.stderr.fileno(): Scrubber(password, err)})
    process.stdout.close()
    process.stderr.close()
    return process.wait()


def _run_without_stdin(argv: list[str], password: bytearray, out: BinaryIO, err: BinaryIO,
                       env: dict[str, str] | None) -> int:
    """argv with nothing on its stdin (/dev/null: never the agent's own input either), for a password in a file or
    from askpass."""
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=env)
    return _relay_until_exit(process, password, out, err)


def _run_at_prompt(argv: list[str], prompt: str, password: bytearray, out: BinaryIO, err: BinaryIO,
                   wait_s: float, env: dict[str, str] | None) -> int:
    """argv on a terminal of its own (programs like kinit read the password from their terminal, not stdin): the
    password is typed once, after prompt shows in its output. If prompt doesn't show within wait_s it is killed
    and nothing is typed; if it shows again after the password was typed (a wrong one), it is killed and the
    password is not typed twice."""
    pid, fd = pty.fork()
    if pid == 0:  # the child: the pty is its terminal, stdin, stdout and stderr
        try:
            os.execve(argv[0], argv, os.environ if env is None else env)
        finally:
            os._exit(127)
    scrubber = Scrubber(password, out)
    wanted, seen, typed = prompt.encode(), bytearray(), False
    deadline = time.monotonic() + wait_s
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while True:
                left = deadline - time.monotonic()
                if not typed and left <= 0:
                    os.kill(pid, signal.SIGKILL)
                    scrubber.flush()
                    os.waitpid(pid, 0)
                    err.write(f"{argv[0]} didn't ask with {prompt!r} within {wait_s:g} s: stopped it, and "
                              "nothing was typed\n".encode())
                    err.flush()
                    return 1
                if not selector.select(timeout=None if typed else left):
                    continue
                try:
                    chunk = os.read(fd, 65536)
                except OSError:  # EIO: it ended, and its terminal with it
                    chunk = b""
                if not chunk:
                    break
                scrubber.feed(chunk)
                seen += chunk
                if wanted in seen and typed:  # asked again: the password was wrong, and it would wait forever
                    os.kill(pid, signal.SIGKILL)
                    scrubber.flush()
                    os.waitpid(pid, 0)
                    err.write(f"{argv[0]} asked again with {prompt!r} (a wrong password?): stopped it\n".encode())
                    err.flush()
                    return 1
                if wanted in seen:
                    os.write(fd, password)
                    os.write(fd, b"\n")
                    typed = True
                    seen.clear()  # what follows is the command's own, looked at for a second prompt
                del seen[:max(0, len(seen) - len(wanted))]  # enough to find a prompt split across reads
        scrubber.flush()
    finally:
        os.close(fd)
    status = os.waitpid(pid, 0)[1]
    if not typed:
        err.write(f"{argv[0]} ended without asking with {prompt!r}: nothing was typed\n".encode())
        err.flush()
    code = os.waitstatus_to_exitcode(status)
    return code if code >= 0 else 128 - code  # killed by a signal: as a shell reports it


def run_commands(commands: list[list[str]], password: bytearray, mode: Mode, prompt: str, out: BinaryIO,
                 err: BinaryIO, prompt_wait_s: float = PROMPT_WAIT_S) -> int:
    """Each command in order (no shell, in this process's folder and environment), given the password as mode
    says, its output copied to out and err with the password removed. Stops at the first that fails: its exit
    code, else 0. In FILE mode the file is deleted when the last command ends, however it ends. A command with a
    sudo on this computer gets the password through sudo's askpass only, once, and /dev/null on its stdin."""
    path = ""
    try:
        if mode is Mode.FILE:
            # resolve_commands checked XDG_RUNTIME_DIR before the user was asked
            fd, path = tempfile.mkstemp(prefix="henchline-password-", dir=os.environ["XDG_RUNTIME_DIR"])  # 0600
            try:
                os.write(fd, password)  # the bytearray itself: a buffered writer would keep a copy
            finally:
                os.close(fd)
        for argv in commands:
            askpass = _Askpass(password) if uses_askpass(argv) else None
            env = askpass.env if askpass else None
            try:
                if mode is Mode.PROMPT:
                    code = _run_at_prompt(argv, prompt, password, out, err, prompt_wait_s, env)
                elif mode is Mode.FILE:
                    code = _run_without_stdin([part.replace(PLACEHOLDER, path) for part in argv], password, out,
                                              err, env)
                elif askpass:
                    code = _run_without_stdin(argv, password, out, err, env)
                else:
                    code = _run_with_stdin(argv, password, out, err)
            finally:
                if askpass:
                    askpass.close()
            if code:
                return code
        return 0
    finally:
        if path:  # the command may have deleted it itself
            Path(path).unlink(missing_ok=True)
