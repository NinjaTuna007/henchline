"""One-time passwords from the phone: an agent's command gets a password the agent never sees.

An agent that needs a password runs `handsfree password --for WHY -- COMMAND...`. That process (the agent's child,
with its environment and folder) writes a request into requests_folder() ($XDG_RUNTIME_DIR, a tmpfs: a sealed
password never reaches the disk), one private JSON file per request:

    {"id": "3f…", "asker": "Claude, in henchline", "folder": "/home/…", "for": "install foo",
     "commands": [["/usr/bin/sudo", "-S", "-k", "apt", "install", "foo"]], "writable": [[]], "mode": "stdin",
     "prompt": "", "pid": 4242, "created_at": 1766130000.0, "expires_at": 1766130300.0}

writable: per command, the paths it names that this user (and so the agent) could change. pid: the waiting
process; once it is gone the request is no longer waiting, so a card is never answered into nothing.

The call server lists the pending ones to a paired phone (`pending`) and stores the phone's answer in the same file
(`answer_sealed` or `refuse`). The answer is the password sealed to this computer's X25519 key (`seal`, which the
phone's PasswordSeal does byte for byte): only the waiting process, which holds host.x25519, can open it. It takes
the answer (`wait_for_answer`), deletes the file, opens the seal, and runs the commands itself (`run_commands`),
giving them the password on stdin, in a file, or at a terminal prompt. The agent gets their output with the
password replaced by REMOVED.

The seal is eph_pub(32) || nonce(12) || AES-256-GCM ciphertext and tag. Its key is HKDF-SHA256 over the X25519
shared secret, salt eph_pub || host_pub, info SEAL_INFO. Its associated data (`aad_of`) is the request id and the
SHA-256 of the canonical JSON of the commands, folder, mode and prompt, so a seal opens only for the request and
exactly what its card showed.
"""

from __future__ import annotations

import enum
import hashlib
import os
import pty
import re
import secrets
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import BinaryIO, Callable

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from call.canonical import canonical_json
from voice.state import read_json, write_json

LIFETIME_S = 300  # the card and the password both: an unanswered request is gone after five minutes
ANSWER_GRACE_S = 2  # the waiting process looks once more after expiry: an answer stored in the last second counts
HOST_KEY_NAME = "host.x25519"  # beside host.json's key_file (host.ed25519)
SEAL_INFO = b"henchline password v1"
EPHEMERAL_BYTES, NONCE_BYTES, TAG_BYTES = 32, 12, 16
MAX_PASSWORD_BYTES = 1024
MIN_SEALED_BYTES = EPHEMERAL_BYTES + NONCE_BYTES + 1 + TAG_BYTES  # a password of one byte: an empty one is refused
MAX_SEALED_BYTES = EPHEMERAL_BYTES + NONCE_BYTES + MAX_PASSWORD_BYTES + TAG_BYTES
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
PLACEHOLDER = "{password_file}"  # in --file mode, replaced in every argument by the password file's path
REMOVED = b"[password removed]"
PROMPT_WAIT_S = 30  # --prompt: how long the command has to show its prompt before it is killed


class Mode(enum.StrEnum):
    """How the commands get the password: STDIN, the password and a newline on their standard input; FILE, a
    private file whose path replaces PLACEHOLDER; PROMPT, typed once at a terminal prompt (a pty)."""
    STDIN = "stdin"
    FILE = "file"
    PROMPT = "prompt"


class Refused(Exception):
    """The request can't go ahead: the message says why, for the agent to read."""


# ---- this computer's X25519 key ----------------------------------------------------------------------------------

def host_key_path(key_file: Path) -> Path:
    """host.x25519, beside host.json's key_file."""
    return key_file.with_name(HOST_KEY_NAME)


def load_host_key(path: Path) -> X25519PrivateKey:
    """The raw 32-byte private key at path, which must be readable by this user only. FileNotFoundError when it
    isn't there; ValueError when it is open to others or isn't a key."""
    if path.stat().st_mode & 0o077:
        raise ValueError(f"{path} must be mode 0600")
    raw = path.read_bytes()
    if len(raw) != 32:
        raise ValueError(f"{path} is not a raw X25519 private key")
    return X25519PrivateKey.from_private_bytes(raw)


def load_or_create_host_key(path: Path) -> X25519PrivateKey:
    """load_host_key, made (0600) the first time: the call server does this as it starts, so the key is in its
    signed descriptor (password_key) before any request needs it."""
    try:
        return load_host_key(path)
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = X25519PrivateKey.generate()
    raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                            serialization.NoEncryption())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(raw)
    return key


