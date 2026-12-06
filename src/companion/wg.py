"""Shared WireGuard helpers used by route handlers and the startup supervisor."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
import socket
import time
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web

from companion import atomicio, paths
from companion.pathguard import confine

logger = logging.getLogger(__name__)

_TUNNEL_RE = re.compile(r"^[a-zA-Z0-9_]{1,15}$")

# Runtime location wg-quick reads from. Ephemeral (container layer) — wiped on
# every add-on restart, so it must never be the source of truth.
_WG_CONFIG_DIR = Path("/etc/wireguard")

# Source of truth: persistent, lives in the mapped HA config volume (mounted
# at /homeassistant on Supervisor, /config in the dev/integration stack) so it
# survives restarts and is viewable/editable via the File Editor add-on. Both
# the REST endpoint (hactl) and the startup supervisor read/write here, which
# keeps the two in sync. /etc/wireguard is regenerated from this on demand.
_PERSIST_DIR = paths.hactl_dir()


def _persist_path(tunnel: str, persist_dir: Path = _PERSIST_DIR) -> Path:
    """Path of a tunnel's canonical (persistent) config.

    ``tunnel`` is already allowlisted by :func:`_validate_tunnel`; confining the
    file to its directory as well is what makes that visible to CodeQL, which
    does not model a regex fullmatch as a path sanitizer.
    """
    return confine(persist_dir, f"{tunnel}.conf")


def _runtime_path(tunnel: str) -> Path:
    """Path of a tunnel's runtime config in /etc/wireguard (confined, as :func:`_persist_path`)."""
    return confine(_WG_CONFIG_DIR, f"{tunnel}.conf")


def materialize(tunnel: str, persist_dir: Path | None = None) -> bool:
    """Copy the persistent config into /etc/wireguard so wg-quick can use it.

    Returns False when no persistent config exists for the tunnel. ``persist_dir``
    resolves to the module default at call time so tests can monkeypatch it.
    """
    persist_dir = persist_dir if persist_dir is not None else _PERSIST_DIR
    src = _persist_path(tunnel, persist_dir)
    if not src.exists():
        return False
    _WG_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    dst = _runtime_path(tunnel)
    # 0600 from the first byte (D-21): write_text then chmod left the private key world-readable in between.
    atomicio.atomic_write(dst, src.read_text(encoding="utf-8"), mode=0o600)
    return True


def save_config(tunnel: str, conf_text: str, persist_dir: Path | None = None) -> Path:
    """Validate, persist, and materialize a tunnel config.

    Writes the canonical copy to the persistent ``persist_dir`` (the source of
    truth, shared by the REST endpoint and the startup supervisor) and mirrors
    it into /etc/wireguard for wg-quick. Raises HTTPBadRequest on invalid input.
    """
    persist_dir = persist_dir if persist_dir is not None else _PERSIST_DIR
    conf_text = _normalize_conf(conf_text)
    _validate_conf(conf_text)
    persist_dir.mkdir(parents=True, exist_ok=True)
    persist = _persist_path(tunnel, persist_dir)
    atomicio.atomic_write(persist, conf_text, mode=0o600)
    materialize(tunnel, persist_dir)
    return persist


def _validate_tunnel(name: str) -> str:
    """Validate and return tunnel name; raise 400 on bad input."""
    if not _TUNNEL_RE.fullmatch(name):
        raise web.HTTPBadRequest(text="Invalid tunnel name: must be 1-15 alphanumeric/underscore characters")
    return name


def _conf_from_json(data: dict[str, object]) -> str:
    """Convert structured JSON to WireGuard .conf format."""
    iface = data.get("interface")
    if not isinstance(iface, dict):
        raise web.HTTPBadRequest(text="Missing or invalid 'interface' object")

    private_key = iface.get("private_key")
    address = iface.get("address")
    if not private_key or not address:
        raise web.HTTPBadRequest(text="interface.private_key and interface.address are required")

    lines = ["[Interface]", f"PrivateKey = {private_key}", f"Address = {address}"]
    if dns := iface.get("dns"):
        lines.append(f"DNS = {dns}")

    peers = data.get("peers")
    if not isinstance(peers, list) or len(peers) == 0:
        raise web.HTTPBadRequest(text="At least one peer is required")

    for peer in peers:
        if not isinstance(peer, dict):
            raise web.HTTPBadRequest(text="Each peer must be an object")
        pub = peer.get("public_key")
        allowed = peer.get("allowed_ips")
        if not pub or not allowed:
            raise web.HTTPBadRequest(text="peer.public_key and peer.allowed_ips are required")
        lines.append("")
        lines.append("[Peer]")
        lines.append(f"PublicKey = {pub}")
        if endpoint := peer.get("endpoint"):
            lines.append(f"Endpoint = {endpoint}")
        lines.append(f"AllowedIPs = {allowed}")
        if keepalive := peer.get("persistent_keepalive"):
            lines.append(f"PersistentKeepalive = {keepalive}")

    lines.append("")  # trailing newline
    return "\n".join(lines)


