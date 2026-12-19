"""call/password_seal.py: the seal both sides make byte for byte, and this computer's key."""

import json
import stat
import tempfile
import unittest
from pathlib import Path

from tests import sandbox

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from call import canonical, password_seal as ps
from call.password_requests import Mode


VECTOR = json.loads((sandbox.REPO / "tests/fixtures/password-seal.json").read_text())
COMMANDS = [["/usr/bin/sudo", "-S", "-k", "true"]]
FOLDER = "/home/kite"


def aad(request_id: str, commands=COMMANDS, folder: str = FOLDER, mode: Mode = Mode.STDIN,
        prompt: str = "") -> bytes:
    return ps.aad_of(request_id, commands, folder, mode, prompt)


class Seal(unittest.TestCase):
    def setUp(self):
        self.host = X25519PrivateKey.generate()
        self.aad = aad("ab" * 16)

    def test_the_vector_the_phone_checks_against_is_what_seal_makes(self):
        def raw(name):
            return canonical.unb64url(VECTOR[name])
        host = X25519PrivateKey.from_private_bytes(raw("host_private"))
        aad = ps.aad_of(VECTOR["request_id"], VECTOR["commands"], VECTOR["folder"], Mode(VECTOR["mode"]),
                        VECTOR["prompt"])
        self.assertEqual(aad, raw("aad"))
        sealed = ps.seal(raw("host_public"), VECTOR["password"].encode(), aad,
                         X25519PrivateKey.from_private_bytes(raw("ephemeral_private")), raw("nonce"))
        self.assertEqual(sealed, raw("sealed"))
        self.assertEqual(sealed[:32], raw("ephemeral_public"))
        self.assertEqual(ps.open_sealed(host, sealed, aad), bytearray(VECTOR["password"].encode()))

    def test_a_password_sealed_to_this_computer_opens_with_its_key(self):
        sealed = ps.seal(ps.public_bytes(self.host), b"hunter2", self.aad)
        self.assertEqual(ps.open_sealed(self.host, sealed, self.aad), bytearray(b"hunter2"))
        self.assertNotEqual(ps.seal(ps.public_bytes(self.host), b"hunter2", self.aad), sealed)  # fresh each time

    def test_a_seal_for_another_request_or_anything_else_on_the_card_does_not_open(self):
        sealed = ps.seal(ps.public_bytes(self.host), b"hunter2", self.aad)
        for other in (aad("cd" * 16), aad("ab" * 16, [["/usr/bin/sudo", "-S", "-k", "false"]]),
                      aad("ab" * 16, COMMANDS + [["/usr/bin/id"]]), aad("ab" * 16, folder="/tmp"),
                      aad("ab" * 16, mode=Mode.PROMPT, prompt="Password:"), aad("ab" * 16, prompt="P")):
            with self.assertRaises(ValueError):
                ps.open_sealed(self.host, sealed, other)

    def test_a_seal_for_another_key_or_tampered_does_not_open(self):
        sealed = ps.seal(ps.public_bytes(X25519PrivateKey.generate()), b"hunter2", self.aad)
        with self.assertRaises(ValueError):
            ps.open_sealed(self.host, sealed, self.aad)
        mine = bytearray(ps.seal(ps.public_bytes(self.host), b"hunter2", self.aad))
        mine[50] ^= 1
        with self.assertRaises(ValueError):
            ps.open_sealed(self.host, bytes(mine), self.aad)
        with self.assertRaises(ValueError):
            ps.open_sealed(self.host, mine[:40], self.aad)

    def test_the_host_key_is_made_once_private_and_refused_when_open_to_others(self):
        path = Path(tempfile.mkdtemp(dir=sandbox.HOME)) / "keys/host.x25519"
        made = ps.load_or_create_host_key(path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(ps.public_bytes(ps.load_or_create_host_key(path)), ps.public_bytes(made))
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            ps.load_host_key(path)


if __name__ == "__main__":
    unittest.main()
