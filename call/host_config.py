"""Validated identity and advertised capabilities for one Henchline host."""

from __future__ import annotations

import datetime as dt
import enum
import functools
import json
import os
import re
import socket
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from call.canonical import RFC3339, rfc3339
from call import tailscale
from voice.state import CALL_PORT


API_VERSION = "1.0"
DEFAULT_CONFIG = Path.home() / ".config/henchline/host.json"
DEFAULT_DATABASE = Path.home() / ".local/share/henchline/host.sqlite3"
DEFAULT_KEY = Path.home() / ".local/share/henchline/keys/host.ed25519"
CAPABILITIES = {
    "chat", "calls", "files", "usage", "plans", "workflows",
    "delegated_agents", "notifications", "reminders",
    "legacy_routes",  # the server's own routes (crew, texts, the call...) also take a signed request
}
UTC_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
LOOPBACK = {"127.0.0.1", "::1"}  # addresses, not a name a resolver could change


class Tls(enum.StrEnum):
    """host.json's "tls": how the call server's https is done.
    TAILSCALE (the default): `tailscale serve` in front, a real certificate; its own certificate when Tailscale
    won't. OWN: its own certificate (host.json's cert and key, else the one install.sh made). PROXY: plain http on
    loopback; whoever serves base_url does https."""
    TAILSCALE = "tailscale"
    OWN = "own"
    PROXY = "proxy"


def utc_now() -> str:
    """RFC 3339 UTC to the second, the one form descriptors carry."""
    return rfc3339()


def own_name(path: Path = DEFAULT_CONFIG) -> str:
    """What this computer is called on the phone, for words the server sends it: host.json's label, else its own
    name. Read each time (a renamed computer needs no restart); never raises."""
    try:
        label = json.loads(Path(path).read_text()).get("label")
    except (OSError, ValueError, AttributeError):
        label = None
    label = "" if label is None else " ".join(str(label).split())[:80]
    return label or _machine_name_once()


@functools.lru_cache(maxsize=1)
def _machine_name_once() -> str:
    return machine_name()


def machine_name(me: dict | None = None) -> str:
    """This computer's own name, for a host.json without a label: its Tailscale name (as the tailnet shows it to
    phones), spelled the way the computer's hostname spells it when the two agree but for case, else the hostname.
    me: `tailscale status`'s Self when the caller has read it already (tailscale.self_node), else read here.
    Best effort: a missing or slow tailscale just leaves the hostname."""
    own = socket.gethostname().split(".")[0].strip()
    me = tailscale.self_node() if me is None else me
    # The tailnet's own name for it (MagicDNS, renamed in the admin console too), else the name it reports
    tailnet = tailscale.name_in(me).split(".")[0].strip() or str(me.get("HostName") or "").strip()
    if tailnet and own.lower() != tailnet.lower():
        return tailnet[:80]
    return (own or tailnet or "Computer")[:80]


def _label(value: Any) -> str:
    """host.json's label when it has one, else this computer's own name."""
    label = "" if value is None else str(value).strip()
    return label or machine_name()


def _utc_stamp(value: Any) -> str:
    text = str(value)
    if not UTC_STAMP.fullmatch(text):
        raise ValueError("updated_at must be RFC 3339 UTC to the second, like 2026-11-21T12:00:00Z")
    dt.datetime.strptime(text, RFC3339)  # a real date and time
    return text


def listen_address(text: str) -> tuple[str, int]:
    """ADDRESS:PORT (an IPv6 address in brackets, [::1]:8790) → (address, port), or ValueError."""
    host, sep, port = str(text).rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"expected ADDRESS:PORT, got {text!r}")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    elif ":" in host:
        raise ValueError("put an IPv6 address in brackets: [::1]:8790")
    return host, int(port)


class NetworkSettings(NamedTuple):
    """host.json's network settings, read by network_settings: see its docstring."""
    listen: tuple[str, int] | None
    tls: Tls
    cert: Path | None
    key: Path | None