# WireGuard config keys are a fixed vocabulary, which lets us reconstruct a
# config whose line breaks were eaten by an HA add-on options text field (a
# single-line `str`), e.g. a paste that arrives as
# "[Interface]PrivateKey=...Address=...[Peer]PublicKey=...". We put each section
# header and key=value on its own line so wg-quick can parse it.
_WG_KEYS = (
    "PrivateKey",
    "Address",
    "ListenPort",
    "FwMark",
    "DNS",
    "MTU",
    "Table",
    "PreUp",
    "PostUp",
    "PreDown",
    "PostDown",
    "SaveConfig",
    "PublicKey",
    "PresharedKey",
    "AllowedIPs",
    "Endpoint",
    "PersistentKeepalive",
)
# Horizontal whitespace only, and a host that cannot contain a newline: with
# `\s*` and `[^\]]+` a match could run across lines, and a body of bare
# `Endpoint=` lines backtracked for ~30 s. One line is now the unit of work.
_ENDPOINT_RE = re.compile(r"^Endpoint[ \t]*=[ \t]*\[?([^\]\n]+)\]?:(\d+)[ \t]*$", re.MULTILINE)
_HOSTPORT_RE = re.compile(r"^\[?([^\]]+)\]?:(\d+)$")

# No surrounding `\s*`: a leading one is retried from every offset of a
# whitespace run (quadratic — CodeQL py/polynomial-redos), and _normalize_conf
# strips each line afterwards anyway, so the output is the same.
_WG_SECTION_RE = re.compile(r"(\[(?:Interface|Peer)\])", re.IGNORECASE)
# Match a known key immediately followed by '='. No word-boundary requirement —
# a value may abut the next key with no separator (e.g. "…:51826AllowedIPs=…").
# Case-sensitive PascalCase keeps this from tripping on base64 key material.
# Anchored on the key itself for the same reason as _WG_SECTION_RE.
_WG_KEY_RE = re.compile(r"(" + "|".join(_WG_KEYS) + r")\s*=\s*")

# Line-level only (the line is already split, so no base64 run can be mistaken
# for a key): wg-quick matches its own keys case-sensitively and hands the rest
# to `wg`, so `address = …` would fail. We write the canonical spelling.
_WG_KEY_LINE_RE = re.compile(r"^([A-Za-z]+)[ \t]*=[ \t]*(.*)$")
_WG_KEY_CANON = {key.lower(): key for key in _WG_KEYS}
_WG_SECTION_CANON = {"[interface]": "[Interface]", "[peer]": "[Peer]"}

# What a browser, chat app or editor slips into a paste: no-break and narrow
# spaces become plain spaces; the BOM and zero-width marks vanish.
_PASTE_CHARS = str.maketrans(
    {
        "\u00a0": " ",
        "\u2007": " ",
        "\u202f": " ",
        "\ufeff": None,
        "\u200b": None,
        "\u200c": None,
        "\u200d": None,
        "\u2060": None,
    }
)

# A run this long from the base64 alphabet is treated as key material and never
# echoed back in an error. WireGuard keys are 44 characters.
_KEY_MATERIAL_RE = re.compile(r"[A-Za-z0-9+/]{20,}={0,2}")


def _canonical_line(line: str) -> str:
    """Spell a section header or known key the way wg-quick expects it."""
    if (section := _WG_SECTION_CANON.get(line.lower())) is not None:
        return section
    m = _WG_KEY_LINE_RE.match(line)
    if m and (key := _WG_KEY_CANON.get(m.group(1).lower())) is not None:
        return f"{key} = {m.group(2)}"
    return line


