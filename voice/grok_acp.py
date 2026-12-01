"""Drive Grok Build over ACP, on stdio, instead of reading its screen.

`grok agent stdio` speaks newline JSON-RPC. A deploy starts this file in a tmux
pane: it opens a session, sends the ask as one prompt (quotes and backticks
stay in the JSON), and prints the thought, tool, and reply events. Later words
for that pane arrive on its unix socket, one JSON object `{"text": "..."}`.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import socket
import subprocess
import threading
import time
import tomllib
from pathlib import Path

ROOT = Path.home() / ".local/state/ptt/grok-acp"
SCRIPT = Path(__file__).resolve()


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


def command(folder: Path, ask_file: Path, sock: Path) -> list[str]:
    """The tmux argv: this file, the ask already written, the socket it will listen on."""
    return [os.environ.get("GROK_ACP_PYTHON", "python3"), str(SCRIPT),
            "--cwd", str(folder), "--ask-file", str(ask_file), "--socket", str(sock)]


def pane_socket(pane: str) -> Path | None:
    """The socket for that tmux pane, written when the driver started. None when this pane isn't one."""
    path = ROOT / "panes" / pane
    try:
        sock = Path(path.read_text().strip())
    except OSError:
        return None
    return sock if sock.exists() else None


def remember_pane(pane: str, sock: Path) -> None:
    dest = ROOT / "panes"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / pane).write_text(str(sock))


def deliver(pane: str, text: str) -> bool:
    """Queue `text` on that pane's driver. True once the driver has accepted it, not once the turn ends."""
    sock = pane_socket(pane)
    if sock is None or not text:
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(str(sock))
            conn.sendall((json.dumps({"text": text}) + "\n").encode())
            got = conn.recv(256)
    except OSError:
        return False
    try:
        return json.loads(got.decode() or "{}").get("ok") is True
    except ValueError:
        return False


class Client:
    """One `grok agent stdio` process. `call` is a request. `prompt` runs until that request returns."""

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.session_id = ""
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

    def _send(self, method: str, params: dict) -> int:
        assert self.proc.stdin is not None
        self._next += 1
        ident = self._next
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        return ident

    def call(self, method: str, params: dict, timeout: float) -> dict:
        ident = self._send(method, params)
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

    def open(self, cwd: str) -> str:
        """Initialize and open a session. The session id, or "" when Grok didn't return one."""
        init = self.call("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": True},
        }, timeout=20)
        if "result" not in init:
            return ""
        opened = self.call("session/new", {
            "cwd": cwd, "mcpServers": [], "_meta": {"yoloMode": True},
        }, timeout=40)
        self.session_id = str((opened.get("result") or {}).get("sessionId") or "")
        return self.session_id

    def _allow(self, request: dict) -> None:
        """A permission request on an always-approve session: allow this once, so the turn isn't stuck."""
        assert self.proc.stdin is not None
        options = (request.get("params") or {}).get("options") or []
        option = next((row for row in options if isinstance(row, dict) and row.get("kind") == "allow_once"), None)
        if option is None and options and isinstance(options[0], dict):
            option = options[0]
        if not option or "optionId" not in option:
            return
        self.proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": request["id"],
            "result": {"outcome": {"outcome": "selected", "optionId": option["optionId"]}},
        }) + "\n")
        self.proc.stdin.flush()

    def prompt(self, text: str, on_note) -> dict:
        """Send one prompt. `on_note` sees each notification, including a permission request. The prompt's result."""
        ident = self._send("session/prompt", {
            "sessionId": self.session_id, "prompt": [{"type": "text", "text": text}],
        })
        while True:
            while True:
                try:
                    request = self._requests.get_nowait()
                except queue.Empty:
                    break
                if request.get("method") == "session/request_permission":
                    self._allow(request)
                    on_note(request)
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
            if self.proc.poll() is not None:
                return {}
            try:
                on_note(self._notes.get(timeout=0.1))
            except queue.Empty:
                continue


def show(msg: dict) -> None:
    """One ACP notification, as a line on the pane. Message text is written as Grok sent it."""
    if msg.get("method") == "session/request_permission":
        title = ((msg.get("params") or {}).get("toolCall") or {}).get("title") or "a tool"
        print(f"\n[permission asked, allowed once] {title}", flush=True)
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


def _listen(server: socket.socket, prompts: queue.Queue[str]) -> None:
    """Accept `{"text": "..."}` and queue it. The answer is only that it was queued."""
    while True:
        conn, _addr = server.accept()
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
            if isinstance(text, str) and text:
                prompts.put(text)
                conn.sendall(b'{"ok":true}\n')
            else:
                conn.sendall(b'{"ok":false}\n')
        finally:
            conn.close()


def serve(cwd: str, ask_file: Path, sock: Path) -> int:
    """The pane process. 0 after the session is open; the process then stays up for later prompts."""
    grok = subprocess.Popen(
        ["grok", "agent", "--always-approve", "stdio"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        cwd=cwd, text=True, bufsize=1,
    )
    def _stop(_signum, _frame) -> None:
        if grok.poll() is None:
            grok.terminate()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGHUP, _stop)
    client = Client(grok)
    session = client.open(cwd)
    if not session:
        print("grok ACP didn't open a session", flush=True)
        grok.kill()
        return 1
    prompts: queue.Queue[str] = queue.Queue()
    sock.parent.mkdir(parents=True, exist_ok=True)
    if sock.exists():
        sock.unlink()
    incoming = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    incoming.bind(str(sock))
    incoming.listen(4)
    threading.Thread(target=_listen, args=(incoming, prompts), name="grok-acp-socket", daemon=True).start()
    print(f"grok ACP session {session}", flush=True)
    try:
        prompts.put(ask_file.read_text())
    except OSError as exc:
        print(f"couldn't read the ask ({exc})", flush=True)
        grok.kill()
        return 1
    while True:
        text = prompts.get()
        print("\n---", flush=True)
        result = client.prompt(text, show)
        stop = (result.get("result") or {}).get("stopReason") or "no result"
        print(f"\n[turn] {stop}", flush=True)


def main(argv: list[str]) -> int:
    cwd, ask_file, sock = "", Path(), Path()
    index = 0
    while index < len(argv):
        if argv[index] == "--cwd" and index + 1 < len(argv):
            cwd = argv[index + 1]
            index += 2
        elif argv[index] == "--ask-file" and index + 1 < len(argv):
            ask_file = Path(argv[index + 1])
            index += 2
        elif argv[index] == "--socket" and index + 1 < len(argv):
            sock = Path(argv[index + 1])
            index += 2
        else:
            index += 1
    if not cwd or not ask_file or not sock:
        print("usage: grok_acp.py --cwd FOLDER --ask-file PATH --socket PATH")
        return 1
    return serve(cwd, ask_file, sock)


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv[1:]))
