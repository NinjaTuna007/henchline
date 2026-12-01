"""Grok over ACP: the prompt is one JSON message, and a later one is queued on the pane's socket."""

import json
import queue
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from voice import grok_acp
from voice.agents import Process
from voice.permissions import child_flags

FAKE = r"""
import json, sys
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
for line in sys.stdin:
    msg = json.loads(line)
    method, ident = msg.get("method"), msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": ident, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": ident, "result": {"sessionId": "sess-1"}})
    elif method == "session/prompt":
        text = msg["params"]["prompt"][0]["text"]
        send({"jsonrpc": "2.0", "method": "session/request_permission", "id": 99,
              "params": {"toolCall": {"title": "read"}, "options": [{"optionId": "once", "kind": "allow_once"}]}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"text": text}}}})
        send({"jsonrpc": "2.0", "id": ident, "result": {"stopReason": "end_turn"}})
"""


class Protocol(unittest.TestCase):
    def test_a_prompt_comes_back_whole_and_a_permission_is_allowed(self):
        proc = subprocess.Popen(["python3", "-c", FAKE], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        client = grok_acp.Client(proc)

        def stop() -> None:
            proc.kill()
            proc.wait(timeout=2)

        self.addCleanup(stop)
        self.assertEqual(client.open("/tmp"), "sess-1")
        notes = []
        ask = 'heard `backticks` and "quotes" and $HOME'
        result = client.prompt(ask, notes.append)
        self.assertEqual(result["result"]["stopReason"], "end_turn")
        reply = "".join((n.get("params") or {}).get("update", {}).get("content", {}).get("text") or ""
                        for n in notes if n.get("method") == "session/update")
        self.assertEqual(reply, ask)
        self.assertTrue(any(n.get("method") == "session/request_permission" for n in notes))

    def test_the_driver_is_grok_and_the_cursor_cli_is_not(self):
        self.assertEqual(Process(1, ["python3", "/home/shekharu/henchline/voice/grok_acp.py"]).agent, "grok")
        self.assertEqual(Process(1, ["/home/shekharu/.local/bin/grok", "agent"]).agent, "grok")
        self.assertEqual(Process(1, ["/home/shekharu/.local/bin/cursor-agent", "--force"]).agent, "cursor")

    def test_a_boss_that_asks_cannot_start_grok(self):
        self.assertEqual(child_flags("grok", 2), ["--always-approve"])
        self.assertIsNone(child_flags("grok", 1))

    def test_a_later_prompt_is_queued_on_the_pane_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            grok_acp.ROOT = root
            sock = root / "one.sock"
            prompts: queue.Queue[str] = queue.Queue()
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(sock))
            server.listen(1)
            threading.Thread(target=grok_acp._listen, args=(server, prompts), daemon=True).start()
            grok_acp.remember_pane("%9", sock)
            self.assertTrue(grok_acp.deliver("%9", 'say "hi" `now`'))
            self.assertEqual(prompts.get(timeout=2), 'say "hi" `now`')
