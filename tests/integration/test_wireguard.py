"""Integration tests for WireGuard VPN client — real Docker WG tunnel."""

from __future__ import annotations

import json
import re
import subprocess
import time

import pytest
import requests

from tests.test_spec_conformance import assert_conforms

WG_COMPOSE_FILE = "docker-compose.wireguard.yaml"
WG_TOKEN = "wg-test-token-12345"


# ---------------------------------------------------------------------------
# Docker Compose lifecycle
# ---------------------------------------------------------------------------


def _compose(*args: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
    cmd = ["docker", "compose", "-f", WG_COMPOSE_FILE, *args]
    return subprocess.run(cmd, capture_output=capture, text=True, check=True, timeout=360)


def _get_mapped_port(service: str, container_port: int) -> str:
    result = _compose("port", service, str(container_port), capture=True)
    return result.stdout.strip().rsplit(":", maxsplit=1)[-1]


def _fresh_companion_url() -> str:
    """Re-fetch the host port — needed after any container recreate (port mapping may change)."""
    return f"http://localhost:{_get_mapped_port('companion-wg', 9100)}"


def _wait_for_url(url: str, timeout: int = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            r = requests.get(url, timeout=5)
            if r.status_code == 200:
                return
        except requests.ConnectionError:
            pass
        time.sleep(1)
    msg = f"URL {url} did not become reachable within {timeout}s"
    raise TimeoutError(msg)


def _wait_for_ready(timeout: int = 60) -> None:
    """Wait for the wg-server to write the /shared/ready marker."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(
                ["docker", "exec", "wg-server", "test", "-f", "/shared/ready"],
                capture_output=True,
                timeout=10,
            )
            if result.returncode == 0:
                return
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass
        time.sleep(1)
    msg = "wg-server /shared/ready marker not found"
    raise TimeoutError(msg)


def _read_from_container(container: str, path: str) -> str:
    result = subprocess.run(
        ["docker", "exec", container, "cat", path],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return result.stdout


# The companion's tunnel address in the rig, and HA's port there (hactl-companion#135).
TUNNEL_HA = "10.13.13.2:8123"


def _from_peer(*cmd: str, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    """Run a command on the wg-server — the far end of the tunnel, where hactl sits."""
    return subprocess.run(["docker", "exec", "wg-server", *cmd], capture_output=True, text=True, timeout=timeout)


def _ha_api_through_tunnel() -> subprocess.CompletedProcess[str]:
    return _from_peer("curl", "-sS", "-m", "5", f"http://{TUNNEL_HA}/api/")


def _write_options(options: dict[str, object]) -> None:
    subprocess.run(
        ["docker", "exec", "-i", "companion-wg", "sh", "-c", "cat > /data/options.json"],
        input=json.dumps(options),
        text=True,
        check=True,
        timeout=15,
    )


def _recreate_companion() -> str:
    """Recreate from the image — wipes /etc/wireguard, keeps /data + /config."""
    _compose("up", "-d", "--force-recreate", "--no-deps", "companion-wg")
    url = _fresh_companion_url()
    _wait_for_url(f"{url}/v1/health")
    return url


@pytest.fixture(scope="module")
def wg_stack():
    """Start the WG integration stack and yield URLs, then tear down."""
    _compose("up", "-d", "--build")
    try:
        _wait_for_ready()
        comp_port = _get_mapped_port("companion-wg", 9100)
        companion_url = f"http://localhost:{comp_port}"
        _wait_for_url(f"{companion_url}/v1/health")
        yield {"companion_url": companion_url}
    finally:
        _compose("down", "-v")


@pytest.fixture(scope="module")
def companion_url(wg_stack: dict[str, str]) -> str:
    return wg_stack["companion_url"]


@pytest.fixture
def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {WG_TOKEN}"}


@pytest.fixture(scope="module")
def client_conf(wg_stack: dict[str, str]) -> str:
    """Read the auto-generated client.conf from wg-server."""
    return _read_from_container("wg-server", "/shared/client.conf")


@pytest.fixture(scope="module")
def client_json(wg_stack: dict[str, str]) -> dict[str, object]:
    """Read the auto-generated client.json from wg-server."""
    raw = _read_from_container("wg-server", "/shared/client.json")
    return json.loads(raw)


# ---------------------------------------------------------------------------
# Tests — executed in order via pytest-ordering or class grouping
# ---------------------------------------------------------------------------


class TestWireGuardFlow:
    """End-to-end WireGuard tunnel flow: config → start → status → ping → stop."""

    def test_01_health(self, companion_url: str) -> None:
        """Companion is reachable."""
        r = requests.get(f"{companion_url}/v1/health", timeout=10)
        assert r.status_code == 200
        assert r.json()["status"] == "ok"

    def test_02_status_before_config(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        """Status returns inactive when no tunnel exists."""
        r = requests.get(f"{companion_url}/v1/wireguard/status", headers=auth_headers, timeout=10)
        assert r.status_code == 200
        assert r.json()["state"] == "inactive"
        assert_conforms("GET", "/v1/wireguard/status", r.json())

    def test_03_config_raw(self, companion_url: str, auth_headers: dict[str, str], client_conf: str) -> None:
        """Push raw .conf content."""
        r = requests.post(
            f"{companion_url}/v1/wireguard/config?tunnel=wg0",
            data=client_conf,
            headers={**auth_headers, "Content-Type": "text/plain"},
            timeout=10,
        )
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "configured"
        assert body["tunnel"] == "wg0"
        assert_conforms("POST", "/v1/wireguard/config", body)

    def test_04_config_invalid_tunnel(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        """Reject invalid tunnel names."""
        r = requests.post(
            f"{companion_url}/v1/wireguard/config?tunnel=../etc",
            data=b"[Interface]\nPrivateKey=X\n[Peer]\nPublicKey=Y\n",
            headers={**auth_headers, "Content-Type": "text/plain"},
            timeout=10,
        )
        assert r.status_code == 400

    def test_05_start(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        """Start the tunnel."""
        r = requests.post(
            f"{companion_url}/v1/wireguard/start?tunnel=wg0",
            headers=auth_headers,
            timeout=30,
        )
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "started"
        assert body["tunnel"] == "wg0"
        assert_conforms("POST", "/v1/wireguard/start", body)

    def test_06_start_already_up(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        """Starting an already-active tunnel returns 409."""
        r = requests.post(
            f"{companion_url}/v1/wireguard/start?tunnel=wg0",
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 409

    def test_07_status_active(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        """Status shows active with peer info."""
        # Give WG a moment to establish handshake
        time.sleep(3)
        r = requests.get(
            f"{companion_url}/v1/wireguard/status?tunnel=wg0",
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        body = r.json()
        assert body["state"] == "active"
        assert body["tunnel"] == "wg0"
        assert "public_key" in body.get("interface", {})
        assert len(body.get("peers", [])) >= 1
        # C-12 on a real WireGuard stack: the unit-tier probe substitutes
        # `wg show <t> dump`, so this is the one place the peer/interface field
        # contract is checked against output wireguard-tools actually produced.
        assert_conforms("GET", "/v1/wireguard/status", body)

    def test_07b_status_reports_ha_forward(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        r = requests.get(f"{companion_url}/v1/wireguard/status?tunnel=wg0", headers=auth_headers, timeout=10)
        fwd = r.json()["ha_forward"]
        assert fwd["running"] is True
        assert fwd["listening"] == [TUNNEL_HA]
        assert fwd["target"] == "homeassistant:8123"

    def test_08b_ha_reachable_through_tunnel(self) -> None:
        """The peer reaches HA at <tunnel-ip>:8123 — what hactl setup needs (#135)."""
        result = _ha_api_through_tunnel()
        assert result.returncode == 0, f"HA not reachable through tunnel: {result.stderr}"
        body = json.loads(result.stdout)
        assert body["message"] == "API running."
        # HA sees the add-on, not the tunnel client (the documented trusted_proxies caveat).
        assert body["remote"] != "10.13.13.1"

    def test_08c_websocket_through_tunnel(self) -> None:
        """hactl's other half: the WebSocket API, upgrade and frames both ways."""
        host, port = TUNNEL_HA.split(":")
        result = _from_peer("python3", "/ws_probe.py", host, port)
        assert result.returncode == 0, f"WebSocket through tunnel failed: {result.stderr}"
        assert result.stdout.strip() == "echo:hello"

    def test_08_ping_through_tunnel(self) -> None:
        """Verify actual connectivity: ping the WG server through the tunnel."""
        result = subprocess.run(
            ["docker", "exec", "companion-wg", "ping", "-c", "2", "-W", "5", "10.13.13.1"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, f"Ping failed: {result.stderr}"

    def test_09_stop(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        """Stop the tunnel."""
        r = requests.post(
            f"{companion_url}/v1/wireguard/stop?tunnel=wg0",
            headers=auth_headers,
            timeout=30,
        )
        assert r.status_code == 200
        assert r.json()["status"] == "stopped"
        assert_conforms("POST", "/v1/wireguard/stop", r.json())

    def test_10_status_after_stop(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        """Status shows inactive after stop."""
        r = requests.get(
            f"{companion_url}/v1/wireguard/status?tunnel=wg0",
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        assert r.json()["state"] == "inactive"

    def test_11_ping_after_stop(self) -> None:
        """Ping should fail after tunnel is down."""
        result = subprocess.run(
            ["docker", "exec", "companion-wg", "ping", "-c", "1", "-W", "3", "10.13.13.1"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode != 0, "Ping should fail after tunnel stop"

    def test_11b_ha_not_reachable_after_stop(self) -> None:
        result = _ha_api_through_tunnel()
        assert result.returncode != 0, f"HA still reachable after tunnel stop: {result.stdout}"

    def test_12_config_json(
        self, companion_url: str, auth_headers: dict[str, str], client_json: dict[str, object]
    ) -> None:
        """Push JSON-format config."""
        r = requests.post(
            f"{companion_url}/v1/wireguard/config",
            json=client_json,
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        assert r.json()["status"] == "configured"

    def test_13_restart_after_json_config(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        """Start tunnel again with JSON-configured config, verify connectivity."""
        r = requests.post(
            f"{companion_url}/v1/wireguard/start?tunnel=wg0",
            headers=auth_headers,
            timeout=30,
        )
        assert r.status_code == 200

        time.sleep(3)
        result = subprocess.run(
            ["docker", "exec", "companion-wg", "ping", "-c", "2", "-W", "5", "10.13.13.1"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, f"Ping through JSON-configured tunnel failed: {result.stderr}"

        # Clean up
        r = requests.post(
            f"{companion_url}/v1/wireguard/stop?tunnel=wg0",
            headers=auth_headers,
            timeout=30,
        )
        assert r.status_code == 200

    def test_14_auth_required(self, companion_url: str) -> None:
        """All wireguard endpoints require auth."""
        for endpoint in ["/v1/wireguard/config", "/v1/wireguard/start", "/v1/wireguard/stop"]:
            r = requests.post(f"{companion_url}{endpoint}", timeout=10)
            assert r.status_code == 401, f"{endpoint} should require auth"
        r = requests.get(f"{companion_url}/v1/wireguard/status", timeout=10)
        assert r.status_code == 401

    def test_15_declarative_reconcile_survives_recreate(
        self, companion_url: str, auth_headers: dict[str, str], client_conf: str
    ) -> None:
        """The real declarative path end-to-end across a container recreate.

        Writes vpn options (enabled + inline config) to the persistent /data
        volume, recreates the container (new ephemeral layer, /etc/wireguard
        wiped), and asserts the startup supervisor reconciles the tunnel back up
        from persistent storage — and that the canonical /config/hactl copy
        persisted. This is the scenario the add-on exists for.

        The inline config is what Summt's owner pasted (hactl-companion#135): the
        whole setup snippet, YAML wrapper included, pasted into the single-line
        form field, which strips the line breaks. Before the fix the wrapper
        survived as a line and wg-quick refused the config.
        """
        snippet = "vpn:\n  enabled: true\n  tunnel: wg0\n  config: |\n" + "".join(
            f"    {line}\n" for line in client_conf.splitlines()
        )
        options = {"vpn": {"enabled": True, "tunnel": "wg0", "config": snippet.replace("\n", "")}}
        _write_options(options)
        new_url = _recreate_companion()

        # Supervisor should have brought wg0 up on startup, with no REST call.
        time.sleep(3)
        r = requests.get(f"{new_url}/v1/wireguard/status?tunnel=wg0", headers=auth_headers, timeout=10)
        assert r.status_code == 200
        assert r.json()["state"] == "active", f"reconcile did not bring tunnel up: {r.json()}"

        # Canonical config persisted to /config/hactl (the source of truth).
        check = subprocess.run(
            ["docker", "exec", "companion-wg", "test", "-f", "/config/hactl/wg0.conf"],
            capture_output=True,
            timeout=10,
        )
        assert check.returncode == 0, "canonical /config/hactl/wg0.conf did not persist"

        # And it actually works — ping the server through the reconciled tunnel.
        result = subprocess.run(
            ["docker", "exec", "companion-wg", "ping", "-c", "2", "-W", "5", "10.13.13.1"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, f"ping through reconciled tunnel failed: {result.stderr}"

        # And HA is reachable from the far end, with nothing but the paste (#135).
        ha = _ha_api_through_tunnel()
        assert ha.returncode == 0, f"HA not reachable through reconciled tunnel: {ha.stderr}"

    def test_15b_forward_off_listens_nowhere(self, client_conf: str, auth_headers: dict[str, str]) -> None:
        _write_options({"vpn": {"enabled": True, "tunnel": "wg0", "config": client_conf, "forward_ha": False}})
        url = _recreate_companion()
        time.sleep(3)
        r = requests.get(f"{url}/v1/wireguard/status?tunnel=wg0", headers=auth_headers, timeout=10)
        assert r.json()["state"] == "active"
        assert r.json()["ha_forward"] == {"running": False}
        result = _ha_api_through_tunnel()
        assert result.returncode != 0, f"forward_ha=false but HA reachable: {result.stdout}"

    def test_15c_dns_down_at_startup_recovers_without_restart(
        self, client_conf: str, auth_headers: dict[str, str]
    ) -> None:
        """The add-on starts while DNS is down; the tunnel comes up once DNS is back (#160).

        Nothing but DNS changes between the two halves: no REST call, no restart.
        """
        host = "late-dns.invalid"
        conf = re.sub(r"Endpoint = \S+", f"Endpoint = {host}:51820", client_conf)
        _write_options({"vpn": {"enabled": True, "tunnel": "wg0", "config": conf}})
        url = _recreate_companion()

        def _status() -> dict[str, object]:
            r = requests.get(f"{url}/v1/wireguard/status?tunnel=wg0", headers=auth_headers, timeout=10)
            assert r.status_code == 200
            assert_conforms("GET", "/v1/wireguard/status", r.json())
            return r.json()

        down = _status()
        assert down["state"] == "inactive"
        retry = down["startup_retry"]
        assert retry["running"] is True
        assert host in retry["last_error"]

        # DNS comes back: the name now resolves to the real server.
        subprocess.run(
            [
                "docker",
                "exec",
                "companion-wg",
                "sh",
                "-c",
                f"echo \"$(getent hosts wg-server | cut -d' ' -f1) {host}\" >> /etc/hosts",
            ],
            check=True,
            timeout=10,
        )
        # Backoff 5 s, 10 s, 30 s, plus slow lookups: well inside 75 s. Wait for the
        # forward, not for "active": the interface is there first, and the forward
        # asks the Supervisor for HA's port before it listens (5 s in this rig,
        # which has none).
        deadline = time.monotonic() + 75
        while True:
            up = _status()
            if up["state"] == "active" and up["ha_forward"]["running"]:
                break
            assert time.monotonic() < deadline, f"tunnel never came up after DNS returned: {up}"
            time.sleep(1)
        assert up["monitor"]["running"] is True, "dyndns monitor missing after a late start"
        ha = _ha_api_through_tunnel()
        assert ha.returncode == 0, f"HA not reachable through the late tunnel: {ha.stderr}"


# ---------------------------------------------------------------------------
# Dyndns: pre-flight check and live re-resolution monitor
# ---------------------------------------------------------------------------


class TestDyndns:
    """DNS pre-flight gate and background re-resolve monitor."""

    def test_16_preflight_rejects_unresolvable_hostname(self, auth_headers: dict[str, str], client_conf: str) -> None:
        """POST /start with an unresolvable hostname endpoint returns 502.

        WireGuard would silently start with a broken endpoint; the companion's
        pre-flight DNS check catches this and returns HTTP 502 before running
        wg-quick.
        """
        url = _fresh_companion_url()
        bad_host = "host-that-will-never-resolve-xyz.invalid"
        bad_conf = re.sub(r"Endpoint = \S+", f"Endpoint = {bad_host}:51820", client_conf)

        r = requests.post(
            f"{url}/v1/wireguard/config?tunnel=wg1",
            data=bad_conf,
            headers={**auth_headers, "Content-Type": "text/plain"},
            timeout=10,
        )
        assert r.status_code == 200

        r = requests.post(f"{url}/v1/wireguard/start?tunnel=wg1", headers=auth_headers, timeout=30)
        assert r.status_code == 502
        assert bad_host in r.text

    def test_17_monitor_reresolves_after_ip_change(self, auth_headers: dict[str, str]) -> None:
        """Monitor pushes a corrected endpoint when the IP behind a dyndns hostname changes.

        Simulates a dyndns IP flip by poisoning the companion container's
        /etc/hosts so that wg-server resolves to a non-routable IP.  The tunnel
        starts (pre-flight DNS succeeds — hostname resolves, just to the wrong
        IP) but never handshakes.  After restoring /etc/hosts the monitor's
        first health check (~30 s) detects the stale handshake, re-resolves,
        pushes the corrected endpoint via ``wg set``, and the tunnel recovers.
        Total wait: health_interval (30 s) + first backoff (5 s) + settling ≈ 42 s.
        """
        url = _fresh_companion_url()

        # Ensure wg0 is stopped so its monitor is clean.
        r = requests.get(f"{url}/v1/wireguard/status?tunnel=wg0", headers=auth_headers, timeout=10)
        if r.status_code == 200 and r.json().get("state") == "active":
            requests.post(f"{url}/v1/wireguard/stop?tunnel=wg0", headers=auth_headers, timeout=30)

        # Snapshot /etc/hosts and resolve wg-server from inside the companion container.
        # BusyBox sed -i creates a temp file in /etc/ which may be read-only on some runners;
        # read-then-write via stdin avoids the temp-file problem entirely.
        orig_hosts = subprocess.run(
            ["docker", "exec", "companion-wg", "cat", "/etc/hosts"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout

        getent = subprocess.run(
            ["docker", "exec", "companion-wg", "getent", "hosts", "wg-server"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        real_ip = getent.stdout.split()[0]
        bad_ip = "192.0.2.99"  # TEST-NET (RFC 5737) — guaranteed non-routable

        def _write_hosts(content: str) -> None:
            subprocess.run(
                ["docker", "exec", "-i", "companion-wg", "sh", "-c", "cat > /etc/hosts"],
                input=content,
                text=True,
                check=True,
                timeout=10,
            )

        def _poison() -> None:
            # Docker's own DNS answers for wg-server, so the name needs an entry of its
            # own; the replace covers a name an earlier test mapped to the real server.
            _write_hosts(orig_hosts.replace(real_ip, bad_ip) + f"{bad_ip} wg-server\n")

        def _restore() -> None:
            _write_hosts(orig_hosts)

        try:
            # Point wg-server at the bogus IP so wg-quick starts but never handshakes.
            _poison()

            r = requests.post(f"{url}/v1/wireguard/start?tunnel=wg0", headers=auth_headers, timeout=30)
            assert r.status_code == 200, f"start failed: {r.text}"

            # Immediately restore real IP — monitor will pick it up on its first re-resolve.
            time.sleep(2)
            _restore()

            # Wait for: health_interval (30 s) + first reconnect backoff (5 s) + handshake (~5 s).
            time.sleep(42)

            result = subprocess.run(
                ["docker", "exec", "companion-wg", "ping", "-c", "2", "-W", "5", "10.13.13.1"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            assert result.returncode == 0, f"ping after monitor re-resolve failed:\n{result.stderr}"
        finally:
            _restore()  # idempotent; safe if already restored
            requests.post(f"{url}/v1/wireguard/stop?tunnel=wg0", headers=auth_headers, timeout=30)
