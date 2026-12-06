"""Drive Grok Build over ACP, on stdio, instead of reading its screen.

`grok agent stdio` speaks newline JSON-RPC. A deploy starts this file in a tmux
pane: it opens a session, sends the ask as one prompt (quotes and backticks
stay in the JSON), and prints the thought, tool, and reply events. Later words
for that pane arrive on its unix socket, one JSON object `{"text": "..."}`.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from types import FrameType

STATE_DIR = Path.home() / ".local/state/ptt/grok-acp"
SCRIPT = Path(__file__).resolve()
# ACP method-not-found. Anything but a permission request is answered with this so the turn cannot sit forever.
NOT_HANDLED = -32601
ALLOW = ("allow_once", "allow_always")


def trusted_folders() -> list[Path]:
    """Folders Grok Build already trusts. A deploy never answers the trust question."""
    try:
        data = tomllib.loads((Path.home() / ".grok/trusted_folders.toml").read_text())
    except (OSError, ValueError):
        return []
    folders = data.get("folders") if isinstance(data, dict) else None
    if not isinstance(folders, dict):
        return []
    return [Path(path) for path, row in folders.items()
            if isinstance(row, dict) and row.get("trusted") is True]


def driver_argv(folder: Path, ask_file: Path, sock: Path, always_approve: bool) -> list[str]:
    """The tmux argv: this file, the ask already written, the socket, and the approval flag the boss was given."""
    argv = [sys.executable, str(SCRIPT), "--cwd", str(folder), "--ask-file", str(ask_file), "--socket", str(sock)]
    if always_approve:
        argv.append("--always-approve")
    return argv


def pane_socket(pane: str) -> Path | None:
    """The socket for that tmux pane, written when the driver started. None when this pane isn't one."""
    path = STATE_DIR / "panes" / pane
    try:
        sock = Path(path.read_text().splitlines()[0].strip())
    except (OSError, IndexError):
        return None
    return sock if sock.exists() else None


def is_driver_pane(pane: str) -> bool:
    """Whether that tmux pane runs a driver (a Grok helper), by the record its launch wrote: the driver named
    there must still be running. A killed driver leaves its record behind and tmux hands the pane id out again,
    so the record alone would make a Grok chat later started in that pane look like a helper."""
    try:
        lines = (STATE_DIR / "panes" / pane).read_text().splitlines()
    except OSError:
        return False
    if len(lines) < 2:  # no pid: tmux couldn't say it at launch, or written before it was kept. Believed
        return bool(lines)
    try:
        command = Path(f"/proc/{int(lines[1])}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False
    return SCRIPT.name.encode() in command


def record_pane_socket(pane: str, sock: Path, driver_pid: int) -> None:
    """Note that pane's driver: its socket on the first line, its pid on the second. driver_pid 0: not known
    (tmux couldn't be asked), and no pid line is written; is_driver_pane then goes by the record alone."""
    dest = STATE_DIR / "panes"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / pane).write_text(f"{sock}\n{driver_pid}\n" if driver_pid else f"{sock}\n")


def forget_pane(pane: str) -> None:
    (STATE_DIR / "panes" / pane).unlink(missing_ok=True)


def send_prompt(pane: str, text: str) -> str:
    """Queue `text` on that pane's driver. "" once it has accepted the text, otherwise why not."""
    if not text:
        return "nothing to send"
    sock = pane_socket(pane)
    if sock is None:
        return ("that grok helper has no session to send it to" if not is_driver_pane(pane)
                else "that grok helper's session is gone")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(str(sock))
            conn.sendall((json.dumps({"text": text}) + "\n").encode())
            got = conn.recv(256)
    except TimeoutError:
        return "the grok helper didn't answer in time"
    except OSError as exc:
        return f"couldn't reach the grok helper ({exc.strerror or exc})"
    try:
        body = json.loads(got.decode() or "{}")
    except ValueError:
        return "the grok helper answered something that isn't JSON"
    if isinstance(body, dict) and body.get("ok") is True:
        return ""
    why = body.get("why") if isinstance(body, dict) else ""
    return str(why or "the grok helper refused it")


