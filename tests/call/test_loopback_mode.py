"""call/server.py's command line: behind someone else's https name it stays on loopback and never runs
`tailscale`; without host.json or flags: the Tailscale address behind `tailscale serve`, the browser page alone;
with host.json its listen and tls say where and how, the signed API is on and only paired phones get in unless
browser_page says otherwise; `init` writes host.json; `backup` copies the host database."""

import contextlib
import importlib.util
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox

try:
    from aiohttp import web  # noqa: F401
except ImportError:
    raise unittest.SkipTest("aiohttp missing: run with ~/.local/share/henchline/venv/bin/python3")

from call.host_store import HostStore
from tests.call import hostkit

spec = importlib.util.spec_from_file_location("call_server_cli", sandbox.REPO / "call/server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def start(*argv, tailscale_ip="100.64.0.7", serve_ok=True):
    """main() with argv; returns (run_app kwargs or None, the tailscale commands run, exit code, what it printed).
    tailscale_ip: what `tailscale status` lists as this machine's address ("" for none); serve_ok: whether
    `tailscale serve --bg` is taken."""
    commands = []

    def run(cmd, *a, **k):
        commands.append(cmd)
        if cmd[:2] == ["tailscale", "status"]:
            return mock.Mock(stdout=json.dumps({"Self": {"TailscaleIPs": [tailscale_ip] if tailscale_ip else []}}),
                             stderr="", returncode=0)
        return mock.Mock(stdout="", stderr="", returncode=0 if serve_ok else 1)

    started = {}
    err = io.StringIO()
    with mock.patch("call.tailscale.subprocess.run", side_effect=run), \
            mock.patch.object(server, "pactl", return_value=""), \
            mock.patch.object(server, "in_call", return_value=False), \
            mock.patch.object(server.web, "run_app", side_effect=lambda app, **kw: started.update(kw)), \
            mock.patch("sys.argv", ["voice-call", *argv]), contextlib.redirect_stderr(err), \
            contextlib.redirect_stdout(err):  # log(..., echo=True) prints to stdout: the one capture reads both
        try:
            code = server.main()
        except SystemExit as exc:
            code = exc.code
    return (started or None), [c for c in commands if c and c[0] == "tailscale"], code, err.getvalue()


def write_own_certificate_pair(case: unittest.TestCase) -> None:
    """The certificate pair install.sh makes, in the sandbox's CALL_TLS, gone when the test is."""
    tls = server.CALL_TLS
    tls.mkdir(parents=True, exist_ok=True)
    for name in ("cert.pem", "key.pem"):
        (tls / name).write_text("x")
        case.addCleanup((tls / name).unlink)


class Startup(unittest.TestCase):
    def test_behind_proxy_is_loopback_http_with_no_tailscale_at_all(self):
        for flag in ("--behind-proxy", "--behind-tailscale-serve"):  # the old spelling still works in a unit
            with self.subTest(flag=flag):
                started, tailscale, code, _ = start(flag)
                self.assertEqual(code, 0)
                self.assertEqual(tailscale, [])
                self.assertEqual((started["host"], started["port"], started["ssl_context"]), ("127.0.0.1", 8790, None))

    def test_behind_serve_on_a_chosen_loopback_port(self):
        for listen, host in (("127.0.0.1:8795", "127.0.0.1"), ("[::1]:8795", "::1")):
            with self.subTest(listen=listen):
                started, tailscale, code, _ = start("--behind-proxy", "--listen", listen)
                self.assertEqual((code, tailscale), (0, []))
                self.assertEqual((started["host"], started["port"]), (host, 8795))

    def test_behind_serve_refuses_anything_but_loopback(self):
        for listen in ("0.0.0.0:8790", "100.64.0.7:8790", "[::]:8790", "localhost:8790"):
            with self.subTest(listen=listen):
                started, tailscale, code, err = start("--behind-proxy", "--listen", listen)
                self.assertEqual((started, tailscale, code), (None, [], 2))
                self.assertIn("loopback", err)

    def test_behind_serve_refuses_a_certificate(self):
        started, _, code, _ = start("--behind-proxy", "--cert", "c.pem", "--key", "k.pem")
        self.assertEqual((started, code), (None, 2))

    def test_malformed_listen_addresses(self):
        for listen in ("8790", "127.0.0.1:", "127.0.0.1:99999", "::1:8790", ":8790"):
            with self.subTest(listen=listen):
                self.assertEqual(start("--listen", listen)[2], 2)

    def test_the_default_still_puts_itself_behind_serve(self):
        started, tailscale, code, _ = start()
        self.assertEqual(code, 0)
        self.assertEqual(tailscale[0], ["tailscale", "status", "--json"])
        self.assertIn(["tailscale", "serve", "--bg", "--https=443", "http://100.64.0.7:8790"], tailscale)
        self.assertEqual((started["host"], started["port"], started["ssl_context"]), ("100.64.0.7", 8790, None))

    def test_listen_alone_skips_the_lookup_but_keeps_its_own_certificate(self):
        write_own_certificate_pair(self)
        with mock.patch.object(server.ssl, "create_default_context") as context:
            started, tailscale, code, _ = start("--listen", "100.64.0.7:8790")
        self.assertEqual((code, tailscale), (0, []))
        self.assertIs(started["ssl_context"], context.return_value)


class FromHostJson(unittest.TestCase):
    """host.json decides: the signed API is on, only paired phones get in, and listen/tls say where and how."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        self.config = self.folder / "host.json"
        server.SIGNED_ONLY = False
        self.addCleanup(setattr, server, "SIGNED_ONLY", False)

    def host(self, **settings):
        hostkit.write(self.folder, capabilities={"chat": True, "legacy_routes": True}, **settings)
        return "--config", str(self.config)

    def test_a_proxy_host_is_loopback_http_signed_only_with_no_tailscale(self):
        started, tailscale, code, _ = start(*self.host(tls="proxy"))
        self.assertEqual((code, tailscale), (0, []))
        self.assertEqual((started["host"], started["port"], started["ssl_context"]), ("127.0.0.1", 8790, None))
        self.assertTrue(server.SIGNED_ONLY)
        self.assertEqual(server.SIGNED_ORIGIN, f"https://{hostkit.AUTHORITY}")

    def test_without_host_json_the_open_page_is_said(self):
        _, _, code, err = start("--behind-proxy")
        self.assertEqual(code, 0)
        self.assertIn("open to every device", err)
        _, _, code, err = start(*self.host(tls="proxy"))
        self.assertEqual(code, 0)
        self.assertNotIn("open to every device", err)

    def test_a_refused_serve_under_signed_only_says_nobody_gets_in(self):
        write_own_certificate_pair(self)  # the server runs on its own certificate then
        with mock.patch.object(server.ssl, "create_default_context"):
            _, _, code, err = start(*self.host(), serve_ok=False)
            self.assertEqual(code, 0)
            self.assertIn("nobody gets in", err)
            _, _, code, err = start(*self.host(browser_page=True), serve_ok=False)
            self.assertEqual(code, 0)
            self.assertNotIn("nobody gets in", err)

    def test_a_proxy_host_listens_where_told(self):
        started, _, code, _ = start(*self.host(tls="proxy", listen="[::1]:8795"))
        self.assertEqual((code, started["host"], started["port"]), (0, "::1", 8795))

    def own_certificate(self) -> tuple[Path, Path]:
        """A real certificate (the shared test one) and a stand-in for its key, in this test's folder."""
        import json
        from tests.call import hostkit
        cert, key = self.folder / "c.pem", self.folder / "k.pem"
        cert.write_text(json.loads((hostkit.FIXTURES / "tls-key-pin.json").read_text())["certificate_pem"])
        key.write_text("x")
        return cert, key

    def test_a_run_whose_https_the_description_doesnt_describe_says_so(self):
        cert, key = self.own_certificate()
        own = self.host(tls="own", listen="127.0.0.1:8790", cert=str(cert), key=str(key))
        with mock.patch.object(server.ssl, "create_default_context"):  # the key file here is a stand-in
            *_, said = start(*own)
            self.assertNotIn("vouches", said)  # serving what it names: nothing to say
            *_, said = start(*own, "--behind-proxy")
            self.assertIn("this run serves none", said)
            *_, said = start(*self.host(), "--cert", str(cert), "--key", str(key))
            self.assertIn("which the description doesn't name", said)
            *_, said = start(*self.host())
            self.assertNotIn("vouches", said)  # behind tailscale serve: no certificate of its own, none named

    def test_a_certificate_on_the_command_line_other_than_host_jsons_is_refused(self):
        # The paired phones take the certificate the description names: serving another would lock them out
        cert, key = self.own_certificate()
        other = self.folder / "other.pem"
        other.write_text(cert.read_text())
        config, *rest = self.host(tls="own", listen="192.168.1.9:8790", cert=str(cert), key=str(key))
        _, _, code, said = start(config, *rest, "--cert", str(other), "--key", str(key))
        self.assertNotEqual(code, 0)
        self.assertIn("is not the certificate", said)

    def test_a_host_whose_own_certificate_cant_be_read_doesnt_start(self):
        cert, key = self.folder / "c.pem", self.folder / "k.pem"
        cert.write_text("x")
        key.write_text("x")
        with mock.patch.object(server.ssl, "create_default_context"):
            _, _, code, said = start(*self.host(tls="own", listen="192.168.1.9:8790", cert=str(cert), key=str(key)))
        self.assertEqual(code, 1)
        self.assertIn("can't be read as a certificate", said)

    def test_an_own_certificate_host_never_runs_tailscale(self):
        cert, key = self.own_certificate()
        with mock.patch.object(server.ssl, "create_default_context") as context:
            started, tailscale, code, _ = start(*self.host(tls="own", listen="192.168.1.9:8790",
                                                                cert=str(cert), key=str(key)))
        self.assertEqual((code, tailscale), (0, []))
        self.assertEqual((started["host"], started["port"]), ("192.168.1.9", 8790))
        context.return_value.load_cert_chain.assert_called_once_with(cert, key)

    def test_the_tailscale_host_puts_itself_behind_serve(self):
        started, tailscale, code, _ = start(*self.host())
        self.assertEqual(code, 0)
        self.assertIn(["tailscale", "serve", "--bg", "--https=443", "http://100.64.0.7:8790"], tailscale)
        self.assertEqual((started["host"], started["ssl_context"]), ("100.64.0.7", None))
        self.assertTrue(server.SIGNED_ONLY)

    def test_browser_page_lets_the_origin_in(self):
        _, _, code, _ = start(*self.host(tls="proxy", browser_page=True))
        self.assertEqual(code, 0)
        self.assertFalse(server.SIGNED_ONLY)

    def test_signed_only_can_still_be_asked_for(self):
        _, _, code, _ = start(*self.host(tls="proxy", browser_page=True), "--signed-only")
        self.assertEqual(code, 0)
        self.assertTrue(server.SIGNED_ONLY)

    def test_the_command_line_wins_over_host_json(self):
        started, tailscale, code, _ = start(*self.host(tls="proxy"), "--behind-proxy", "--listen", "127.0.0.1:9000")
        self.assertEqual((code, started["port"]), (0, 9000))
        write_own_certificate_pair(self)
        with mock.patch.object(server.ssl, "create_default_context"):
            started, tailscale, code, _ = start(*self.host(tls="proxy"), "--listen", "100.64.0.7:8790")
        self.assertEqual((code, tailscale, started["host"]), (0, [], "100.64.0.7"))

    def test_a_certificate_for_a_proxy_host_is_refused_not_dropped(self):
        started, _, code, err = start(*self.host(tls="proxy"), "--cert", "c.pem", "--key", "k.pem")
        self.assertEqual((started, code), (None, 2))
        self.assertIn("proxy", err)

    def test_port_on_the_command_line_wins_over_listen(self):
        started, _, code, _ = start(*self.host(tls="proxy", listen="127.0.0.1:8795"), "--port", "9000")
        self.assertEqual((code, started["host"], started["port"]), (0, "127.0.0.1", 9000))

    def test_port_off_the_calls_under_tls_tailscale_is_refused_on_the_command_line_too(self):
        for argv in (("--port", "8791"), ("--host", "serve", "--port", "8791")):
            with self.subTest(argv=argv):
                started, _, code, err = start(*argv)
                self.assertEqual((started, code), (None, 2))
                self.assertIn("8790", err)
        started, _, code, err = start(*self.host(), "--port", "8791")
        self.assertEqual((started, code), (None, 2))
        for argv in (("--host", "tailscale"), ("--host", "serve"), ()):  # a certificate in hand: own, any port
            with self.subTest(argv=argv):
                started, tailscale, code, _ = start(*argv, "--port", "8791", "--cert", "c.pem", "--key", "k.pem")
                self.assertEqual((code, [c for c in tailscale if c[:2] == ["tailscale", "serve"]]), (1, []))  # files missing

    def test_listen_on_the_command_line_is_exact_behind_a_proxy_too(self):
        started, _, code, _ = start("--behind-proxy", "--listen", "127.0.0.1:8795", "--port", "9000")
        self.assertEqual((code, started["port"]), (0, 8795))

    def test_a_certificate_file_that_is_not_there_is_named(self):
        started, _, code, err = start(*self.host(tls="own", listen="127.0.0.1:8795", cert="/nowhere/c.pem",
                                                 key="/nowhere/k.pem"))
        self.assertEqual((started, code), (None, 1))
        self.assertIn("/nowhere/c.pem", err)

    def test_a_broken_host_json_does_not_start(self):
        started, _, code, err = start(*self.host(tls="proxy", cert="c.pem", key="k.pem"))
        self.assertEqual((started, code), (None, 1))
        self.assertIn("tls own", err)

    def test_no_tailscale_address_names_the_way_out(self):
        started, _, code, err = start(*self.host(), tailscale_ip="")
        self.assertEqual((started, code), (None, 1))
        self.assertIn(f'"tls": "own" or "proxy" in {self.config}', err)
        started, _, code, err = start(tailscale_ip="")
        self.assertEqual((started, code), (None, 1))
        self.assertIn("voice-call init", err)


class Init(unittest.TestCase):
    """`voice-call init` writes host.json once: from Tailscale, or from the address and tls given."""

    STATUS = json.dumps({"Self": {"DNSName": "m.tailnet.ts.net.", "TailscaleIPs": ["100.64.0.7"]}})

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        self.config = self.folder / "host.json"

    def init(self, *argv, tailscale=True, serves=True):
        """serves=False: `tailscale serve --bg` is refused, as for a user who is not Tailscale's operator (its
        status is a read any user may do, so that one answers either way)."""
        def run(cmd, *a, **k):
            if not tailscale:
                raise FileNotFoundError("tailscale")
            if cmd[:2] == ["tailscale", "status"]:
                return mock.Mock(stdout=self.STATUS, returncode=0)
            if cmd[:3] == ["tailscale", "serve", "--bg"]:
                return mock.Mock(stdout="", stderr="Access denied: serve config denied", returncode=0 if serves else 1)
            return mock.Mock(stdout="", stderr="", returncode=0)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("call.tailscale.subprocess.run", side_effect=run), \
                mock.patch("sys.argv", ["voice-call", "init", "--config", str(self.config), *argv]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = server.main()
        return code, out.getvalue(), err.getvalue()

    def written(self):
        return json.loads(self.config.read_text())

    def test_from_tailscale_serve_the_name(self):
        code, out, _ = self.init()
        self.assertEqual(code, 0)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        written = self.written()
        self.assertEqual((written["base_url"], written["tls"]), ("https://m.tailnet.ts.net/", "tailscale"))
        self.assertEqual(written["capabilities"], {"chat": True, "legacy_routes": True})
        self.assertNotIn("listen", written)
        self.assertIn("https://m.tailnet.ts.net/", out)

    def test_a_refused_serve_writes_nothing_and_says_what_tailscale_said(self):
        code, _, err = self.init(serves=False)  # the app takes no self-signed address, and this file is kept
        self.assertEqual((code, self.config.exists()), (1, False))
        self.assertIn("Access denied: serve config denied", err)

    def test_a_port_tls_tailscale_refuses_is_refused_before_tailscale_serve_is_pointed_at_it(self):
        with mock.patch("call.tailscale.serve") as serve:
            code, _, err = self.init("--listen", "100.64.0.7:8791")
        self.assertEqual((code, self.config.exists(), serve.call_count), (1, False, 0))
        self.assertIn("8790", err)

    def test_the_serve_target_is_the_address_being_written(self):
        commands = []
        with mock.patch("call.tailscale.serve", side_effect=lambda target: commands.append(target) or ""):
            code, _, _ = self.init("--listen", "100.64.0.9:8790")
        self.assertEqual((code, commands), (0, ["http://100.64.0.9:8790"]))
        self.assertEqual(self.written()["listen"], "100.64.0.9:8790")

    def test_without_tailscale_the_address_and_tls_are_the_users(self):
        code, _, err = self.init(tailscale=False)
        self.assertEqual((code, self.config.exists()), (1, False))
        self.assertIn("voice-call init --base-url https://this.computer.example/ --tls proxy", err)
        code, _, err = self.init("--base-url", "https://home.example/", tailscale=False)
        self.assertEqual((code, self.config.exists()), (1, False))
        self.assertIn("--tls", err)
        code, _, err = self.init("--tls", "proxy")  # Tailscale here, but its address is not the proxy's
        self.assertEqual((code, self.config.exists()), (1, False))
        self.assertIn("--base-url", err)
        code, _, _ = self.init("--base-url", "https://home.example/", "--tls", "proxy", "--listen", "127.0.0.1:8791",
                               "--label", "Spare", tailscale=False)
        self.assertEqual(code, 0)
        written = self.written()
        self.assertEqual((written["base_url"], written["tls"], written["listen"], written["label"]),
                         ("https://home.example/", "proxy", "127.0.0.1:8791", "Spare"))

    def test_settings_that_clash_write_nothing(self):
        code, _, err = self.init("--base-url", "https://home.example/", "--tls", "proxy", "--listen", "0.0.0.0:8790",
                                 tailscale=False)
        self.assertEqual((code, self.config.exists()), (1, False))
        self.assertIn("loopback", err)

    def test_an_existing_host_json_is_kept(self):
        self.init()
        before = self.config.read_text()
        code, out, _ = self.init("--base-url", "https://other.example/", "--tls", "own")
        self.assertEqual((code, self.config.read_text()), (0, before))
        self.assertIn("already there", out)


class Commands(unittest.TestCase):
    def test_api_v1_without_a_host_identity_refuses_to_start(self):
        started, _, code, err = start("--behind-proxy", "--api-v1")
        self.assertEqual((started, code), (None, 1))
        self.assertIn("--api-v1: cannot read host config", err)

    def test_devices_list_and_revoke(self):
        folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        config = folder / "host.json"
        config.write_text(json.dumps({
            "host_id": "00000000-0000-4000-8000-000000000001", "label": "M", "base_url": "https://m.example/",
            "tls_authority": "m.example", "updated_at": "2026-11-21T12:00:00Z",
            "database": str(folder / "host.sqlite3")}))
        store = HostStore(folder / "host.sqlite3")
        device = store.claim_pairing(store.new_pairing(), "ed25519", b"k" * 32, "Test phone").device_id
        store.close()
        out = io.StringIO()
        with mock.patch("sys.argv", ["voice-call", "devices", "revoke", device, "--config", str(config)]), \
                contextlib.redirect_stdout(out):
            self.assertEqual(server.main(), 0)
        with mock.patch("sys.argv", ["voice-call", "devices", "--config", str(config), "list"]), \
                contextlib.redirect_stdout(out):
            self.assertEqual(server.main(), 0)
        self.assertIn(f"{device}  revoked  ed25519  Test phone", out.getvalue())
        with mock.patch("sys.argv", ["voice-call", "devices", "--config", str(config), "revoke", "nope"]), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(server.main(), 1)


class Texts(unittest.TestCase):
    def test_a_text_only_moves_forward(self):
        tid = "ab" * 8
        server.write_json(server.TEXTS / f"{tid}.json", {"id": tid, "status": "sent", "words": "hi"}, private=True)
        self.addCleanup(lambda: (server.TEXTS / f"{tid}.json").unlink(missing_ok=True))
        self.assertTrue(server.advance_text(tid, "delivered"))
        self.assertTrue(server.advance_text(tid, "read"))
        self.assertFalse(server.advance_text(tid, "delivered"))  # never back
        self.assertFalse(server.advance_text(tid, "read"))
        self.assertEqual(server.read_json(server.TEXTS / f"{tid}.json")["status"], "read")
        self.assertFalse(server.advance_text("../etc/passwd", "read"))
        self.assertFalse(server.advance_text("cd" * 8, "read"))  # no such text
        self.assertFalse(server.advance_text(tid, "sent"))
        self.assertIn(tid, [r.get("id") for r in server.LocalHost().texts()])


class Backup(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        self.database = self.folder / "host.sqlite3"
        self.config = self.folder / "host.json"
        self.config.write_text(json.dumps({
            "host_id": "00000000-0000-4000-8000-000000000001", "label": "M", "base_url": "https://m.example/",
            "tls_authority": "m.example", "updated_at": "2026-11-21T12:00:00Z", "database": str(self.database)}))

    def run_backup(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = server.backup_main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_a_live_database_is_copied_privately_and_completely(self):
        store = HostStore(self.database)
        self.addCleanup(store.close)
        nonce = store.new_pairing()
        device = store.claim_pairing(nonce, "ed25519", b"k" * 32).device_id  # still in the WAL, store still open
        output = self.folder / "backup/application/host.sqlite3"
        code, out, _ = self.run_backup("--config", str(self.config), "--output", str(output))
        self.assertEqual(code, 0)
        summary = json.loads(out)
        self.assertEqual(summary["path"], str(output))
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(output.parent.stat().st_mode & 0o777, 0o700)
        self.assertFalse(list(output.parent.glob("*-wal")) + list(output.parent.glob(".*partial")))
        copy = sqlite3.connect(output)
        self.assertEqual(copy.execute("SELECT device_id FROM devices").fetchall(), [(device,)])
        copy.close()
        import hashlib
        self.assertEqual(summary["sha256"], hashlib.sha256(output.read_bytes()).hexdigest())

    def test_an_existing_output_is_never_overwritten(self):
        HostStore(self.database).close()
        output = self.folder / "copy.sqlite3"
        output.write_bytes(b"earlier")
        code, _, err = self.run_backup("--config", str(self.config), "--output", str(output))
        self.assertEqual((code, output.read_bytes()), (1, b"earlier"))
        self.assertIn("already exists", err)

    def test_a_shared_folder_is_refused(self):
        HostStore(self.database).close()
        shared = self.folder / "shared"
        shared.mkdir()
        shared.chmod(0o777)
        code, _, err = self.run_backup("--config", str(self.config), "--output", str(shared / "c.sqlite3"))
        self.assertEqual(code, 1)
        self.assertIn("writable by group or others", err)
        self.assertEqual(list(shared.iterdir()), [])

    def test_a_broken_config_is_a_clean_error(self):
        self.config.write_text("{not json")
        code, _, err = self.run_backup("--config", str(self.config), "--output", str(self.folder / "c.sqlite3"))
        self.assertEqual(code, 1)
        self.assertIn("backup failed", err)

    def test_no_database_is_an_error(self):
        code, _, err = self.run_backup("--config", str(self.config), "--output", str(self.folder / "c.sqlite3"))
        self.assertEqual(code, 1)
        self.assertFalse((self.folder / "c.sqlite3").exists())

    def test_the_subcommand_is_dispatched_before_the_server_parser(self):
        with mock.patch("sys.argv", ["voice-call", "backup", "--output", "x"]), \
                mock.patch.object(server, "backup_main", return_value=0) as backup_main:
            self.assertEqual(server.main(), 0)
        backup_main.assert_called_once_with(["--output", "x"])


if __name__ == "__main__":
    unittest.main()
