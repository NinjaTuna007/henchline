"""call/pair.py: the host's signing key, its signed descriptor, and the pairing code it shows."""

import calendar
import contextlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox  # noqa: F401  (first: a throwaway HOME)

from call import canonical, host_config, pair
from call.host_store import HostStore
from tests.call import hostkit


class Signer(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        self.key_file = self.folder / "keys/host.ed25519"

    def test_the_key_is_made_once_privately_and_reused(self):
        first = pair.HostSigner.load_or_create(self.key_file)
        self.assertEqual(self.key_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.key_file.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(pair.HostSigner.load_or_create(self.key_file).public_bytes(), first.public_bytes())

    def test_a_readable_key_is_refused(self):
        pair.HostSigner.load_or_create(self.key_file)
        self.key_file.chmod(0o640)
        with self.assertRaises(ValueError):
            pair.HostSigner.load_or_create(self.key_file)

    def test_a_malformed_key_is_refused(self):
        self.key_file.parent.mkdir(mode=0o700)
        self.key_file.write_bytes(b"short")
        self.key_file.chmod(0o600)
        with self.assertRaises(ValueError):
            pair.HostSigner.load_or_create(self.key_file)

    def test_the_descriptor_is_signed_over_its_canonical_json(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        config = hostkit.config(self.folder)
        signer = pair.HostSigner.load_or_create(config.key_file)
        descriptor = signer.descriptor(config)
        signature = canonical.unb64url(descriptor.pop("signature"))
        public = Ed25519PublicKey.from_public_bytes(canonical.unb64url(descriptor["host_signing_key"]))
        public.verify(signature, canonical.canonical_json(descriptor))
        self.assertEqual(descriptor["updated_at"], "2026-11-21T12:00:00Z")
        self.assertEqual(descriptor["descriptor_seq"], 3)
        self.assertEqual(descriptor["host_id"], hostkit.HOST_ID)
        self.assertEqual(descriptor["schema"], "henchline.host/v1")
        self.assertFalse(descriptor["capabilities"]["calls"])

    def test_published_descriptors_move_forward_only_when_their_content_changes(self):
        config = hostkit.config(self.folder)
        signer = pair.HostSigner.load_or_create(config.key_file)
        store = HostStore(config.database)
        self.addCleanup(store.close)
        first = signer.published(config, store)
        self.assertEqual(first["descriptor_seq"], 3)  # host.json's
        self.assertEqual(signer.published(config, store), first)  # same content: same bytes
        narrowed = signer.published(config, store, {**config.capabilities, "chat": False})
        self.assertEqual(narrowed["descriptor_seq"], 4)
        self.assertNotEqual(narrowed["updated_at"], "2026-11-21T12:00:00Z")
        self.assertEqual(signer.published(config, store)["descriptor_seq"], 5)  # back again is a change too

    def test_a_computer_serving_its_own_certificate_names_that_certificates_key(self):
        vector = json.loads((hostkit.FIXTURES / "tls-key-pin.json").read_text())
        cert = self.folder / "cert.pem"
        cert.write_text(vector["certificate_pem"])
        (self.folder / "key.pem").write_text("not read for this")
        config = hostkit.config(self.folder, tls="own", listen="127.0.0.1:8790", cert=str(cert),
                                key=str(self.folder / "key.pem"))
        self.assertEqual(pair.served_certificate(config), cert)
        signer = pair.HostSigner.load_or_create(config.key_file)
        descriptor = signer.descriptor(config)
        self.assertEqual(descriptor["tls_key_sha256"], vector["tls_key_sha256"])  # as openssl computes it
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        signature = canonical.unb64url(descriptor.pop("signature"))
        host_key = Ed25519PublicKey.from_public_bytes(signer.public_bytes())
        host_key.verify(signature, canonical.canonical_json(descriptor))

    def test_a_computer_behind_tailscale_or_a_proxy_names_no_certificate(self):
        for tls in ("tailscale", "proxy"):
            config = hostkit.config(self.folder, tls=tls)
            self.assertIsNone(pair.served_certificate(config))
            signer = pair.HostSigner.load_or_create(config.key_file)
            self.assertNotIn("tls_key_sha256", signer.descriptor(config))

    def test_the_certificate_install_made_is_the_one_named_when_host_json_gives_none(self):
        config = hostkit.config(self.folder, tls="own", listen="127.0.0.1:8790")
        self.assertEqual(pair.served_certificate(config), pair.CALL_TLS / "cert.pem")

    def test_a_certificate_that_cant_be_read_makes_no_description(self):
        cert = self.folder / "cert.pem"
        cert.write_text("not a certificate")
        (self.folder / "key.pem").write_text("x")
        config = hostkit.config(self.folder, tls="own", listen="127.0.0.1:8790", cert=str(cert),
                                key=str(self.folder / "key.pem"))
        signer = pair.HostSigner.load_or_create(config.key_file)
        with self.assertRaisesRegex(ValueError, "can't be read as a certificate"):
            signer.descriptor(config)

    def test_the_descriptor_holds_no_secret(self):
        config = hostkit.config(self.folder)
        signer = pair.HostSigner.load_or_create(config.key_file)
        text = json.dumps(signer.descriptor(config))
        self.assertNotIn(canonical.b64url(config.key_file.read_bytes()), text)
        self.assertNotIn(str(config.database), text)


class Codes(unittest.TestCase):
    def test_typed_codes_are_forgiving(self):
        self.assertEqual(canonical.pairing_code("abcde-fghjk"), "ABCDEFGHJK")
        self.assertEqual(canonical.pairing_code(" 0o1il "), "00111")
        for bad in ("", "AB_CD", "ŻÓŁW", "U1234"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                canonical.pairing_code(bad)

    def test_fingerprint_vector(self):
        key = hostkit.VECTORS["host_key"]
        self.assertEqual(canonical.fingerprint(canonical.unb64url(key["public_b64url"])), key["fingerprint"])


class Command(unittest.TestCase):
    def test_the_human_form_shows_address_fingerprint_and_code(self):
        folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        path = folder / "host.json"
        config = host_config.initialize(path, label="Laptop", base_url="https://l.example.ts.net/",
                                        capabilities={"chat": True})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            pair.main(["--config", str(path)])
        text = out.getvalue()
        key = pair.HostSigner.load_or_create(config.key_file).public_bytes()
        self.assertIn("https://l.example.ts.net/", text)
        self.assertIn(canonical.fingerprint(key), text)
        self.assertRegex(text, r"Code: +[0-9A-Z]{5}-[0-9A-Z]{5}")

    def test_the_code_is_a_live_single_use_nonce(self):
        folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        path = folder / "host.json"
        config = host_config.initialize(path, label="Laptop", base_url="https://m.example.ts.net/",
                                        capabilities={"chat": True})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(pair.main(["--config", str(path), "--json"]), 0)
        code = json.loads(out.getvalue())
        self.assertEqual(code["schema"], "henchline.pair/v1")
        self.assertEqual(code["host_id"], config.host_id)
        self.assertEqual(code["tls_authority"], "m.example.ts.net")
        self.assertEqual(code["host_signing_key"],
                         canonical.b64url(pair.HostSigner.load_or_create(config.key_file).public_bytes()))
        expires = calendar.timegm(time.strptime(code["expires_at"], "%Y-%m-%dT%H:%M:%SZ"))
        self.assertAlmostEqual(expires, time.time() + 300, delta=5)
        self.assertEqual(set(code), {"schema", "host_id", "label", "base_url", "tls_authority",
                                     "host_signing_key", "host_key_algorithm", "fingerprint", "nonce",
                                     "expires_at"})
        self.assertRegex(code["nonce"], r"^[0-9A-HJKMNP-TV-Z]{10}$")
        self.assertEqual(code["fingerprint"], canonical.fingerprint(canonical.unb64url(code["host_signing_key"])))
        store = HostStore(config.database)
        self.addCleanup(store.close)
        store.claim_pairing(code["nonce"], "ed25519", b"k" * 32)
        with self.assertRaises(TimeoutError):
            store.claim_pairing(code["nonce"], "ed25519", b"k" * 32)


if __name__ == "__main__":
    unittest.main()