class AcpClient:
    """One `grok agent stdio` process. `call` is a request. `prompt` runs until that request returns."""

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.session_id = ""
        self.failure = ""
        self._next = 0
        self._pending: dict[int, dict] = {}
        self._lock = threading.Lock()
        self._requests: queue.Queue[dict] = queue.Queue()
        self._notes: queue.Queue[dict] = queue.Queue()
        threading.Thread(target=self._read, name="grok-acp", daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("method") and "id" in msg:
                self._requests.put(msg)
            elif "id" in msg:
                with self._lock:
                    self._pending[msg["id"]] = msg
            else:
                self._notes.put(msg)

    def _send(self, payload: dict) -> None:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write(json.dumps(payload) + "\n")
            self.proc.stdin.flush()
        except BrokenPipeError:
            pass  # grok is already gone; call() reports the exit code instead of a timeout

    def _call_id(self, method: str, params: dict) -> int:
        self._next += 1
        ident = self._next
        self._send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        return ident

    def call(self, method: str, params: dict, timeout: float) -> dict:
        ident = self._call_id(method, params)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                got = self._pending.pop(ident, None)
            if got is not None:
                return got
            if self.proc.poll() is not None:
                break
            time.sleep(0.05)
        return {}

    def open(self, cwd: str, always_approve: bool) -> str:
        """Initialize and open a session. The session id, or "" and `failure` says why."""
        # Henchline does not serve ACP's filesystem or terminal requests. Saying so keeps Grok from asking.
        init = self.call("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
        }, timeout=20)
        why = self._rpc_why(init, "initialize")
        if why:
            self.failure = why
            return ""
        opened = self.call("session/new", {
            "cwd": cwd, "mcpServers": [], "_meta": {"yoloMode": True} if always_approve else {},
        }, timeout=40)
        why = self._rpc_why(opened, "session/new")
        if why:
            self.failure = why
            return ""
        self.session_id = str((opened.get("result") or {}).get("sessionId") or "")
        if not self.session_id:
            self.failure = "session/new returned no session id"
        return self.session_id

    def _rpc_why(self, reply: dict, method: str) -> str:
        """Why that reply is not a result. "" when it is one."""
        if not reply:
            # call() returns {} both when the wait ran out and when grok had already exited.
            code = self.proc.poll()
            if code is not None:
                return f"grok exited ({code})"
            return f"{method} timed out"
        error = reply.get("error")
        if error:
            message = error.get("message") if isinstance(error, dict) else ""
            return str(message or error)
        if "result" not in reply:
            return f"{method} returned no result"
        return ""

    def _reply(self, request: dict, result: dict | None = None, error: str = "") -> None:
        if error:
            self._send({"jsonrpc": "2.0", "id": request["id"], "error": {"code": NOT_HANDLED, "message": error}})
        else:
            self._send({"jsonrpc": "2.0", "id": request["id"], "result": result or {}})

    def answer(self, request: dict) -> str:
        """Answer one request Grok made. The kind that was allowed, "refused", or "not handled"."""
        method = request.get("method")
        if method != "session/request_permission":
            self._reply(request, error=f"method not handled: {method}")
            return "not handled"
        options = (request.get("params") or {}).get("options") or []
        # ALLOW is in preference order: allow_once before allow_always, even when always is listed first.
        option = None
        for kind in ALLOW:
            option = next((row for row in options if isinstance(row, dict) and row.get("kind") == kind), None)
            if option:
                break
        if not option or "optionId" not in option:
            self._reply(request, result={"outcome": {"outcome": "cancelled"}})
            return "refused"
        self._reply(request, result={"outcome": {"outcome": "selected", "optionId": option["optionId"]}})
        return str(option.get("kind"))

    def prompt(self, text: str, on_note: Callable[[dict], None]) -> dict:
        """Send one prompt. `on_note` sees each notification. The prompt's result, or {} if grok has exited."""
        ident = self._call_id("session/prompt", {
            "sessionId": self.session_id, "prompt": [{"type": "text", "text": text}],
        })
        while True:
            # A request left unanswered (an fs read, a permission) blocks the turn, so these go out first.
            while True:
                try:
                    request = self._requests.get_nowait()
                except queue.Empty:
                    break
                chosen = self.answer(request)
                on_note({**request, "chosen": chosen})
            with self._lock:
                done = self._pending.pop(ident, None)
            if done is not None:
                # Updates can arrive in the same breath as the result. Show the ones already queued.
                while True:
                    try:
                        on_note(self._notes.get_nowait())
                    except queue.Empty:
                        break
                return done
            # The process is gone: waiting on another line would never end.
            if self.proc.poll() is not None:
                return {}
            try:
                on_note(self._notes.get(timeout=0.1))
            except queue.Empty:
                continue


def print_update(msg: dict) -> None:
    """One ACP notification, as a line on the pane. Message text is written as Grok sent it."""
    if msg.get("method") == "session/request_permission":
        title = ((msg.get("params") or {}).get("toolCall") or {}).get("title") or "a tool"
        chosen = msg.get("chosen") or "refused"
        print(f"\n[permission {chosen}] {title}", flush=True)
        return
    if msg.get("method") != "session/update":
        return
    update = (msg.get("params") or {}).get("update") or {}
    kind = update.get("sessionUpdate")
    if kind == "agent_message_chunk":
        print((update.get("content") or {}).get("text") or "", end="", flush=True)
    elif kind == "agent_thought_chunk":
        text = (update.get("content") or {}).get("text") or ""
        if text.strip():
            print(f"\n[thought] {text}", flush=True)
    elif kind == "tool_call":
        print(f"\n[tool] {update.get('title') or update.get('kind') or 'tool'}", flush=True)