def _normalize_conf(content: str) -> str:
    """Rebuild a wg.conf from whatever a person pasted.

    Idempotent on already well-formed input. Each ``[Interface]``/``[Peer]``
    header and each known ``Key = Value`` is placed on its own line. Values are
    preserved verbatim (only the key token and surrounding ``=`` are touched), so
    base64 keys, IPs, and ``host:port`` endpoints are unaffected.

    Everything before the first section header is dropped. That is where the
    YAML around a config lands when someone pastes our whole setup snippet
    (``vpn: enabled: true tunnel: wg0 config: |``) into the single-line form
    field — wg-quick refuses such a line, and nothing in it is WireGuard.
    """
    content = content.replace("\r\n", "\n").replace("\r", "\n").translate(_PASTE_CHARS)
    content = _WG_SECTION_RE.sub(lambda m: "\n" + m.group(1) + "\n", content)
    content = _WG_KEY_RE.sub(lambda m: "\n" + m.group(1) + " = ", content)
    lines = [_canonical_line(line.strip()) for line in content.splitlines() if line.strip()]
    first = next((i for i, line in enumerate(lines) if line in _WG_SECTION_CANON.values()), 0)
    if first:
        logger.info("ignored %d line(s) before the first section (not WireGuard, e.g. YAML around a paste)", first)
        lines = lines[first:]
    return "\n".join(lines) + "\n" if lines else content


def _describe_line(line: str) -> str:
    """Name an unrecognized line for an error message without leaking a key."""
    head = line.split("=", 1)[0].strip() if "=" in line else line
    head = _KEY_MATERIAL_RE.sub("<redacted>", head)
    return head if len(head) <= 40 else head[:40] + "…"