def public_bytes(key: X25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


# ---- the seal ----------------------------------------------------------------------------------------------------

def aad_of(request_id: str, commands: list[list[str]], folder: str, mode: Mode, prompt: str) -> bytes:
    """The seal's associated data: the request id's ASCII, then the raw SHA-256 of the RFC 8785 JSON of
    {"commands", "folder", "mode", "prompt"}, as the card showed them."""
    shown = {"commands": commands, "folder": folder, "mode": mode.value, "prompt": prompt}
    return request_id.encode("ascii") + hashlib.sha256(canonical_json(shown)).digest()


def _seal_key(shared: bytes, ephemeral_public: bytes, host_public: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=ephemeral_public + host_public,
                info=SEAL_INFO).derive(shared)


def seal(host_public: bytes, password: bytes, aad: bytes, ephemeral: X25519PrivateKey | None = None,
         nonce: bytes | None = None) -> bytes:
    """The phone's side (PasswordSeal), for tests and the shared vectors: password sealed to host_public.
    ephemeral and nonce are fresh unless given (only a fixed vector gives them)."""
    ephemeral = ephemeral or X25519PrivateKey.generate()
    nonce = nonce or secrets.token_bytes(NONCE_BYTES)
    ephemeral_public = public_bytes(ephemeral)
    key = _seal_key(ephemeral.exchange(X25519PublicKey.from_public_bytes(host_public)), ephemeral_public,
                    host_public)
    encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(aad)
    body = encryptor.update(password) + encryptor.finalize()
    return ephemeral_public + nonce + body + encryptor.tag


def open_sealed(host_key: X25519PrivateKey, sealed: bytes, aad: bytes) -> bytearray:
    """The password in a seal made for host_key and aad, in a bytearray the caller overwrites once it is used.
    ValueError when the seal is malformed, for another key, or for other associated data."""
    if not MIN_SEALED_BYTES <= len(sealed) <= MAX_SEALED_BYTES:
        raise ValueError(f"a sealed password is {MIN_SEALED_BYTES}..{MAX_SEALED_BYTES} bytes")
    ephemeral_public = sealed[:EPHEMERAL_BYTES]
    nonce = sealed[EPHEMERAL_BYTES:EPHEMERAL_BYTES + NONCE_BYTES]
    body, tag = sealed[EPHEMERAL_BYTES + NONCE_BYTES:-TAG_BYTES], sealed[-TAG_BYTES:]
    key = _seal_key(host_key.exchange(X25519PublicKey.from_public_bytes(ephemeral_public)), ephemeral_public,
                    public_bytes(host_key))
    decryptor = Cipher(algorithms.AES(key), modes.GCM(nonce, tag)).decryptor()
    decryptor.authenticate_additional_data(aad)
    # Decrypted into a buffer this code owns, so it can be overwritten; AESGCM.decrypt would return immutable bytes
    password = bytearray(len(body) + 15)  # update_into wants room for a block more than it writes
    try:
        written = decryptor.update_into(body, password)
        decryptor.finalize()
    except Exception:
        wipe(password)
        raise ValueError("the sealed password doesn't open with this computer's key for this request") from None
    password[written:] = b""
    return password


def wipe(buffer: bytearray) -> None:
    buffer[:] = bytes(len(buffer))


# ---- the requests, as files the waiting process and the call server share ----------------------------------------

def requests_folder() -> Path:
    """Where the requests are kept: $XDG_RUNTIME_DIR/henchline/password-requests, private to this user. RuntimeError
    when XDG_RUNTIME_DIR isn't set (a session without systemd's user runtime folder): nothing is asked then."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if not runtime or not os.path.isdir(runtime):
        raise RuntimeError("XDG_RUNTIME_DIR isn't set, so password requests have no private place in memory")
    folder = Path(runtime) / "henchline/password-requests"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


def _path_of(request_id: str) -> Path:
    if not REQUEST_ID.fullmatch(request_id):
        raise ValueError("not a password request id")
    return requests_folder() / f"{request_id}.json"


def register(*, asker: str, folder: str, why: str, commands: list[list[str]], writable: list[list[str]], mode: Mode,
             prompt: str, now: float) -> str:
    """A new pending request, waited for by this process: its id. asker: the agent as the crew names it ("Claude,
    in henchline"). folder: where the commands run. commands: as `prepare` returned them; writable: as
    `writable_paths` found them."""
    request_id = secrets.token_hex(16)
    write_json(_path_of(request_id), {"id": request_id, "asker": asker, "folder": folder, "for": why,
                                      "commands": commands, "writable": writable, "mode": mode.value,
                                      "prompt": prompt, "pid": os.getpid(), "created_at": now,
                                      "expires_at": now + LIFETIME_S}, private=True)
    return request_id


def forget(request_id: str) -> None:
    _path_of(request_id).unlink(missing_ok=True)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # someone else's process has that number now: not ours, so ours is gone
        return False
    return True


def _waiting(record: dict, now: float) -> bool:
    """Whether a request's record still waits for an answer: not answered, not expired, and its process still
    there to take the answer (an agent's tool timeout may have killed it)."""
    return ("sealed" not in record and "refused" not in record and now < record["expires_at"]
            and _alive(record["pid"]))


def _open_request(request_id: str, now: float) -> dict | None:
    """The request if it waits for an answer now (known, not answered, not expired), else None."""
    try:
        record = read_json(_path_of(request_id))
    except ValueError:
        return None
    return record if record and _waiting(record, now) else None


def pending(now: float) -> list[dict]:
    """The requests waiting for an answer, oldest first, as the phone lists them. An expired one whose process is
    gone (killed before it could clean up, even by SIGKILL), or a file that isn't a request, is deleted here."""
    found = []
    for path in requests_folder().glob("*.json"):
        record = read_json(path)
        if ("expires_at" not in record or now >= record["expires_at"] + ANSWER_GRACE_S
                or not _alive(record["pid"])):
            path.unlink(missing_ok=True)
        elif _waiting(record, now):
            found.append(record)
    found.sort(key=lambda r: r["created_at"])
    return [{"id": r["id"], "asker": r["asker"], "folder": r["folder"], "for": r["for"], "commands": r["commands"],
             "writable": r["writable"], "mode": r["mode"], "prompt": r["prompt"], "expires_at": r["expires_at"]}
            for r in found]


def _answer(request_id: str, fields: dict, now: float) -> bool:
    # One answer per request: the call server runs this on its one event loop, so nothing answers in between the
    # read and the write
    record = _open_request(request_id, now)
    if record is None:
        return False
    write_json(_path_of(request_id), {**record, **fields}, private=True)
    return True


def answer_sealed(request_id: str, sealed: bytes, now: float) -> bool:
    """The phone's sealed password, kept for the waiting process. False when the request isn't waiting (unknown,
    answered or expired); ValueError when the seal's length can't be one of a password (empty, or too long)."""
    if not MIN_SEALED_BYTES <= len(sealed) <= MAX_SEALED_BYTES:
        raise ValueError(f"a sealed password is {MIN_SEALED_BYTES}..{MAX_SEALED_BYTES} bytes")
    return _answer(request_id, {"sealed": sealed.hex()}, now)


def refuse(request_id: str, now: float) -> bool:
    """The user said no. False when the request isn't waiting."""
    return _answer(request_id, {"refused": True}, now)


class Outcome(enum.Enum):
    SEALED = "sealed"
    REFUSED = "refused"
    EXPIRED = "expired"
    GONE = "gone"  # its file was deleted under it


def wait_for_answer(request_id: str, clock: Callable[[], float] = time.time,
                    sleep: Callable[[float], None] = time.sleep) -> tuple[Outcome, bytes]:
    """Wait for the phone: (SEALED, the seal) or (REFUSED | EXPIRED | GONE, b""). The caller deletes the request
    (forget) once this returns, or if it is interrupted."""
    while True:
        record = read_json(_path_of(request_id))
        if not record:
            return Outcome.GONE, b""
        if "sealed" in record:
            return Outcome.SEALED, bytes.fromhex(record["sealed"])
        if "refused" in record:
            return Outcome.REFUSED, b""
        if clock() >= record["expires_at"] + ANSWER_GRACE_S:
            return Outcome.EXPIRED, b""
        sleep(1)


# ---- running the commands ----------------------------------------------------------------------------------------

def prepare(commands: list[list[str]], mode: Mode, search_path: str | None) -> list[list[str]]:
    """The commands as they will be shown on the card and run: each program by its absolute path (resolve_program).
    Refused, before anyone is asked, when a command is empty, when a `sudo -S` could skip reading the password
    (no -k), or in FILE mode when there is no XDG_RUNTIME_DIR for the file or a command has no PLACEHOLDER."""
    if not commands or not all(commands):
        raise Refused("each command needs at least its program")
    if mode is Mode.FILE:
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        if not runtime or not os.path.isdir(runtime):
            raise Refused("XDG_RUNTIME_DIR isn't set, so there is no private place for the password file")
        if not all(any(PLACEHOLDER in part for part in argv) for argv in commands):
            raise Refused(f"--file puts the password file's path where {PLACEHOLDER} is, and a command has none")
    resolved = [[resolve_program(argv[0], search_path), *argv[1:]] for argv in commands]
    for argv in resolved:
        if _sudo_may_skip_stdin(argv):
            raise Refused("sudo -S without -k may use its cached credentials and not read the password, which would "
                          "then go to the command it runs: add -k (sudo -S -k ...)")
    return resolved


SUDO_VALUED = {"-u", "-g", "-p", "-C", "-D", "-h", "-R", "-T", "-U", "-r", "-t"}  # sudo options that take a value


def _sudo_may_skip_stdin(argv: list[str]) -> bool:
    """argv is sudo reading the password from stdin (-S) without -k: with credentials cached from an earlier sudo
    (the first of several --and commands, for one) it reads nothing, and the password reaches the command."""
    if Path(argv[0]).name != "sudo":
        return False
    stdin = reset = False
    at = 1
    while at < len(argv) and argv[at].startswith("-") and argv[at] != "--":
        word = argv[at]
        if word.startswith("--"):
            stdin |= word == "--stdin"
            reset |= word == "--reset-timestamp"
        else:
            for j, letter in enumerate(word[1:], 1):
                stdin |= letter == "S"
                reset |= letter == "k"
                if f"-{letter}" in SUDO_VALUED:
                    at += j == len(word) - 1  # its value is the next word, unless it was attached
                    break
        at += 1
    return stdin and not reset


def resolve_program(name: str, search_path: str | None) -> str:
    """The absolute path of the program a command names, as found (its links not followed, so a multi-call binary
    still sees the name it was run by): what is shown on the card and run. Refused when it isn't found, or when
    this user could change it or what its links lead to (the file, or any folder above it, writable): another
    program of the user's could then swap it for one that keeps the password."""
    found = name if "/" in name else shutil.which(name, path=search_path)
    if not found or not os.path.isfile(found) or not os.access(found, os.X_OK):
        raise Refused(f"{name}: no such program")
    shown = os.path.abspath(found)
    hop = Path(shown)
    for _ in range(40):  # each link on the way, as the kernel follows them (40: its own limit)
        if (place := _writable_place(hop)) is not None:
            raise Refused(f"{shown}: not run with a password, since you can change {place} (use a program that "
                          "only root can change)")
        if not hop.is_symlink():
            return shown
        hop = Path(os.path.normpath(hop.parent / hop.readlink()))
    raise Refused(f"{shown}: too many links")


def _writable_place(path: Path) -> Path | None:
    """path itself or the nearest folder above it that this user can write, else None."""
    # A link's own mode is always rwx: what counts is its target (followed here) and its folder (a parent below)
    return next((place for place in (path, *path.parents) if os.access(place, os.W_OK)), None)


def writable_paths(commands: list[list[str]], folder: str) -> list[list[str]]:
    """Per command, the arguments after the program that name an existing file or folder this user could change
    (it or a folder above it is writable), relative ones from folder: a script or playbook the agent could edit
    runs with the password too, so the card says so. "--opt=PATH" counts by its PATH."""
    found = []
    for argv in commands:
        mine = []
        for word in argv[1:]:
            candidate = word.split("=", 1)[1] if word.startswith("-") and "=" in word else word
            if not candidate or candidate.startswith("-") or PLACEHOLDER in candidate:
                continue
            path = Path(folder, candidate)
            if os.path.lexists(path) and _writable_place(Path(os.path.abspath(path))) is not None:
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


def _run_with_file(argv: list[str], path: str, password: bytearray, out: BinaryIO, err: BinaryIO) -> int:
    process = subprocess.Popen([part.replace(PLACEHOLDER, path) for part in argv], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return _relay_until_exit(process, password, out, err)


def _run_at_prompt(argv: list[str], prompt: str, password: bytearray, out: BinaryIO, err: BinaryIO,
                   wait_s: float) -> int:
    """argv on a terminal of its own (programs like kinit read the password from their terminal, not stdin): the
    password is typed once, after prompt shows in its output. If prompt doesn't show within wait_s it is killed
    and nothing is typed; if it shows again after the password was typed (a wrong one), it is killed and the
    password is not typed twice."""
    pid, fd = pty.fork()
    if pid == 0:  # the child: the pty is its terminal, stdin, stdout and stderr
        try:
            os.execv(argv[0], argv)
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
    code, else 0. In FILE mode the file is deleted when the last command ends, however it ends."""
    path = ""
    try:
        if mode is Mode.FILE:
            # prepare checked XDG_RUNTIME_DIR before the user was asked
            fd, path = tempfile.mkstemp(prefix="henchline-password-", dir=os.environ["XDG_RUNTIME_DIR"])  # 0600
            try:
                os.write(fd, password)  # the bytearray itself: a buffered writer would keep a copy
            finally:
                os.close(fd)
        for argv in commands:
            if mode is Mode.STDIN:
                code = _run_with_stdin(argv, password, out, err)
            elif mode is Mode.FILE:
                code = _run_with_file(argv, path, password, out, err)
            else:
                code = _run_at_prompt(argv, prompt, password, out, err, prompt_wait_s)
            if code:
                return code
        return 0
    finally:
        if path:  # the command may have deleted it itself
            Path(path).unlink(missing_ok=True)