def listen_text(host: str, port: int) -> str:
    """(host, port) → ADDRESS:PORT as listen_address reads it: an IPv6 address in brackets, [::1]:8790."""
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def serve_target(host: str, port: int) -> str:
    """The call server's address as `tailscale serve` proxies it: http://ADDRESS:PORT (tailscale.serve)."""
    return f"http://{listen_text(host, port)}"


def network_settings(raw: dict) -> NetworkSettings:
    """host.json's network settings (listen, tls, cert, key), checked against each other.

    listen: ADDRESS:PORT the server listens on; absent, the Tailscale address (tls tailscale or own) or loopback
    (proxy), on the call's port. tls: a Tls name. cert and key only go with tls own. A proxy takes nothing but
    loopback: plain http reachable off this machine would bypass the proxy's TLS. tls tailscale keeps the call's
    port: call.service takes the `tailscale serve` route down by it."""
    listen = raw.get("listen")
    listen = listen_address(listen) if listen is not None else None
    try:
        tls = Tls(str(raw.get("tls", Tls.TAILSCALE)))
    except ValueError:
        raise ValueError(f"tls must be one of {', '.join(t.value for t in Tls)}, not {raw['tls']!r}") from None
    cert = Path(str(raw["cert"])).expanduser() if raw.get("cert") is not None else None
    key = Path(str(raw["key"])).expanduser() if raw.get("key") is not None else None
    if (cert is None) != (key is None):
        raise ValueError("cert and key go together")
    if cert is not None and tls is not Tls.OWN:
        raise ValueError(f"cert and key go with tls own, not {tls}: a proxy does https itself, tailscale serve too")
    if tls is Tls.PROXY and listen is not None and listen[0] not in LOOPBACK:
        raise ValueError("tls proxy listens on loopback only (127.0.0.1 or [::1])")
    if tls is Tls.TAILSCALE and listen is not None:
        require_call_port(listen[1])
    return NetworkSettings(listen, tls, cert, key)


def require_call_port(port: int) -> None:
    """With tls tailscale the server stays on the call's port, from host.json and from the command line alike:
    call.service takes the `tailscale serve` route down on stop by that port (ExecStopPost), and the https name
    is the phones' address anyway, so the port behind it is nobody's business. ValueError otherwise."""
    if port != CALL_PORT:
        raise ValueError(f"tls tailscale listens on port {CALL_PORT}: another port goes with tls own or proxy in "
                         "host.json, or --host tailscale, --behind-proxy or --cert on the command line")


def _origin(base_url: str) -> tuple[str, str]:
    """(base_url with one trailing slash, its lowercase authority), or ValueError."""
    base_url = str(base_url).rstrip("/") + "/"
    parsed = urlsplit(base_url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment
            or parsed.username is not None or parsed.password is not None or parsed.path != "/"):
        raise ValueError("base_url must be an HTTPS origin, like https://host.example/")
    return base_url, parsed.netloc.lower()


