"""call/password_requests.py and its routes: the request files, single use and expiry,
the routes the phone answers on, and password_key in the descriptor."""

import hashlib
import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox

from call import canonical, password_requests as pr, password_seal as ps
from call.host_store import HostStore
from call.pair import HostSigner

from call.password_requests import Mode, Outcome
from tests.call import hostkit
from tests.call.test_api_v1 import Base

COMMANDS = [["/usr/bin/sudo", "-S", "-k", "true"]]
FOLDER = "/home/kite"


def ask(commands=COMMANDS, now: float | None = None, mode: Mode = Mode.STDIN) -> str:
    return pr.register(asker="Claude, in kite", folder=FOLDER, why="install foo", commands=commands,
                       writable=[[] for _ in commands], askpass=[False for _ in commands], mode=mode, prompt="",
                       now=time.time() if now is None else now)


def aad(request_id: str, commands=COMMANDS, folder: str = FOLDER, mode: Mode = Mode.STDIN, prompt: str = "") -> bytes:
    return ps.aad_of(request_id, commands, folder, mode, prompt)


def clear_requests() -> None:
    for path in pr.requests_folder().glob("*.json"):
        path.unlink()


class Requests(unittest.TestCase):
    def setUp(self):
        clear_requests()
        self.addCleanup(clear_requests)
        self.sealed = bytes(32 + 12 + 7 + 16)

    def test_a_request_is_listed_until_it_expires_and_its_file_is_private(self):
        now = time.time()
        rid = ask(now=now)
        self.assertEqual(stat.S_IMODE((pr.requests_folder() / f"{rid}.json").stat().st_mode), 0o600)
        listed = pr.pending(now + 10)
        self.assertEqual(listed, [{"id": rid, "asker": "Claude, in kite", "folder": FOLDER, "for": "install foo",
                                   "commands": COMMANDS, "writable": [[]], "askpass": [False], "mode": "stdin",
                                   "prompt": "", "expires_at": now + pr.LIFETIME_S}])
        self.assertEqual(stat.S_IMODE(pr.requests_folder().stat().st_mode), 0o700)
        self.assertTrue(str(pr.requests_folder()).startswith(os.environ["XDG_RUNTIME_DIR"]))
        self.assertEqual(pr.pending(now + pr.LIFETIME_S), [])
        self.assertFalse(pr.answer_sealed(rid, self.sealed, now + pr.LIFETIME_S))
        self.assertFalse(pr.refuse(rid, now + pr.LIFETIME_S))

    def test_a_request_whose_process_died_is_not_waiting_and_is_deleted(self):
        rid = ask()
        dead = subprocess.Popen(["/usr/bin/env", "true"])
        dead.wait()
        path = pr.requests_folder() / f"{rid}.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "pid": dead.pid}))
        self.assertFalse(pr.refuse(rid, time.time()))
        self.assertEqual(pr.pending(time.time()), [])
        self.assertFalse(path.exists())

    def test_without_a_runtime_folder_nothing_is_kept(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}), self.assertRaisesRegex(RuntimeError, "XDG"):
            ask()

    def test_an_expired_request_whose_process_is_gone_is_deleted(self):
        rid = ask(now=time.time() - pr.LIFETIME_S - pr.ANSWER_GRACE_S - 1)
        self.assertEqual(pr.pending(time.time()), [])
        self.assertFalse((pr.requests_folder() / f"{rid}.json").exists())

    def test_each_request_takes_one_answer(self):
        rid = ask()
        self.assertTrue(pr.answer_sealed(rid, self.sealed, time.time()))
        self.assertFalse(pr.answer_sealed(rid, self.sealed, time.time()))
        self.assertFalse(pr.refuse(rid, time.time()))
        self.assertEqual(pr.pending(time.time()), [])
        other = ask()
        self.assertTrue(pr.refuse(other, time.time()))
        self.assertFalse(pr.answer_sealed(other, self.sealed, time.time()))

    def test_an_empty_or_oversized_seal_is_refused(self):
        ask()
        for wrong in (bytes(32 + 12 + 16), bytes(ps.MAX_SEALED_BYTES + 1)):
            with self.assertRaises(ValueError):
                ps.check_sealed_length(wrong)
        self.assertEqual(len(pr.pending(time.time())), 1)

    def test_unknown_and_malformed_ids_are_not_waiting(self):
        self.assertFalse(pr.refuse("ab" * 16, time.time()))
        self.assertFalse(pr.refuse("../../texts/x", time.time()))

    def test_the_waiting_process_gets_the_seal_and_once_forgotten_it_is_gone(self):
        rid = ask()
        pr.answer_sealed(rid, self.sealed, time.time())
        self.assertEqual(pr.wait_for_answer(rid, sleep=lambda s: None), (Outcome.SEALED, self.sealed))
        pr.delete(rid)
        self.assertFalse((pr.requests_folder() / f"{rid}.json").exists())
        self.assertEqual(pr.wait_for_answer(rid, sleep=lambda s: None), (Outcome.GONE, b""))

    def test_waiting_ends_refused_or_expired(self):
        rid = ask()
        pr.refuse(rid, time.time())
        self.assertEqual(pr.wait_for_answer(rid, sleep=lambda s: None), (Outcome.REFUSED, b""))
        now = time.time()
        rid = ask(now=now)
        clock = iter([now, now + 100, now + pr.LIFETIME_S + pr.ANSWER_GRACE_S])
        self.assertEqual(pr.wait_for_answer(rid, clock=lambda: next(clock), sleep=lambda s: None),
                         (Outcome.EXPIRED, b""))


