"""call/password_requests.py and its routes: the seal, the request files, the routes the phone answers on, and
running the commands with the password while keeping it out of their output."""

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from call import canonical, password_requests as pr
from call.host_store import HostStore
from call.pair import HostSigner
from call.password_requests import Mode, Outcome, Refused, Scrubber
from tests.call import hostkit
from tests.call.test_api_v1 import Base

VECTOR = json.loads((sandbox.REPO / "tests/fixtures/password-seal.json").read_text())
COMMANDS = [["/usr/bin/sudo", "-S", "-k", "true"]]
FOLDER = "/home/kite"
PYTHON = str(Path(sys.executable).resolve())


def ask(commands=COMMANDS, now: float | None = None, mode: Mode = Mode.STDIN) -> str:
    return pr.register(asker="Claude, in kite", folder=FOLDER, why="install foo", commands=commands,
                       writable=[[] for _ in commands], mode=mode, prompt="", now=time.time() if now is None else now)


def aad(request_id: str, commands=COMMANDS, folder: str = FOLDER, mode: Mode = Mode.STDIN, prompt: str = "") -> bytes:
    return pr.aad_of(request_id, commands, folder, mode, prompt)


def clear_requests() -> None:
    for path in pr.requests_folder().glob("*.json"):
        path.unlink()


class Seal(unittest.TestCase):
    def setUp(self):
        self.host = X25519PrivateKey.generate()
        self.aad = aad("ab" * 16)

    def test_the_vector_the_phone_checks_against_is_what_seal_makes(self):
        def raw(name):
            return canonical.unb64url(VECTOR[name])
        host = X25519PrivateKey.from_private_bytes(raw("host_private"))
        aad = pr.aad_of(VECTOR["request_id"], VECTOR["commands"], VECTOR["folder"], Mode(VECTOR["mode"]),
                        VECTOR["prompt"])
        self.assertEqual(aad, raw("aad"))
        sealed = pr.seal(raw("host_public"), VECTOR["password"].encode(), aad,
                         X25519PrivateKey.from_private_bytes(raw("ephemeral_private")), raw("nonce"))
        self.assertEqual(sealed, raw("sealed"))
        self.assertEqual(sealed[:32], raw("ephemeral_public"))
        self.assertEqual(pr.open_sealed(host, sealed, aad), bytearray(VECTOR["password"].encode()))

    def test_a_password_sealed_to_this_computer_opens_with_its_key(self):
        sealed = pr.seal(pr.public_bytes(self.host), b"hunter2", self.aad)
        self.assertEqual(pr.open_sealed(self.host, sealed, self.aad), bytearray(b"hunter2"))
        self.assertNotEqual(pr.seal(pr.public_bytes(self.host), b"hunter2", self.aad), sealed)  # fresh each time

    def test_a_seal_for_another_request_or_anything_else_on_the_card_does_not_open(self):
        sealed = pr.seal(pr.public_bytes(self.host), b"hunter2", self.aad)
        for other in (aad("cd" * 16), aad("ab" * 16, [["/usr/bin/sudo", "-S", "-k", "false"]]),
                      aad("ab" * 16, COMMANDS + [["/usr/bin/id"]]), aad("ab" * 16, folder="/tmp"),
                      aad("ab" * 16, mode=Mode.PROMPT, prompt="Password:"), aad("ab" * 16, prompt="P")):
            with self.assertRaises(ValueError):
                pr.open_sealed(self.host, sealed, other)

    def test_a_seal_for_another_key_or_tampered_does_not_open(self):
        sealed = pr.seal(pr.public_bytes(X25519PrivateKey.generate()), b"hunter2", self.aad)
        with self.assertRaises(ValueError):
            pr.open_sealed(self.host, sealed, self.aad)
        mine = bytearray(pr.seal(pr.public_bytes(self.host), b"hunter2", self.aad))
        mine[50] ^= 1
        with self.assertRaises(ValueError):
            pr.open_sealed(self.host, bytes(mine), self.aad)
        with self.assertRaises(ValueError):
            pr.open_sealed(self.host, mine[:40], self.aad)

    def test_the_host_key_is_made_once_private_and_refused_when_open_to_others(self):
        path = Path(tempfile.mkdtemp(dir=sandbox.HOME)) / "keys/host.x25519"
        made = pr.load_or_create_host_key(path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(pr.public_bytes(pr.load_or_create_host_key(path)), pr.public_bytes(made))
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            pr.load_host_key(path)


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
                                   "commands": COMMANDS, "writable": [[]], "mode": "stdin", "prompt": "",
                                   "expires_at": now + pr.LIFETIME_S}])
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
        rid = ask()
        for wrong in (bytes(32 + 12 + 16), bytes(pr.MAX_SEALED_BYTES + 1)):
            with self.assertRaises(ValueError):
                pr.answer_sealed(rid, wrong, time.time())
        self.assertEqual(len(pr.pending(time.time())), 1)

    def test_unknown_and_malformed_ids_are_not_waiting(self):
        self.assertFalse(pr.refuse("ab" * 16, time.time()))
        self.assertFalse(pr.refuse("../../texts/x", time.time()))

    def test_the_waiting_process_gets_the_seal_and_once_forgotten_it_is_gone(self):
        rid = ask()
        pr.answer_sealed(rid, self.sealed, time.time())
        self.assertEqual(pr.wait_for_answer(rid, sleep=lambda s: None), (Outcome.SEALED, self.sealed))
        pr.forget(rid)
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