def _validate_conf(content: str) -> None:
    """Validate a normalized WireGuard .conf before wg-quick sees it.

    Beyond the required sections, every line must be a section header, a key
    wg-quick knows, or a comment — the check wg-quick itself makes, run early so
    the refusal can say which line and stays free of key material.
    """
    if "[Interface]" not in content:
        raise web.HTTPBadRequest(text="Config must contain an [Interface] section")
    if "[Peer]" not in content:
        raise web.HTTPBadRequest(text="Config must contain at least one [Peer] section")
    if "PrivateKey" not in content:
        raise web.HTTPBadRequest(text="Config must contain a PrivateKey in [Interface]")
    for n, raw in enumerate(content.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or line in _WG_SECTION_CANON.values():
            continue
        m = _WG_KEY_LINE_RE.match(line)
        if m is None or m.group(1) not in _WG_KEYS:
            raise web.HTTPBadRequest(text=f"Config line {n} is not WireGuard: {_describe_line(line)!r}")


def _humanize_bytes(n: int) -> str:
    """Render a byte count like wg does (e.g. '1.23 KiB')."""
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TiB"  # unreachable, keeps type checkers happy


def _humanize_age(secs: int) -> str:
    """Render an age in seconds compactly (e.g. '1m46s', '2h3m')."""
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m{secs % 60}s"
    if secs < 86400:
        return f"{secs // 3600}h{(secs % 3600) // 60}m"
    return f"{secs // 86400}d{(secs % 86400) // 3600}h"


def _parse_wg_dump(output: str, *, now: int | None = None) -> dict[str, object]:
    """Parse ``wg show <iface> dump`` (tab-separated) into a structured dict.

    Unlike the human ``wg show`` output, the dump form gives the handshake as a
    Unix timestamp and transfer as raw byte counts, so rx/tx and a numeric
    handshake age are reliable. Field layout:

      interface line: private_key  public_key  listen_port  fwmark
      peer line:      public_key  preshared_key  endpoint  allowed_ips \
                      latest_handshake  transfer_rx  transfer_tx  keepalive
    """
    now = int(time.time()) if now is None else now
    result: dict[str, object] = {"interface": {}, "peers": []}
    lines = output.splitlines()
    if not lines:
        return result

    iface_fields = lines[0].split("\t")
    if len(iface_fields) >= 3:
        result["interface"] = {
            "public_key": iface_fields[1],
            "listening_port": int(iface_fields[2]) if iface_fields[2].isdigit() else iface_fields[2],
        }

    peers: list[dict[str, object]] = []
    for line in lines[1:]:
        f = line.split("\t")
        if len(f) < 7:
            continue
        handshake_ts = int(f[4]) if f[4].isdigit() else 0
        age = now - handshake_ts if handshake_ts > 0 else None
        rx = int(f[5]) if f[5].isdigit() else 0
        tx = int(f[6]) if f[6].isdigit() else 0
        peers.append(
            {
                "public_key": f[0],
                "endpoint": f[2] if f[2] != "(none)" else "",
                "allowed_ips": f[3],
                "latest_handshake": _humanize_age(age) if age is not None else "never",
                "latest_handshake_secs": age,
                "transfer_rx": _humanize_bytes(rx),
                "transfer_tx": _humanize_bytes(tx),
                "transfer_rx_bytes": rx,
                "transfer_tx_bytes": tx,
            }
        )
    result["peers"] = peers
    return result


async def _run_wg_cmd(*args: str, timeout: int = 30) -> tuple[int, str, str]:
    """Run a WireGuard command, return (returncode, stdout, stderr)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise web.HTTPBadGateway(text=f"Command not found: {args[0]}") from exc

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        # Reap the timed-out child so it doesn't leak as a zombie / keep the pipes open.
        proc.kill()
        with contextlib.suppress(ProcessLookupError):
            await proc.wait()
        raise web.HTTPGatewayTimeout(text=f"Command timed out after {timeout}s") from exc

    stdout = stdout_b.decode("utf-8", errors="replace")
    stderr = stderr_b.decode("utf-8", errors="replace")
    return proc.returncode or 0, stdout, stderr


def quick_error(stderr: str) -> str:
    """What went wrong in a ``wg-quick`` run, without its command echo or any key.

    ``wg`` quotes a malformed key in full ("Key is not the correct length or
    format: `…'"), and this text ends up in the log and in API responses.
    """
    lines = [line.strip() for line in stderr.splitlines()]
    text = "; ".join(line for line in lines if line and not line.startswith("[#]"))
    return _KEY_MATERIAL_RE.sub("<redacted>", text)


async def discard_half_started(tunnel: str) -> None:
    """Remove the interface a timed-out ``wg-quick up`` left behind. Never raises.

    ``wg-quick`` undoes its own failures, but not a SIGKILL: when DNS dies after
    the pre-flight, ``wg addconf`` retries the lookup past our timeout, and the
    killed run leaves an interface without address or endpoint. Every later
    check would take that for a running tunnel.
    """
    try:
        rc, _, stderr = await _run_wg_cmd("wg-quick", "down", tunnel)
    except web.HTTPException as exc:
        rc, stderr = -1, exc.text or ""
    if rc != 0:
        logger.warning("could not remove half-started tunnel %s: %s", tunnel, quick_error(stderr))


async def _is_interface_up(tunnel: str) -> bool:
    """Check if a WireGuard interface is currently active."""
    rc, _, _ = await _run_wg_cmd("wg", "show", tunnel)
    return rc == 0


async def _dns_lookup_ip(host: str, *, timeout: float = 5.0) -> str | None:
    """Resolve a hostname to its first address string; return None on failure."""
    try:
        loop = asyncio.get_running_loop()
        results = await asyncio.wait_for(loop.getaddrinfo(host, None), timeout=timeout)
        # sockaddr[0] is the address string (typed str | int in the stdlib stubs).
        return str(results[0][4][0])
    except (TimeoutError, socket.gaierror, OSError, IndexError):
        return None


async def _resolve_endpoint_hostnames(conf_text: str) -> list[str]:
    """Return list of hostname endpoints that fail DNS resolution (IPs are skipped)."""
    failed = []
    for m in _ENDPOINT_RE.finditer(conf_text):
        host = m.group(1)
        try:
            ipaddress.ip_address(host)
            continue  # literal IP — skip
        except ValueError:
            pass
        if await _dns_lookup_ip(host) is None:
            failed.append(host)
    return failed


@dataclass
class _PeerEndpoint:
    pubkey: str
    hostname: str
    port: int


def _parse_hostname_peers(conf_text: str) -> list[_PeerEndpoint]:
    """Return one entry per peer whose Endpoint is a hostname (not a literal IP)."""
    peers: list[_PeerEndpoint] = []
    current: dict[str, str] = {}
    in_peer = False
    for line in conf_text.splitlines():
        line = line.strip()
        if line.lower() == "[peer]":
            _flush_peer(current, peers)
            current = {}
            in_peer = True
        elif line.lower() == "[interface]":
            in_peer = False
        elif in_peer and "=" in line:
            k, _, v = line.partition("=")
            current[k.strip()] = v.strip()
    _flush_peer(current, peers)
    return peers


def _flush_peer(data: dict[str, str], out: list[_PeerEndpoint]) -> None:
    pubkey = data.get("PublicKey")
    endpoint = data.get("Endpoint", "")
    m = _HOSTPORT_RE.match(endpoint)
    if not pubkey or not m:
        return
    host, port = m.group(1), int(m.group(2))
    try:
        ipaddress.ip_address(host)
        return  # literal IP — monitor not needed
    except ValueError:
        pass
    out.append(_PeerEndpoint(pubkey, host, port))
