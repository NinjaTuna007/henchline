"""Host signing identity, the host.json `init` command and the local pairing-code command."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import time
from pathlib import Path

from call.canonical import b64url, canonical_json, fingerprint, rfc3339
from call.host_config import (DEFAULT_CONFIG, HostConfig, Tls, initialize, listen_text, machine_name, network_settings,
                              serve_target)
from call import tailscale
from call.host_store import PAIRING_LIFETIME, HostStore
from voice.state import CALL_PORT, CALL_TLS

INIT_CAPABILITIES = {"chat": True, "legacy_routes": True}  # what a host.json made by `init` offers paired phones


def served_certificate(config: HostConfig) -> Path | None:
    """The certificate this computer's call server serves itself, by host.json: with tls own, its cert, else the
    one install.sh call made. None with tls tailscale or proxy: `tailscale serve` or the user's proxy does https
    there, with a certificate this computer doesn't hold."""
    if config.tls is not Tls.OWN:
        return None
    return config.cert or CALL_TLS / "cert.pem"


def tls_key_sha256(certificate: Path) -> str:
    """Hex SHA-256 of a certificate's public key (its SubjectPublicKeyInfo, DER), the first certificate of the file:
    the one a server presents. What a phone pins: a renewed certificate with the same key still matches."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    try:
        leaf = x509.load_pem_x509_certificate(certificate.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f"{certificate} can't be read as a certificate ({exc})") from None
    key = leaf.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(key).hexdigest()


def password_key_of(key_file: Path) -> bytes:
    """The public half of the X25519 key beside key_file, made the first time."""
    from call import password_requests
    return password_requests.public_bytes(
        password_requests.load_or_create_host_key(password_requests.host_key_path(key_file)))


class HostSigner:
    def __init__(self, key, password_key: bytes = b""):
        self.key = key
        self.password_key = password_key  # host.x25519's public half, which phones seal passwords to; b"": none

    @classmethod
    def load_or_create(cls, path: Path) -> "HostSigner":
        """The Ed25519 key at path, and the X25519 password key beside it (call/password_requests.py), each made
        (0600) the first time."""
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.exists():
            if path.stat().st_mode & 0o077:
                raise ValueError(f"{path} must be mode 0600")
            raw = path.read_bytes()
            if len(raw) != 32:
                raise ValueError(f"{path} is not a raw Ed25519 private key")
            return cls(Ed25519PrivateKey.from_private_bytes(raw), password_key_of(path))
        key = Ed25519PrivateKey.generate()
        from cryptography.hazmat.primitives import serialization
        raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                serialization.NoEncryption())
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(raw)
        return cls(key, password_key_of(path))

    def public_bytes(self) -> bytes:
        from cryptography.hazmat.primitives import serialization
        return self.key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)

    def sign(self, data: bytes) -> bytes:
        return self.key.sign(data)

    def published(self, config: HostConfig, store: HostStore, capabilities: dict[str, bool] | None = None) -> dict:
        """The descriptor this host advertises: content-addressed in its store, so any change of content gets a
        higher descriptor_seq and a fresh updated_at by itself (host.json's sequence is the floor).

        Restoring host.sqlite3 from an older backup rewinds the published sequence: raise descriptor_seq in
        host.json above the highest one phones and the directory have seen first, or they refuse the next
        descriptor as stale."""
        draft = self.descriptor(config, capabilities)
        content = {k: v for k, v in draft.items() if k not in ("descriptor_seq", "updated_at", "signature")}
        digest = hashlib.sha256(canonical_json(content)).hexdigest()
        now = rfc3339()
        seq, updated_at = store.publish(digest, config.descriptor_seq, now)
        return self.descriptor(config, capabilities, seq=seq, updated_at=updated_at)

    def descriptor(self, config: HostConfig, capabilities: dict[str, bool] | None = None, *,
                   seq: int | None = None, updated_at: str | None = None) -> dict:
        """The signed descriptor; capabilities narrows what config enables to what is actually served. With a
        certificate of its own (served_certificate) it names that certificate's key, tls_key_sha256: signed by
        this computer's key, which a phone has compared at pairing, it lets the phone take exactly that
        certificate with no authority behind it. ValueError when that certificate can't be read."""
        descriptor = {
            "schema": "henchline.host/v1",
            "host_id": config.host_id,
            "label": config.label,
            "base_url": config.base_url,
            "tls_authority": config.tls_authority,
            "api_version": config.api_version,
            "descriptor_seq": config.descriptor_seq if seq is None else seq,
            "updated_at": config.updated_at if updated_at is None else updated_at,
            "host_signing_key": b64url(self.public_bytes()),
            "host_key_algorithm": "ed25519",
            "min_app_version": config.min_app_version,
            "capabilities": config.capabilities if capabilities is None else capabilities,
        }
        if self.password_key:
            descriptor["password_key"] = b64url(self.password_key)
        if (certificate := served_certificate(config)) is not None:
            descriptor["tls_key_sha256"] = tls_key_sha256(certificate)
        descriptor["signature"] = b64url(self.sign(canonical_json(descriptor)))
        return descriptor


WITHOUT_TAILSCALE_HINT = (
    "say where the phones reach this computer, and how https is done:\n"
    "  voice-call init --base-url https://this.computer.example/ --tls proxy"
    "   (plain http on 127.0.0.1:%d; your proxy does https)\n"
    "  voice-call init --base-url https://this.computer.example:%d/ --tls own --listen 0.0.0.0:%d"
    "   (its own certificate: cert and key in host.json, else the self-signed one install.sh call makes; a paired "
    "phone takes it by its key)" % (CALL_PORT, CALL_PORT, CALL_PORT))


def init_main(argv: list[str]) -> int:
    """`voice-call init`: this computer's host.json, written once (an existing one is kept and shown). Without
    --base-url it is this computer's `tailscale serve` name, once the call server's address is behind it
    (tailscale.serve, the same write the server does at every start), and nothing else: the Henchline app takes
    no other certificate. Without that the address and --tls are the user's to give. install.sh call runs it
    before the server starts, so a fresh install takes only paired phones."""
    parser = argparse.ArgumentParser(prog="voice-call init", description="Write this computer's host.json: its "
                                     "identity and address for the phones, once")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--base-url", default="", metavar="URL",
                        help="the https address phones reach this computer at (default: from Tailscale)")
    parser.add_argument("--label", default="", help="what this computer is called on the phone (default: its name)")
    parser.add_argument("--tls", type=Tls, choices=list(Tls),
                        help="tailscale (default with Tailscale): `tailscale serve` in front, its own certificate when "
                             "Tailscale won't; own: its own certificate (install.sh makes one); proxy: plain http on "
                             "loopback, the proxy serving the address does https")
    parser.add_argument("--listen", metavar="ADDRESS:PORT",
                        help="listen exactly here (default: the Tailscale address, or loopback behind a proxy)")
    args = parser.parse_args(argv)
    if args.config.exists():
        try:
            config = HostConfig.load(args.config)
        except ValueError as exc:
            print(f"{exc}: fix {args.config}", file=sys.stderr)
            return 1
        print(f"{args.config} is already there: {config.label} at {config.base_url}")
        return 0
    base_url, tls = args.base_url, args.tls
    me = tailscale.self_node()  # once: the address, the name and (for a blank label) the machine's name come from it
    if not base_url:
        if tls not in (None, Tls.TAILSCALE):  # the one address init finds by itself is the `tailscale serve` name
            print(f"--tls {tls} needs --base-url: the address your proxy or certificate answers at", file=sys.stderr)
            return 1
        tls = Tls.TAILSCALE
        try:  # the settings as host.json would check them, before `tailscale serve` is pointed anywhere
            settings = network_settings({"tls": tls, **({"listen": args.listen} if args.listen else {})})
        except ValueError as exc:
            print(f"not written: {exc}", file=sys.stderr)
            return 1
        address, port = settings.listen or (tailscale.ipv4_in(me), CALL_PORT)
        name = tailscale.name_in(me)
        if not name or not address:
            why_not = "no Tailscale name or address (is it installed and up? sudo tailscale up)"
        else:
            why_not = tailscale.serve(serve_target(address, port))
        if why_not:
            print(f"{why_not}; or {WITHOUT_TAILSCALE_HINT}", file=sys.stderr)
            return 1
        base_url = f"https://{name}/"
    if tls is None:
        print(f"with --base-url, say how https is done: --tls {', '.join(t.value for t in Tls)}", file=sys.stderr)
        return 1
    try:
        config = initialize(args.config, label=args.label or machine_name(me), base_url=base_url,
                            capabilities=INIT_CAPABILITIES, tls=tls, listen=args.listen)
    except ValueError as exc:
        print(f"not written: {exc}", file=sys.stderr)
        return 1
    listening = f", listening on {listen_text(*config.listen)}" if config.listen else ""
    print(f"{args.config}: {config.label} at {config.base_url} (tls {config.tls}{listening})")
    return 0