def _listen(server: socket.socket, prompts: queue.Queue[str], stopped: threading.Event,
            grok: subprocess.Popen) -> None:
    """Accept `{"text": "..."}` and queue it. ok only while grok is still running."""
    while not stopped.is_set():
        try:
            conn, _addr = server.accept()
        except OSError:
            return
        try:
            data = b""
            while b"\n" not in data and len(data) < 1_000_000:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            text = ""
            try:
                body = json.loads(data.decode() or "{}")
                text = body.get("text") if isinstance(body, dict) else ""
            except ValueError:
                text = ""
            # Checked here, not only in the turn loop: a prompt accepted after grok died was reported as delivered.
            if not (isinstance(text, str) and text) or stopped.is_set() or grok.poll() is not None:
                why = "grok has exited" if stopped.is_set() or grok.poll() is not None else "empty"
                conn.sendall((json.dumps({"ok": False, "why": why}) + "\n").encode())
            else:
                prompts.put(text)
                conn.sendall(b'{"ok":true}\n')
        finally:
            conn.close()


def _drop_runtime(sock: Path, ask_file: Path, incoming: socket.socket | None) -> None:
    """The socket, the ask file, and this pane's record. tmux reuses pane ids, so a dead one must not keep them."""
    if incoming is not None:
        try:
            incoming.close()
        except OSError:
            pass
    sock.unlink(missing_ok=True)
    ask_file.unlink(missing_ok=True)
    pane = os.environ.get("TMUX_PANE", "")
    if pane:
        forget_pane(pane)


def run_driver(cwd: str, ask_file: Path, sock: Path, always_approve: bool) -> int:
    """The pane process. Stays up for later prompts until grok exits."""
    command = ["grok", "agent", *(["--always-approve"] if always_approve else []), "stdio"]
    grok = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        cwd=cwd, text=True, bufsize=1,
    )

    def _stop(_signum: int, _frame: FrameType | None) -> None:
        if grok.poll() is None:
            grok.terminate()
        raise SystemExit(0)

    # signal() is only allowed on the main thread. A test can drive the driver beside it.
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGHUP, _stop)
    client = AcpClient(grok)
    incoming: socket.socket | None = None
    stopped = threading.Event()
    try:
        session = client.open(cwd, always_approve)
        if not session:
            print(client.failure or "grok ACP didn't open a session", flush=True)
            grok.kill()
            return 1
        if grok.poll() is not None:
            print(f"grok exited ({grok.returncode}) before the ask", flush=True)
            return 1 if grok.returncode is None else grok.returncode
        prompts: queue.Queue[str] = queue.Queue()
        sock.parent.mkdir(parents=True, exist_ok=True)
        if sock.exists():
            sock.unlink()
        incoming = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        incoming.bind(str(sock))
        incoming.listen(4)
        threading.Thread(target=_listen, args=(incoming, prompts, stopped, grok), name="grok-acp-socket",
                         daemon=True).start()
        print(f"grok ACP session {session}", flush=True)
        try:
            prompts.put(ask_file.read_text())
        except OSError as exc:
            print(f"couldn't read the ask ({exc})", flush=True)
            grok.kill()
            return 1
        while True:
            try:
                text = prompts.get(timeout=0.5)
            except queue.Empty:
                text = ""
            # Waking on a timer, not only on the next prompt: otherwise the listener keeps saying ok after grok dies.
            if grok.poll() is not None:
                stopped.set()
                print(f"grok exited ({grok.returncode})", flush=True)
                return 1 if grok.returncode is None else grok.returncode
            if not text:
                continue
            print("\n---", flush=True)
            result = client.prompt(text, print_update)
            if grok.poll() is not None and not result:
                stopped.set()
                print(f"grok exited ({grok.returncode}) during the turn", flush=True)
                return 1 if grok.returncode is None else grok.returncode
            stop = (result.get("result") or {}).get("stopReason") or "no result"
            print(f"\n[turn] {stop}", flush=True)
    finally:
        stopped.set()
        _drop_runtime(sock, ask_file, incoming)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="grok_acp.py")
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--ask-file", required=True, type=Path)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--always-approve", action="store_true")
    args = parser.parse_args(argv)
    return run_driver(args.cwd, args.ask_file, args.socket, args.always_approve)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
