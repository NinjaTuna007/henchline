"""`handsfree password`: its arguments, who may ask, and a whole request answered by a stand-in phone, with the
password reaching the command and never the command's printed output."""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox  # first: a throwaway HOME

from call import password_requests as pr, password_seal as ps
from call.pair import HostSigner
from tests.call import hostkit
from voice.state import Speaker

hf_spec = importlib.util.spec_from_file_location("handsfree_password", sandbox.REPO / "handsfree/handsfree.py")
handsfree = importlib.util.module_from_spec(hf_spec)
hf_spec.loader.exec_module(handsfree)

PYTHON = str(Path(sys.executable).resolve())
READS_ITS_INPUT = [PYTHON, "-c", "import sys; p = sys.stdin.readline().strip(); print('length', len(p)); print(p)"]


def card_aad(request: dict) -> bytes:
    """The seal's associated data as the phone makes it, from the card's own fields."""
    return ps.aad_of(request["id"], request["commands"], request["folder"], pr.Mode(request["mode"]), request["prompt"])


class AskingFromThePhone(unittest.TestCase):
    def setUp(self):
        folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        self.host_json = hostkit.write(folder)
        key_file = Path(json.loads(self.host_json.read_text())["key_file"])
        self.password_key = HostSigner.load_or_create(key_file).password_key  # as the call server makes it
        self.texted: list[tuple[str, str]] = []
        self.speaker: Speaker | None = Speaker("claude-1", "claude", "kite")
        patches = [
            mock.patch.object(handsfree, "HOST_CONFIG", self.host_json),
            mock.patch.object(handsfree, "HANDSFREE_LOG", folder / "handsfree.log"),
            mock.patch.object(handsfree, "vouched_caller", lambda register=False: self.speaker),
            mock.patch.object(handsfree, "text", lambda words, **k: self.texted.append((words, k["as_session"])) or 0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        for path in pr.requests_folder().glob("*.json"):
            path.unlink()

    def ask(self, args: list[str], answer=None) -> tuple[int, str, str]:
        """handsfree password args, with answer(request) run by a stand-in phone once the request is listed."""
        def phone():
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if listed := pr.pending(time.time()):
                    answer(listed[0])
                    return
                time.sleep(0.02)
        worker = threading.Thread(target=phone) if answer else None
        out, err = io.TextIOWrapper(io.BytesIO()), io.TextIOWrapper(io.BytesIO())
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if worker:
                worker.start()
            code = handsfree.password(args)
        if worker:
            worker.join(3)
            self.assertFalse(worker.is_alive())
        out.flush()
        err.flush()
        return code, out.buffer.getvalue().decode(), err.buffer.getvalue().decode()

    def sealing(self, password: bytes):
        def answer(request):
            sealed = ps.seal(self.password_key, password, card_aad(request))
            self.assertTrue(pr.answer_sealed(request["id"], sealed, time.time()))
        return answer

    def test_the_command_gets_the_password_and_the_agent_sees_only_scrubbed_output(self):
        code, out, _ = self.ask(["--for", "test", "--", *READS_ITS_INPUT], self.sealing(b"kite-secret"))
        self.assertEqual(code, 0)
        self.assertIn("length 11\n[password removed]\n", out)
        self.assertNotIn("kite-secret", out)
        self.assertEqual(self.texted, [("Needs a password: test. Answer it in Henchline within 5 minutes.",
                                        "claude-1")])
        self.assertEqual(list(pr.requests_folder().glob("*.json")), [])

    def test_the_card_shows_who_asks_where_and_every_command_by_its_full_path(self):
        seen = []
        self.ask(["--for", "two hosts", "--", "env", "true", "--and", "--and", "--", "env", "false"],
                 lambda request: seen.append(request) or pr.refuse(request["id"], time.time()))
        env = "/usr/bin/env"
        self.assertEqual(seen[0]["commands"], [[env, "true", "--and"], [env, "false"]])
        self.assertEqual(seen[0]["askpass"], [False, False])
        self.assertEqual((seen[0]["asker"], seen[0]["for"], seen[0]["mode"]), ("Claude, in kite", "two hosts", "stdin"))

    def test_refused_prints_refused_and_fails(self):
        code, out, _ = self.ask(["--for", "test", "--", *READS_ITS_INPUT],
                                lambda request: pr.refuse(request["id"], time.time()))
        self.assertEqual(code, 1)
        self.assertTrue(out.rstrip().endswith("refused"))

    def test_an_empty_password_is_refused_before_anything_runs(self):
        def empty(request):  # what the app and the server refuse: written here past the server's check
            sealed = ps.seal(self.password_key, b"", card_aad(request))
            path = pr.requests_folder() / f"{request['id']}.json"
            path.write_text(json.dumps({**json.loads(path.read_text()), "sealed": sealed.hex()}))
        code, out, _ = self.ask(["--for", "test", "--", *READS_ITS_INPUT], empty)
        self.assertEqual(code, 1)
        self.assertIn("not run: a sealed password is", out)  # the seal of an empty password is too short to open
        self.assertNotIn("length", out)

    def test_a_seal_for_other_commands_is_not_run(self):
        def other(request):
            sealed = ps.seal(self.password_key, b"kite-secret", card_aad({**request, "commands": [["/usr/bin/id"]]}))
            pr.answer_sealed(request["id"], sealed, time.time())
        code, out, _ = self.ask(["--for", "test", "--", *READS_ITS_INPUT], other)
        self.assertEqual(code, 1)
        self.assertIn("not run:", out)
        self.assertNotIn("length", out)

    def test_nobody_answering_ends_the_wait(self):
        # wait_for_answer's own expiry is tested with the module; here, what the agent is told, and nothing left
        with mock.patch.object(pr, "wait_for_answer", lambda request_id: (pr.Outcome.EXPIRED, b"")):
            code, out, _ = self.ask(["--for", "test", "--", *READS_ITS_INPUT])
        self.assertEqual(code, 1)
        self.assertIn("nobody answered in time", out)
        self.assertEqual(list(pr.requests_folder().glob("*.json")), [])

    def test_usage_mistakes_ask_nobody(self):
        for args in ([], ["--for", "x"], ["--", "true"], ["--for", "", "--", "true"], ["--for", "x", "--prompt"],
                     ["--for", "x", "--file", "--prompt", "P:", "--", "true"], ["--for", "x", "--bogus", "--", "true"]):
            code, out, _ = self.ask(args)
            self.assertEqual(code, 1, args)
            self.assertIn("usage:", out, args)
        code, out, _ = self.ask(["--for", "x", "--file", "--", "env", "true"])
        self.assertEqual(code, 1)
        self.assertIn("not asked:", out)
        self.assertEqual(self.texted, [])

    def test_an_agent_that_cannot_be_vouched_for_asks_nobody(self):
        self.speaker = None
        code, out, _ = self.ask(["--for", "x", "--", "env", "true"])
        self.assertEqual((code, self.texted), (1, []))
        self.assertIn("couldn't tell which agent is asking", out)


if __name__ == "__main__":
    unittest.main()