class Preparing(unittest.TestCase):
    def test_the_program_is_named_by_its_full_path_as_found(self):
        # Not its link's target: a multi-call binary (busybox, rust coreutils) picks its job by the name it runs as
        self.assertEqual(pr.prepare([["env", "true"]], Mode.STDIN, "/usr/bin:/bin"), [["/usr/bin/env", "true"]])

    def test_a_program_this_user_could_change_is_refused(self):
        folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        program = folder / "sudo"
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        with self.assertRaisesRegex(Refused, "you can change"):
            pr.prepare([["sudo", "-S", "true"]], Mode.STDIN, str(folder))
        with self.assertRaisesRegex(Refused, "you can change"):
            pr.prepare([[str(program)]], Mode.STDIN, None)
        link = folder / "linked"
        link.symlink_to("/usr/bin/env")  # a link the user could point elsewhere, even to a root-owned program
        with self.assertRaisesRegex(Refused, "you can change"):
            pr.prepare([[str(link)]], Mode.STDIN, None)
        deep = folder / "a/b"
        deep.mkdir(parents=True)
        (deep / "c").symlink_to(program)
        with self.assertRaisesRegex(Refused, "you can change"):  # a folder several levels up is the user's
            pr.prepare([[str(deep / "c")]], Mode.STDIN, None)

    def test_a_root_owned_link_to_a_program_the_user_could_change_is_refused(self):
        program = Path(tempfile.mkdtemp(dir=sandbox.HOME)) / "tool"
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        root_link = Path("/usr/bin/env")  # stands in for a root-owned link: only its target is the user's
        with mock.patch.object(Path, "is_symlink", lambda self: self == root_link), \
                mock.patch.object(Path, "readlink", lambda self: program):
            with self.assertRaisesRegex(Refused, str(program.parent)):
                pr.prepare([["/usr/bin/env"]], Mode.STDIN, None)

    def test_sudo_reading_stdin_needs_k(self):
        sudo = shutil.which("sudo")
        if sudo is None:
            self.skipTest("no sudo here")
        for argv in (["sudo", "-S", "true"], ["sudo", "-u", "kite", "-S", "true"], ["sudo", "--stdin", "id"]):
            with self.assertRaisesRegex(Refused, "add -k"):
                pr.prepare([argv], Mode.STDIN, os.path.dirname(sudo))
        for argv in (["sudo", "-S", "-k", "true"], ["sudo", "-kS", "true"], ["sudo", "-Sk", "-u", "kite", "true"],
                     ["sudo", "-S", "--reset-timestamp", "true"], ["sudo", "-u", "kite", "true"],
                     ["sudo", "-k", "true", "-S"]):
            self.assertEqual(len(pr.prepare([argv], Mode.STDIN, os.path.dirname(sudo))), 1, argv)
        with self.assertRaisesRegex(Refused, "add -k"):  # -S's after -u's value: still sudo's own option
            pr.prepare([["sudo", "-u", "kite", "-S", "id"]], Mode.STDIN, os.path.dirname(sudo))

    def test_arguments_the_agent_could_change_are_named_per_command(self):
        folder = tempfile.mkdtemp(dir=sandbox.HOME)
        Path(folder, "site.yml").write_text("")
        Path(folder, "install.sh").write_text("")
        commands = [["/usr/bin/env", "-S", "./install.sh", "missing.txt", "/usr/bin/id"],
                    ["/usr/bin/env", "site.yml", f"--inventory={folder}/site.yml", "{password_file}"],
                    ["/usr/bin/env", "-c", "print(1)"]]
        self.assertEqual(pr.writable_paths(commands, folder),
                         [["./install.sh"], ["site.yml", f"{folder}/site.yml"], []])

    def test_a_missing_program_or_empty_command_is_refused(self):
        with self.assertRaisesRegex(Refused, "no such program"):
            pr.prepare([["no-such-program-here"]], Mode.STDIN, "/usr/bin")
        with self.assertRaises(Refused):
            pr.prepare([["/usr/bin/env"], []], Mode.STDIN, None)

    def test_file_mode_needs_the_placeholder_in_every_command(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": tempfile.mkdtemp(dir=sandbox.HOME)}):
            with self.assertRaisesRegex(Refused, "password_file"):
                pr.prepare([["/usr/bin/env", "{password_file}"], ["/usr/bin/env"]], Mode.FILE, None)
            self.assertEqual(len(pr.prepare([["/usr/bin/env", "--x={password_file}"]], Mode.FILE, None)), 1)
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/no/such/folder"}), self.assertRaises(Refused):
            pr.prepare([["/usr/bin/env", "{password_file}"]], Mode.FILE, None)


class Scrubbing(unittest.TestCase):
    def scrubbed(self, chunks: list[bytes], password: bytes = b"hunter2") -> bytes:
        out = io.BytesIO()
        scrubber = Scrubber(bytearray(password), out)
        for chunk in chunks:
            scrubber.feed(chunk)
        scrubber.flush()
        return out.getvalue()

    def test_the_password_is_removed_wherever_the_chunks_split_it(self):
        text = b"say hunter2, and hunter2 again: hunter"
        for one in range(len(text) + 1):
            for two in range(one, len(text) + 1):
                got = self.scrubbed([text[:one], text[one:two], text[two:]])
                self.assertEqual(got, b"say [password removed], and [password removed] again: hunter", (one, two))

    def test_one_byte_at_a_time_and_overlapping_starts(self):
        text = b"huhunter2hunter2h"
        self.assertEqual(self.scrubbed([text[i:i + 1] for i in range(len(text))]),
                         b"hu[password removed][password removed]h")
        self.assertEqual(self.scrubbed([b"aaab"], b"aab"), b"a[password removed]")

    def test_output_without_the_password_passes_unchanged(self):
        self.assertEqual(self.scrubbed([b"hunt", b"er", b"3\n"]), b"hunter3\n")


def python(code: str) -> list[str]:
    return [PYTHON, "-c", code]


class Running(unittest.TestCase):
    def run_all(self, commands, mode=Mode.STDIN, prompt="", password=b"hunter2", wait_s=pr.PROMPT_WAIT_S):
        out, err = io.BytesIO(), io.BytesIO()
        code = pr.run_commands(commands, bytearray(password), mode, prompt, out, err, prompt_wait_s=wait_s)
        return code, out.getvalue(), err.getvalue()

    def test_stdin_gets_the_password_and_its_output_never_shows_it(self):
        code, out, err = self.run_all([python(
            "import sys; p = sys.stdin.readline(); print(len(p), repr(p)); print('err', p, file=sys.stderr)")])
        self.assertEqual(code, 0)
        self.assertEqual(out, b"8 '[password removed]\\n'\n")
        self.assertEqual(err, b"err [password removed]\n\n")

    def test_commands_stop_at_the_first_that_fails_with_its_code(self):
        code, out, _ = self.run_all([python("print('one')"), python("print('two'); raise SystemExit(3)"),
                                     python("print('three')")])
        self.assertEqual((code, out), (3, b"one\ntwo\n"))

    def test_a_command_that_never_reads_its_input_still_runs(self):
        self.assertEqual(self.run_all([python("print('quiet')")])[:2], (0, b"quiet\n"))

    def test_file_mode_puts_the_path_in_and_deletes_the_file_after(self):
        runtime = tempfile.mkdtemp(dir=sandbox.HOME)
        reads = ("import os, sys, stat; p = sys.argv[1].split('=', 1)[1]; "
                 "print(oct(stat.S_IMODE(os.stat(p).st_mode)), open(p).read() == 'hunter2', p.startswith(sys.argv[2]))")
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
            code, out, _ = self.run_all([python(reads) + ["--file={password_file}", runtime],
                                         python("raise SystemExit(5)") + ["{password_file}"]], Mode.FILE)
        self.assertEqual((code, out), (5, b"0o600 True True\n"))
        self.assertEqual(os.listdir(runtime), [])

    def test_file_mode_without_a_runtime_folder_is_refused_before_anyone_is_asked(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}), self.assertRaisesRegex(Refused, "XDG_RUNTIME_DIR"):
            pr.prepare([["/usr/bin/env", "{password_file}"]], Mode.FILE, None)

    def test_file_mode_keeps_the_exit_code_when_the_command_deleted_the_file(self):
        runtime = tempfile.mkdtemp(dir=sandbox.HOME)
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
            code, _, _ = self.run_all([python("import os, sys; os.unlink(sys.argv[1]); raise SystemExit(4)")
                                       + ["{password_file}"]], Mode.FILE)
        self.assertEqual(code, 4)

    def test_prompt_mode_types_it_at_the_terminal_once_the_prompt_shows(self):
        code, out, _ = self.run_all([python(
            "import getpass, os, sys; print('tty', os.isatty(0)); p = getpass.getpass('Code for kite: '); "
            "print('got', len(p)); print('echo', p)")], Mode.PROMPT, "Code for kite:")
        self.assertEqual(code, 0)
        text = out.decode()
        self.assertIn("tty True", text)
        self.assertIn("got 7", text)
        self.assertIn("echo [password removed]", text)
        self.assertNotIn("hunter2", text)

    def test_prompt_mode_kills_a_command_that_never_asks_and_types_nothing(self):
        started = time.monotonic()
        code, out, err = self.run_all([python("import sys, time; print('busy'); sys.stdout.flush(); "
                                              "time.sleep(30); print(sys.stdin.readline())")],
                                      Mode.PROMPT, "Password:", wait_s=1)
        self.assertEqual(code, 1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn(b"busy", out)
        self.assertIn(b"nothing was typed", err)

    def test_prompt_mode_stops_a_command_that_asks_again_and_types_once(self):
        started = time.monotonic()
        code, out, err = self.run_all([python(
            "import getpass; getpass.getpass('Password: '); print('wrong'); getpass.getpass('Password: ')")],
            Mode.PROMPT, "Password:")
        self.assertEqual(code, 1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn(b"wrong", out)
        self.assertIn(b"asked again", err)

    def test_prompt_mode_says_so_when_the_command_ends_without_asking(self):
        code, out, err = self.run_all([python("print('done')")], Mode.PROMPT, "Password:")
        self.assertEqual(code, 0)
        self.assertIn(b"ended without asking", err)


class Descriptor(unittest.TestCase):
    def test_the_descriptor_names_the_password_key_and_its_first_appearance_is_a_new_sequence(self):
        folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        config = hostkit.config(folder)
        store = HostStore(config.database)
        self.addCleanup(store.close)
        signer = HostSigner.load_or_create(config.key_file)
        key = pr.load_host_key(pr.host_key_path(config.key_file))
        self.assertEqual(stat.S_IMODE(pr.host_key_path(config.key_file).stat().st_mode), 0o600)
        # A server from before password_key published its descriptor without it
        older = {k: v for k, v in signer.descriptor(config).items()
                 if k not in ("password_key", "descriptor_seq", "updated_at", "signature")}
        seq, _ = store.publish(hashlib.sha256(canonical.canonical_json(older)).hexdigest(), config.descriptor_seq,
                               canonical.rfc3339())
        before = {"descriptor_seq": seq}
        after = signer.published(config, store)
        self.assertEqual(canonical.unb64url(after["password_key"]), pr.public_bytes(key))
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
        sealed = pr.seal(password_key, b"hunter2", aad(rid))
        path = f"/api/v1/password-requests/{rid}"
        status, body = await self.call(key, device, "POST", path, {"sealed": canonical.b64url(sealed)})
        self.assertEqual((status, body["id"]), (200, rid))
        status, body = await self.call(key, device, "POST", path, {"sealed": canonical.b64url(sealed)})
        self.assertEqual((status, body["error"]["code"]), (404, "not_found"))
        status, body = await self.call(key, device, "POST", path, {"refused": True})
        self.assertEqual(status, 404)
        outcome, got = pr.wait_for_answer(rid, sleep=lambda s: None)
        host_key = pr.load_host_key(pr.host_key_path(self.config.key_file))
        self.assertEqual(pr.open_sealed(host_key, got, aad(rid)), bytearray(b"hunter2"))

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
