"""What this machine asks Tailscale: who it is (self_node), what `tailscale serve` proxies at its https
root (serve_root), and the one write, putting the call server behind `tailscale serve` (serve). The call server
does the write at every start; `voice-call init` does the same write before it records the serve name as this
computer's address, since only the write tells whether this user may (the operator: `sudo tailscale set
--operator=$USER`) and whether the tailnet has HTTPS enabled."""

from __future__ import annotations

import json
import re
import subprocess

SERVE_ROOT = re.compile(r"\|-- / proxy (\S+)")  # `tailscale serve status`: what it proxies at https root
# `tailscale status` and `serve status` answer from the local daemon at once: slower means tailscaled is stuck,
# and a name lookup (machine_name) or welcome home's look at a peer must not hang on it
STATUS_TIMEOUT_S = 5
SERVE_TIMEOUT_S = 15  # `serve --bg` talks to the control plane (the https name, the certificate): a slow link is fine


def status() -> dict:
    """`tailscale status --json`: this machine ("Self") and its peers ("Peer"), or {} when Tailscale is missing,
    down or slow (STATUS_TIMEOUT_S)."""
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True,
                             timeout=STATUS_TIMEOUT_S, check=False).stdout
        return dict(json.loads(out) or {})
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return {}


def self_node() -> dict:
    """This machine as `tailscale status --json` describes it (its "Self": DNSName, TailscaleIPs, HostName...),
    or {} without Tailscale."""
    me = status().get("Self")
    return dict(me) if isinstance(me, dict) else {}


def serve_root() -> str | None:
    """What `tailscale serve` proxies at this machine's https root: "" when nothing, the target when something
    is, None when Tailscale won't say (not installed, not up). A read any local user may do: it says nothing
    about whether this user may change it (serve does)."""
    try:
        done = subprocess.run(["tailscale", "serve", "status"], capture_output=True, text=True,
                              timeout=STATUS_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    found = SERVE_ROOT.search(done.stdout)
    return found.group(1) if found else ""


def serve(target: str) -> str:
    """Put the call server at target (http://ADDRESS:PORT, as host_config.serve_target spells it) behind
    `tailscale serve` (https on this machine's Tailscale name, a real certificate): "" when it is, else why not,
    in Tailscale's own words (this user may not configure it, HTTPS is off for the tailnet, Tailscale is down) or
    ours when the https root already serves something else, which is left alone. Idempotent: the same target
    again is a no-op for Tailscale."""
    root = serve_root()
    if root is None:
        return "tailscale serve won't answer (is Tailscale installed and up?)"
    if root not in ("", target):
        return f"tailscale serve already proxies {root} at the https root: left alone"
    try:
        done = subprocess.run(["tailscale", "serve", "--bg", "--https=443", target], capture_output=True, text=True,
                              timeout=SERVE_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"tailscale serve failed to run: {exc}"
    if done.returncode != 0:
        return f"tailscale serve refused: {' '.join(done.stderr.split())[:200]}"
    return ""


def ipv4_in(me: dict) -> str:
    """The IPv4 Tailscale address in a Self (self_node), "" without one."""
    return next((ip for ip in me.get("TailscaleIPs") or [] if "." in ip), "")


def name_in(me: dict) -> str:
    """The tailnet name (MagicDNS, what `tailscale serve` answers at) in a Self, "" without one."""
    return str(me.get("DNSName") or "").rstrip(".")