def devices_main(argv: list[str]) -> int:
    """`voice-call devices list` and `voice-call devices revoke DEVICE_ID`: the host owner's side of
    removal, for a phone that is lost or was paired by someone else."""
    parser = argparse.ArgumentParser(prog="voice-call devices")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    sub = parser.add_subparsers(dest="action", required=True)
    config = argparse.ArgumentParser(add_help=False)  # --config may also follow the action
    config.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    sub.add_parser("list", parents=[config], help="every phone ever paired, revoked ones too")
    revoke = sub.add_parser("revoke", parents=[config], help="that phone's key stops working at once")
    revoke.add_argument("device_id")
    args = parser.parse_args(argv)
    store = HostStore(HostConfig.load(args.config).database)
    try:
        if args.action == "list":
            for device in store.devices():
                state = "revoked" if device["revoked_at"] else "active"
                print(f"{device['device_id']}  {state:7}  {device['algorithm']:7}  {device['label']}")
            return 0
        if not store.revoke(args.device_id.lower()):
            print(f"no device {args.device_id}", file=sys.stderr)
            return 1
        print(f"revoked {args.device_id}")
        return 0
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="voice-call pair", description="Show a five-minute code that pairs a phone")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--json", action="store_true", help="the code as one JSON line (for a QR code or a script)")
    args = parser.parse_args(argv)
    config = HostConfig.load(args.config)
    config.validate_private_paths()
    signer = HostSigner.load_or_create(config.key_file)
    store = HostStore(config.database)
    now = time.time()
    nonce = store.new_pairing(now)
    store.close()
    expires = dt.datetime.fromtimestamp(int(now + PAIRING_LIFETIME), dt.timezone.utc)
    key = b64url(signer.public_bytes())
    if args.json:
        print(json.dumps({
            "schema": "henchline.pair/v1",
            "host_id": config.host_id,
            "label": config.label,
            "base_url": config.base_url,
            "tls_authority": config.tls_authority,
            "host_signing_key": key,
            "host_key_algorithm": "ed25519",
            "fingerprint": fingerprint(signer.public_bytes()),
            "nonce": nonce,
            "expires_at": rfc3339(expires.timestamp()),
        }, separators=(",", ":")))
        return 0
    print(f"Pair a phone with {config.label}: in Henchline, Settings, Computers, Pair a computer.\n"
          f"  Address:      {config.base_url}\n"
          f"  Fingerprint:  {fingerprint(signer.public_bytes())}   (the phone shows it too: they must match)\n"
          f"  Code:         {nonce[:5]}-{nonce[5:]}   (one use, until {expires.astimezone().strftime('%H:%M')})")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
