"""One-time password requests, as files `handsfree password` and the call server share.

An agent that needs a password runs `handsfree password --for WHY -- COMMAND...`. That process (the agent's child,
with its environment and folder) writes a request into requests_folder() ($XDG_RUNTIME_DIR, a tmpfs: a sealed
password never reaches the disk), one private JSON file per request:

    {"id": "3f…", "asker": "Claude, in henchline", "folder": "/home/…", "for": "install foo",
     "commands": [["/usr/bin/sudo", "-S", "-k", "apt", "install", "foo"]], "writable": [[]], "mode": "stdin",
     "prompt": "", "pid": 4242, "created_at": 1766130000.0, "expires_at": 1766130300.0}

writable: per command, the paths it names that this user (and so the agent) could change. pid: the waiting
process; once it is gone the request is no longer waiting, so a card is never answered into nothing.

The call server lists the waiting ones to a paired phone (`pending`) and stores the phone's answer in the same file
(`answer_sealed` or `refuse`): the password sealed to this computer's key (call/password_seal.py), which only the
waiting process can open. That process takes the answer (`wait_for_answer`), deletes the file, opens the seal and
runs the commands (call/password_commands.py).
"""

from __future__ import annotations

import enum
import os
import re
import secrets
import time
from pathlib import Path
from typing import Callable

from voice.state import read_json, write_json

LIFETIME_S = 300  # the card and the password both: an unanswered request is gone after five minutes
ANSWER_GRACE_S = 2  # the waiting process looks once more after expiry: an answer stored in the last second counts
REQUEST_ID = re.compile(r"[0-9a-f]{32}")


class Mode(enum.StrEnum):
    """How the commands get the password: STDIN, the password and a newline on their standard input; FILE, a
    private file whose path replaces PLACEHOLDER; PROMPT, typed once at a terminal prompt (a pty)."""
    STDIN = "stdin"
    FILE = "file"
    PROMPT = "prompt"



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
    in henchline"). folder: where the commands run. commands: as `resolve_commands` returned them; writable: as
    password_commands.writable_paths found them."""
    request_id = secrets.token_hex(16)
    write_json(_path_of(request_id), {"id": request_id, "asker": asker, "folder": folder, "for": why,
                                      "commands": commands, "writable": writable, "mode": mode.value,
                                      "prompt": prompt, "pid": os.getpid(), "created_at": now,
                                      "expires_at": now + LIFETIME_S}, private=True)
    return request_id


def delete(request_id: str) -> None:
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
    from call.password_seal import MAX_SEALED_BYTES, MIN_SEALED_BYTES  # here: that module imports this one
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
    (delete) once this returns, or if it is interrupted."""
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