class Descriptor(unittest.TestCase):
    def test_the_descriptor_names_the_password_key_and_its_first_appearance_is_a_new_sequence(self):
        folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        config = hostkit.config(folder)
        store = HostStore(config.database)
        self.addCleanup(store.close)
        signer = HostSigner.load_or_create(config.key_file)
        key = ps.load_host_key(ps.host_key_path(config.key_file))
        self.assertEqual(stat.S_IMODE(ps.host_key_path(config.key_file).stat().st_mode), 0o600)
        # A server from before password_key published its descriptor without it
        older = {k: v for k, v in signer.descriptor(config).items()
                 if k not in ("password_key", "descriptor_seq", "updated_at", "signature")}
        seq, _ = store.publish(hashlib.sha256(canonical.canonical_json(older)).hexdigest(), config.descriptor_seq,
                               canonical.rfc3339())
        before = {"descriptor_seq": seq}
        after = signer.published(config, store)
        self.assertEqual(canonical.unb64url(after["password_key"]), ps.public_bytes(key))
        self.assertEqual(after["descriptor_seq"], before["descriptor_seq"] + 1)
        self.assertEqual(signer.published(config, store)["descriptor_seq"], after["descriptor_seq"])


class Routes(Base):
    async def get_application(self):
        clear_requests()
        return await super().get_application()

    async def asyncTearDown(self):
        clear_requests()
        await super().asyncTearDown()

    async def test_the_phone_lists_waiting_requests_and_answers_one_once(self):
        key, device = await self.enrolled()
        rid = ask()
        status, body = await self.call(key, device, "GET", "/api/v1/password-requests")
        self.assertEqual(status, 200)
        self.assertEqual([r["id"] for r in body["requests"]], [rid])
        self.assertEqual(body["requests"][0]["commands"], COMMANDS)
        self.assertRegex(body["requests"][0]["expires_at"], r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
        password_key = canonical.unb64url(self.api.descriptor["password_key"])
        sealed = ps.seal(password_key, b"hunter2", aad(rid))
        path = f"/api/v1/password-requests/{rid}"
        status, body = await self.call(key, device, "POST", path, {"sealed": canonical.b64url(sealed)})
        self.assertEqual((status, body["id"]), (200, rid))
        status, body = await self.call(key, device, "POST", path, {"sealed": canonical.b64url(sealed)})
        self.assertEqual((status, body["error"]["code"]), (404, "not_found"))
        status, body = await self.call(key, device, "POST", path, {"refused": True})
        self.assertEqual(status, 404)
        outcome, got = pr.wait_for_answer(rid, sleep=lambda s: None)
        host_key = ps.load_host_key(ps.host_key_path(self.config.key_file))
        self.assertEqual(ps.open_sealed(host_key, got, aad(rid)), bytearray(b"hunter2"))

    async def test_a_refusal_is_kept_and_unknown_or_expired_requests_are_404(self):
        key, device = await self.enrolled()
        rid = ask()
        status, _ = await self.call(key, device, "POST", f"/api/v1/password-requests/{rid}", {"refused": True})
        self.assertEqual(status, 200)
        self.assertEqual(pr.wait_for_answer(rid, sleep=lambda s: None)[0], Outcome.REFUSED)
        old = ask(now=time.time() - pr.LIFETIME_S)
        for target in (old, "ab" * 16, "nope"):
            status, _ = await self.call(key, device, "POST", f"/api/v1/password-requests/{target}", {"refused": True})
            self.assertEqual(status, 404, target)

    async def test_malformed_answers_are_refused_and_leave_the_request_waiting(self):
        key, device = await self.enrolled()
        rid = ask()
        path = f"/api/v1/password-requests/{rid}"
        for body in ({"refused": False}, {"sealed": "!!"}, {"sealed": canonical.b64url(bytes(60))},
                     {"sealed": canonical.b64url(bytes(80)), "refused": True}, {}):
            status, answer = await self.call(key, device, "POST", path, body)
            self.assertEqual((status, answer["error"]["code"]), (422, "validation_failed"), body)
        self.assertEqual(len(pr.pending(time.time())), 1)

    async def test_both_routes_need_a_paired_phone(self):
        self.assertEqual((await self.client.get("/api/v1/password-requests")).status, 401)
        rid = ask()
        self.assertEqual((await self.client.post(f"/api/v1/password-requests/{rid}", json={"refused": True})).status,
                         401)
        self.assertEqual(len(pr.pending(time.time())), 1)


if __name__ == "__main__":
    unittest.main()

if __name__ == "__main__":
    unittest.main()