@dataclass(frozen=True)
class HostConfig:
    host_id: str
    label: str
    base_url: str
    tls_authority: str
    descriptor_seq: int
    updated_at: str
    capabilities: dict[str, bool]
    database: Path = DEFAULT_DATABASE
    key_file: Path = DEFAULT_KEY
    min_app_version: int = 1
    api_version: str = API_VERSION
    ledger_days: int = 30  # how long the host keeps chat events (agents' texts, messages sent over v1)
    listen: tuple[str, int] | None = None  # where the server listens (see network_settings); None: its default
    tls: Tls = Tls.TAILSCALE  # how https is done
    cert: Path | None = None  # with tls own: the certificate and its key (else the one install.sh made)
    key: Path | None = None
    # True: the unpaired browser call page (and any program sending its Origin) gets in. False: the server's
    # routes take only requests signed by a paired phone (server.trusted)
    browser_page: bool = False

    @classmethod
    def from_dict(cls, raw: Any) -> "HostConfig":
        if not isinstance(raw, dict):
            raise ValueError("host config must be an object")
        try:
            host_id = str(uuid.UUID(str(raw["host_id"])))
            label = _label(raw.get("label"))
            base_url, expected = _origin(raw["base_url"])
            authority = str(raw["tls_authority"]).lower()
            seq = int(raw.get("descriptor_seq", 1))
            minimum = int(raw.get("min_app_version", 1))
            updated_at = _utc_stamp(raw["updated_at"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid host identity: {exc}") from exc
        if authority != expected:
            raise ValueError("tls_authority must exactly match base_url authority")
        if not label or len(label) > 80 or re.search(r"[\x00-\x1f\x7f]", label):
            raise ValueError("label must be 1..80 printable characters")
        if seq < 1 or minimum < 1:
            raise ValueError("descriptor_seq and min_app_version must be positive")
        capabilities = raw.get("capabilities", {})
        if not isinstance(capabilities, dict) or any(k not in CAPABILITIES or not isinstance(v, bool)
                                                    for k, v in capabilities.items()):
            raise ValueError("capabilities contain an unknown name or non-boolean value")
        ledger_days = raw.get("ledger_days", 30)
        if not isinstance(ledger_days, int) or isinstance(ledger_days, bool) or not 1 <= ledger_days <= 3650:
            raise ValueError("ledger_days must be a whole number of days, 1..3650")
        api_version = str(raw.get("api_version", API_VERSION))
        if api_version != API_VERSION:
            raise ValueError(f"api_version {api_version} is not supported (this host speaks {API_VERSION})")
        try:
            network = network_settings(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid network settings: {exc}") from exc
        browser_page = raw.get("browser_page", False)
        if not isinstance(browser_page, bool):
            raise ValueError("browser_page must be true or false")
        return cls(
            host_id=host_id,
            label=label,
            base_url=base_url,
            tls_authority=authority,
            descriptor_seq=seq,
            updated_at=updated_at,
            capabilities={name: bool(capabilities.get(name, False)) for name in sorted(CAPABILITIES)},
            database=Path(raw.get("database", DEFAULT_DATABASE)).expanduser(),
            key_file=Path(raw.get("key_file", DEFAULT_KEY)).expanduser(),
            min_app_version=minimum,
            api_version=api_version,
            ledger_days=ledger_days,
            listen=network.listen,
            tls=network.tls,
            cert=network.cert,
            key=network.key,
            browser_page=browser_page,
        )

    @classmethod
    def load(cls, path: Path = DEFAULT_CONFIG) -> "HostConfig":
        try:
            raw = json.loads(Path(path).read_text())
        except (OSError, ValueError) as exc:
            raise ValueError(f"cannot read host config {path}: {exc}") from exc
        return cls.from_dict(raw)

    def validate_private_paths(self) -> None:
        for path in (self.database, self.key_file):
            if path.exists() and path.stat().st_mode & 0o077:
                raise ValueError(f"{path} must not be accessible by group or others")


def initialize(path: Path, *, label: str, base_url: str, capabilities: dict[str, bool], now: str | None = None,
               tls: Tls | None = None, listen: str | None = None) -> HostConfig:
    """Create a stable host config without overwriting an existing identity.

    A blank label is this computer's own name (machine_name), written down so it stays put. tls and listen (as
    ADDRESS:PORT) are written when given (network_settings checks them); absent ones keep their defaults.

    Everything is validated before the file exists, so a bad base URL or label
    leaves no half-made identity behind.
    """
    path = Path(path)
    if path.exists():
        return HostConfig.load(path)
    base, authority = _origin(base_url)
    data = {
        "host_id": str(uuid.uuid4()),
        "label": _label(label),
        "base_url": base,
        "tls_authority": authority,
        "api_version": API_VERSION,
        "descriptor_seq": 1,
        "updated_at": now or utc_now(),
        "min_app_version": 1,
        "capabilities": capabilities,
    }
    for name, value in (("tls", tls), ("listen", listen)):
        if value is not None:
            data[name] = str(value)
    config = HostConfig.from_dict(data)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as output:
        json.dump(data, output, sort_keys=True, indent=2)
        output.write("\n")
    return config
