"""Unit tests for the WireGuard startup supervisor."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web

from companion import wg, wg_supervisor
from companion.wg_supervisor import ReconcileResult, StartupPending, VPNOptions, load_options, reconcile

# Normalized form (no inter-section blank line) so it round-trips byte-for-byte
# through save_config's config normalizer.
_VALID_CONF = """[Interface]
PrivateKey = aaaa
Address = 10.0.0.2/24
[Peer]
PublicKey = bbbb
AllowedIPs = 0.0.0.0/0
"""

_HOSTNAME_CONF = """[Interface]
PrivateKey = aaaa
Address = 10.0.0.2/24
[Peer]
PublicKey = bbbb
Endpoint = home.example.com:51826
AllowedIPs = 0.0.0.0/0
"""

_DNS_ERROR = "DNS resolution failed for endpoint(s): home.example.com"


@pytest.fixture
def wg_conf_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect _WG_CONFIG_DIR to a tmp path so writes don't escape the sandbox."""
    monkeypatch.setattr("companion.wg._WG_CONFIG_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def fallback_dir(tmp_path: Path) -> Path:
    d = tmp_path / "fallback"
    d.mkdir()
    return d


# ---------------------------------------------------------------------------
# load_options
# ---------------------------------------------------------------------------


class TestLoadOptions:
    def test_missing_file(self, tmp_path: Path) -> None:
        assert load_options(tmp_path / "nope.json") is None

    def test_missing_vpn_section(self, tmp_path: Path) -> None:
        p = tmp_path / "options.json"
        p.write_text(json.dumps({"other": {}}))
        assert load_options(p) is None

    def test_invalid_json(self, tmp_path: Path) -> None:
        p = tmp_path / "options.json"
        p.write_text("not json")
        assert load_options(p) is None

    def test_minimal_valid(self, tmp_path: Path) -> None:
        p = tmp_path / "options.json"
        p.write_text(json.dumps({"vpn": {"enabled": True}}))
        opts = load_options(p)
        assert opts is not None
        assert opts.enabled is True
        assert opts.tunnel == "wg0"
        assert opts.config == ""

    def test_full(self, tmp_path: Path) -> None:
        p = tmp_path / "options.json"
        p.write_text(
            json.dumps(
                {
                    "vpn": {
                        "enabled": True,
                        "tunnel": "wg1",
                        "config": _VALID_CONF,
                    }
                }
            )
        )
        opts = load_options(p)
        assert opts is not None
        assert opts.enabled is True
        assert opts.tunnel == "wg1"
        assert opts.config == _VALID_CONF

    def test_rejects_bad_tunnel_name(self, tmp_path: Path) -> None:
        p = tmp_path / "options.json"
        p.write_text(json.dumps({"vpn": {"enabled": True, "tunnel": "bad name"}}))
        assert load_options(p) is None


# ---------------------------------------------------------------------------
# reconcile
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestReconcileDisabled:
    async def test_noop_when_disabled_and_down(self, wg_conf_dir: Path, fallback_dir: Path) -> None:
        opts = VPNOptions(enabled=False, tunnel="wg0", config="")
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=False)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))) as run_cmd,
        ):
            await reconcile(opts, fallback_dir=fallback_dir)
        # wg-quick down should NOT be called when already down
        assert not any(call.args[:2] == ("wg-quick", "down") for call in run_cmd.call_args_list)

    async def test_brings_down_when_disabled_and_up(self, wg_conf_dir: Path, fallback_dir: Path) -> None:
        opts = VPNOptions(enabled=False, tunnel="wg0", config="")
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=True)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))) as run_cmd,
        ):
            result = await reconcile(opts, fallback_dir=fallback_dir)
        run_cmd.assert_called_with("wg-quick", "down", "wg0")
        assert result is None  # disabled → nothing for the server loop to watch


@pytest.mark.asyncio
class TestReconcileEnabled:
    async def test_starts_with_inline_config(self, wg_conf_dir: Path, fallback_dir: Path) -> None:
        opts = VPNOptions(enabled=True, tunnel="wg0", config=_VALID_CONF)
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=False)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))) as run_cmd,
            patch("companion.wg_supervisor.wg._resolve_endpoint_hostnames", AsyncMock(return_value=[])),
            patch("companion.wg_supervisor.wg_monitor.start_monitor"),
        ):
            await reconcile(opts, fallback_dir=fallback_dir)
        conf_path = wg_conf_dir / "wg0.conf"
        assert conf_path.exists()
        assert conf_path.read_text() == _VALID_CONF
        assert conf_path.stat().st_mode & 0o777 == 0o600
        run_cmd.assert_any_call("wg-quick", "up", "wg0")
        # Inline vpn.config is now synced into the canonical persistent file, so
        # it survives and stays consistent with what hactl would read/write.
        persisted = fallback_dir / "wg0.conf"
        assert persisted.read_text() == _VALID_CONF
        assert persisted.stat().st_mode & 0o777 == 0o600

    async def test_falls_back_to_file(self, wg_conf_dir: Path, fallback_dir: Path) -> None:
        (fallback_dir / "wg0.conf").write_text(_VALID_CONF)
        opts = VPNOptions(enabled=True, tunnel="wg0", config="")
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=False)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))) as run_cmd,
            patch("companion.wg_supervisor.wg._resolve_endpoint_hostnames", AsyncMock(return_value=[])),
            patch("companion.wg_supervisor.wg_monitor.start_monitor"),
        ):
            await reconcile(opts, fallback_dir=fallback_dir)
        assert (wg_conf_dir / "wg0.conf").read_text() == _VALID_CONF
        run_cmd.assert_any_call("wg-quick", "up", "wg0")

    async def test_dns_failure_logs_and_skips(
        self,
        wg_conf_dir: Path,
        fallback_dir: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        opts = VPNOptions(enabled=True, tunnel="wg0", config=_HOSTNAME_CONF)
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=False)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))) as run_cmd,
            patch(
                "companion.wg_supervisor.wg._resolve_endpoint_hostnames",
                AsyncMock(return_value=["home.example.com"]),
            ),
            caplog.at_level("WARNING", logger=wg_supervisor.logger.name),
        ):
            result = await reconcile(opts, fallback_dir=fallback_dir)
        assert isinstance(result, StartupPending)
        assert result.error == _DNS_ERROR
        # wg-quick must NOT be called
        assert not any("wg-quick" in str(c.args) for c in run_cmd.call_args_list)
        assert any("DNS resolution failed" in rec.message for rec in caplog.records)

    async def test_logs_up_summary_and_returns_result(
        self,
        wg_conf_dir: Path,
        fallback_dir: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        opts = VPNOptions(enabled=True, tunnel="wg0", config=_VALID_CONF)
        dump = "PRIV\tIFACE\t51820\toff\nPEER\t(none)\t1.2.3.4:51826\t10.6.0.0/24\t0\t184\t584\toff\n"

        async def fake_run(*args: str, timeout: int = 30) -> tuple[int, str, str]:
            if args[:2] == ("wg", "show"):
                return (0, dump, "")
            return (0, "", "")

        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=False)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(side_effect=fake_run)),
            patch("companion.wg_supervisor.wg._resolve_endpoint_hostnames", AsyncMock(return_value=[])),
            caplog.at_level("INFO", logger=wg_supervisor.logger.name),
        ):
            result = await reconcile(opts, fallback_dir=fallback_dir)
        # Honest "interface configured" line — no connectivity claim here.
        summary = [r.message for r in caplog.records if r.message.startswith("wg wg0 up")]
        assert summary, f"no up-summary logged; got {[r.message for r in caplog.records]}"
        assert "peer 1.2.3.4:51826" in summary[0]
        # reconcile no longer claims "active"/"connected"
        assert not any("connected" in r.message or "active" in r.message for r in caplog.records)
        assert result is not None
        assert result.tunnel == "wg0"
        assert result.conf_text == _VALID_CONF

    async def test_reconcile_does_not_start_monitor(self, wg_conf_dir: Path, fallback_dir: Path) -> None:
        # Monitor start now happens in the server loop (register_startup_tasks),
        # not in reconcile (whose asyncio.run loop would cancel it).
        opts = VPNOptions(enabled=True, tunnel="wg0", config=_HOSTNAME_CONF)
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=False)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))),
            patch("companion.wg_supervisor.wg._resolve_endpoint_hostnames", AsyncMock(return_value=[])),
            patch("companion.wg_supervisor.wg_monitor.start_monitor") as start_mock,
        ):
            result = await reconcile(opts, fallback_dir=fallback_dir)
        start_mock.assert_not_called()
        assert result is not None and result.tunnel == "wg0"

    async def test_no_config_anywhere_logs_and_skips(
        self,
        wg_conf_dir: Path,
        fallback_dir: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        opts = VPNOptions(enabled=True, tunnel="wg0", config="")
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=False)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))) as run_cmd,
            caplog.at_level("WARNING", logger=wg_supervisor.logger.name),
        ):
            await reconcile(opts, fallback_dir=fallback_dir)
        assert not (wg_conf_dir / "wg0.conf").exists()
        # wg-quick must NOT be called when there is no config
        assert not any("wg-quick" in str(c.args) for c in run_cmd.call_args_list)
        assert any("no config provided" in rec.message for rec in caplog.records)

    async def test_already_up_does_not_call_wg_quick_up(
        self,
        wg_conf_dir: Path,
        fallback_dir: Path,
    ) -> None:
        opts = VPNOptions(enabled=True, tunnel="wg0", config=_VALID_CONF)
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=True)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))) as run_cmd,
            patch("companion.wg_supervisor.wg._resolve_endpoint_hostnames", AsyncMock(return_value=[])),
            patch("companion.wg_supervisor.wg_monitor.start_monitor"),
        ):
            await reconcile(opts, fallback_dir=fallback_dir)
        assert not any(call.args[:2] == ("wg-quick", "up") for call in run_cmd.call_args_list)

    async def test_invalid_config_logs_and_skips(
        self,
        wg_conf_dir: Path,
        fallback_dir: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        opts = VPNOptions(enabled=True, tunnel="wg0", config="garbage")
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=False)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))) as run_cmd,
            caplog.at_level("WARNING", logger=wg_supervisor.logger.name),
        ):
            result = await reconcile(opts, fallback_dir=fallback_dir)
        assert not (wg_conf_dir / "wg0.conf").exists()
        assert not any("wg-quick" in str(c.args) for c in run_cmd.call_args_list)
        assert any("rejected" in rec.message for rec in caplog.records)
        assert result is None


@pytest.mark.asyncio
class TestReconcileReadsThePasteAsWgQuickWill:
    """hactl-companion#135: the whole setup snippet pasted into the form field."""

    _PASTE = (
        "vpn:  enabled: true  tunnel: wg0  config: |    [Interface]    PrivateKey = aaaa    Address = 10.0.0.2/24"
        "    [Peer]    PublicKey = bbbb    Endpoint = home.example.com:51826    AllowedIPs = 0.0.0.0/0"
    )

    async def test_snippet_paste_reconciles_from_normalized_text(self, wg_conf_dir: Path, fallback_dir: Path) -> None:
        opts = VPNOptions(enabled=True, tunnel="wg0", config=self._PASTE)
        dns = AsyncMock(return_value=[])
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=False)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))),
            patch("companion.wg_supervisor.wg._resolve_endpoint_hostnames", dns),
        ):
            result = await reconcile(opts, fallback_dir=fallback_dir)
        assert result is not None
        assert result.conf_text == _HOSTNAME_CONF
        # The DNS pre-flight (and, through result.conf_text, the monitor) see the
        # Endpoint line; on the raw single-line paste they saw nothing.
        dns.assert_awaited_once_with(_HOSTNAME_CONF)
        assert (wg_conf_dir / "wg0.conf").read_text() == _HOSTNAME_CONF

    async def test_rejection_logs_the_reason_not_bad_request(
        self, wg_conf_dir: Path, fallback_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        conf = _VALID_CONF.replace("[Peer]", "autostart: true\n[Peer]")
        opts = VPNOptions(enabled=True, tunnel="wg0", config=conf)
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=False)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))),
            caplog.at_level("WARNING", logger=wg_supervisor.logger.name),
        ):
            assert await reconcile(opts, fallback_dir=fallback_dir) is None
        rejected = [r.getMessage() for r in caplog.records if "rejected" in r.getMessage()]
        assert rejected == [
            "vpn config rejected: Config line 4 is not WireGuard: 'autostart: true'; tunnel not started"
        ]

    async def test_result_carries_forward_switch(self, wg_conf_dir: Path, fallback_dir: Path) -> None:
        opts = VPNOptions(enabled=True, tunnel="wg0", config=_VALID_CONF, forward_ha=False)
        with (
            patch("companion.wg_supervisor.wg._is_interface_up", AsyncMock(return_value=False)),
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, "", ""))),
            patch("companion.wg_supervisor.wg._resolve_endpoint_hostnames", AsyncMock(return_value=[])),
        ):
            result = await reconcile(opts, fallback_dir=fallback_dir)
        assert result is not None and result.forward_ha is False


class TestLoadOptionsForwardHA:
    def test_absent_means_on(self, tmp_path: Path) -> None:
        """Installs that predate the option have no key; the schema default is on."""
        p = tmp_path / "options.json"
        p.write_text(json.dumps({"vpn": {"enabled": True}}))
        opts = load_options(p)
        assert opts is not None and opts.forward_ha is True

    def test_off(self, tmp_path: Path) -> None:
        p = tmp_path / "options.json"
        p.write_text(json.dumps({"vpn": {"enabled": True, "forward_ha": False}}))
        opts = load_options(p)
        assert opts is not None and opts.forward_ha is False


_HANDSHAKE_DUMP = "PRIV\tIFACE\t51820\toff\nPEER\t(none)\t1.2.3.4:51826\t10.6.0.0/24\t{hs}\t184\t584\toff\n"


@pytest.mark.asyncio
class TestWatchConnection:
    async def test_logs_connected_on_handshake(self, caplog: pytest.LogCaptureFixture) -> None:
        import time

        recent = int(time.time())  # fresh handshake → within staleness window
        dump = _HANDSHAKE_DUMP.format(hs=recent)
        with (
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, dump, ""))),
            caplog.at_level("INFO", logger=wg_supervisor.logger.name),
        ):
            await wg_supervisor._watch_connection("wg0", timeout=2.0, interval=0.01)
        connected = [r.message for r in caplog.records if "connected" in r.message]
        assert connected, f"no connected line; got {[r.message for r in caplog.records]}"
        assert "rx=184 B tx=584 B" in connected[0]

    async def test_warns_when_no_handshake(self, caplog: pytest.LogCaptureFixture) -> None:
        dump = _HANDSHAKE_DUMP.format(hs=0)  # never handshaked
        with (
            patch("companion.wg_supervisor.wg._run_wg_cmd", AsyncMock(return_value=(0, dump, ""))),
            caplog.at_level("WARNING", logger=wg_supervisor.logger.name),
        ):
            await wg_supervisor._watch_connection("wg0", timeout=0.05, interval=0.01)
        warnings = [r.message for r in caplog.records if "NOT connected" in r.message]
        assert warnings, f"no not-connected warning; got {[r.message for r in caplog.records]}"
        assert "1.2.3.4:51826" in warnings[0]


@pytest.mark.asyncio
class TestRegisterStartupTasks:
    async def test_on_startup_starts_monitor_and_watcher(self) -> None:
        app = web.Application()
        wg_supervisor.register_startup_tasks(app, "wg0", _VALID_CONF)
        assert app.on_startup and app.on_cleanup

        with (
            patch("companion.wg_supervisor.wg_monitor.start_monitor") as start_mock,
            patch("companion.wg_supervisor.wg_monitor.stop_monitor") as stop_mock,
            patch("companion.wg_supervisor._watch_connection", AsyncMock()),
        ):
            for handler in app.on_startup:
                await handler(app)
            start_mock.assert_called_once_with("wg0", _VALID_CONF)
            assert "_wg_watch" in app and isinstance(app["_wg_watch"], asyncio.Task)
            for handler in app.on_cleanup:
                await handler(app)
            stop_mock.assert_called_once_with("wg0")
            with contextlib.suppress(asyncio.CancelledError):
                await app["_wg_watch"]
            assert app["_wg_watch"].cancelled() or app["_wg_watch"].done()


class _Rig:
    """A fake wg-quick + resolver: what the startup paths can see of the world."""

    def __init__(self) -> None:
        self.dns = False
        self.up_result: tuple[int, str, str] | Exception = (0, "", "")
        self.up = False
        self.calls: list[tuple[str, ...]] = []

    async def is_up(self, tunnel: str) -> bool:
        return self.up

    async def resolve(self, conf_text: str) -> list[str]:
        return [] if self.dns else [p.hostname for p in wg._parse_hostname_peers(conf_text)]

    async def run(self, *args: str, timeout: int = 30) -> tuple[int, str, str]:
        self.calls.append(args)
        if args[:2] == ("wg-quick", "up"):
            if isinstance(self.up_result, Exception):
                self.up = True  # the killed run leaves its interface behind
                raise self.up_result
            self.up = self.up_result[0] == 0
            return self.up_result
        if args[:2] == ("wg-quick", "down"):
            self.up = False
        return (0, "", "")

    def ups(self) -> int:
        return sum(1 for c in self.calls if c[:2] == ("wg-quick", "up"))


@pytest.fixture
def rig(wg_conf_dir: Path, fallback_dir: Path, monkeypatch: pytest.MonkeyPatch) -> _Rig:
    r = _Rig()
    monkeypatch.setattr(wg, "_is_interface_up", r.is_up)
    monkeypatch.setattr(wg, "_run_wg_cmd", r.run)
    monkeypatch.setattr(wg, "_resolve_endpoint_hostnames", r.resolve)
    monkeypatch.setattr(wg_supervisor, "_FALLBACK_DIR", fallback_dir)
    monkeypatch.setattr(wg_supervisor, "_watch_connection", AsyncMock())
    monkeypatch.setattr(wg_supervisor, "_retries", {})
    monkeypatch.setattr(wg_supervisor, "_STARTUP_BACKOFF", (0.01,))
    return r


@contextlib.asynccontextmanager
async def _serving(pending: StartupPending):
    """The app's startup and cleanup around a body, as the server runs them."""
    app = web.Application()
    wg_supervisor.register_startup_retry(app, pending)
    with (
        patch("companion.wg_supervisor.wg_monitor.start_monitor") as monitor,
        patch("companion.wg_supervisor.ha_forward.start", AsyncMock()) as forward,
    ):
        for handler in app.on_startup:
            await handler(app)
        try:
            yield monitor, forward
        finally:
            for handler in app.on_cleanup:
                await handler(app)


async def _until(cond) -> None:
    async with asyncio.timeout(5):
        while not cond():
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
class TestStartupRetry:
    """hactl-companion#160: a start that failed on the network is repeated."""

    async def _pending(self, config: str = _HOSTNAME_CONF, *, forward_ha: bool = True) -> StartupPending:
        opts = VPNOptions(enabled=True, tunnel="wg0", config=config, forward_ha=forward_ha)
        result = await reconcile(opts, fallback_dir=wg_supervisor._FALLBACK_DIR)
        assert isinstance(result, StartupPending)
        return result

    async def test_dns_back_brings_the_tunnel_up(self, rig: _Rig) -> None:
        async with _serving(await self._pending()) as (monitor, forward):
            await _until(lambda: wg_supervisor.retry_status("wg0").get("attempt", 0) >= 4)
            assert wg_supervisor.retry_status("wg0")["last_error"] == _DNS_ERROR
            assert rig.ups() == 0
            rig.dns = True
            await _until(lambda: not wg_supervisor.retry_status("wg0")["running"])
            assert rig.up and rig.ups() == 1
            monitor.assert_called_once_with("wg0", _HOSTNAME_CONF)
            forward.assert_awaited_once_with("wg0", _HOSTNAME_CONF)

    async def test_wg_quick_failure_is_retried(self, rig: _Rig) -> None:
        rig.dns = True
        rig.up_result = (1, "", "[#] ip link add dev wg0 type wireguard\nRTNETLINK answers: Busy\n")
        pending = await self._pending()
        assert pending.error == "wg-quick up wg0 failed (rc=1): RTNETLINK answers: Busy"
        async with _serving(pending) as (monitor, _):
            await _until(lambda: rig.ups() >= 3)
            rig.up_result = (0, "", "")
            await _until(lambda: not wg_supervisor.retry_status("wg0")["running"])
            assert rig.up
            monitor.assert_called_once()

    async def test_timed_out_start_is_not_taken_for_a_tunnel(self, rig: _Rig) -> None:
        """A killed wg-quick leaves an interface; the next attempt must start over."""
        rig.dns = True
        rig.up_result = web.HTTPGatewayTimeout(text="Command timed out after 30s")
        pending = await self._pending()
        assert "timed out" in pending.error
        assert not rig.up, "the half-started interface is still there"

    async def test_retry_starts_the_config_pushed_meanwhile(self, rig: _Rig, fallback_dir: Path) -> None:
        pending = await self._pending()
        pushed = _HOSTNAME_CONF.replace("home.example.com", "new.example.com")
        wg.save_config("wg0", pushed, persist_dir=fallback_dir)
        async with _serving(pending) as (monitor, _):
            error = _DNS_ERROR.replace("home.", "new.")
            await _until(lambda: wg_supervisor.retry_status("wg0")["last_error"] == error)
            rig.dns = True
            await _until(lambda: not wg_supervisor.retry_status("wg0")["running"])
            monitor.assert_called_once_with("wg0", pushed)
        assert (fallback_dir / "wg0.conf").read_text() == pushed

    async def test_unsaved_options_config_survives_to_the_retry(
        self, rig: _Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with patch("companion.wg_supervisor.wg.save_config", side_effect=OSError("disk full")):
            pending = await self._pending()
        assert pending.opts.config == _HOSTNAME_CONF
        rig.dns = True
        async with _serving(pending) as (monitor, _):
            await _until(lambda: not wg_supervisor.retry_status("wg0")["running"])
            monitor.assert_called_once_with("wg0", _HOSTNAME_CONF)

    async def test_forward_off_stays_off(self, rig: _Rig) -> None:
        pending = await self._pending(forward_ha=False)
        rig.dns = True
        async with _serving(pending) as (monitor, forward):
            await _until(lambda: not wg_supervisor.retry_status("wg0")["running"])
            monitor.assert_called_once()
            forward.assert_not_awaited()

    async def test_config_gone_ends_the_retry(self, rig: _Rig, fallback_dir: Path) -> None:
        pending = await self._pending()
        (fallback_dir / "wg0.conf").unlink()
        async with _serving(pending) as (monitor, _):
            await _until(lambda: not wg_supervisor.retry_status("wg0")["running"])
            monitor.assert_not_called()

    async def test_cleanup_stops_the_retry(self, rig: _Rig) -> None:
        async with _serving(await self._pending()):
            task = wg_supervisor._retries["wg0"].task
            assert task is not None
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert task.cancelled()
        assert wg_supervisor.retry_status("wg0") == {"running": False}

    async def test_status_counts_down(self, rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(wg_supervisor, "_STARTUP_BACKOFF", (60,))
        async with _serving(await self._pending()):
            await _until(lambda: wg_supervisor.retry_status("wg0").get("next_retry_secs") is not None)
            st = wg_supervisor.retry_status("wg0")
        assert st["attempt"] == 1
        assert 55 <= int(str(st["next_retry_secs"])) <= 60

    async def test_backoff_ends_at_five_minutes_and_repeats(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Not the monitor's hour: until the tunnel is up there may be no way in."""
        pending = StartupPending(VPNOptions(enabled=True, tunnel="wg0", config=""), _DNS_ERROR)
        delays: list[float] = []

        async def _sleep(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 8:
                raise asyncio.CancelledError

        monkeypatch.setattr(wg_supervisor, "reconcile", AsyncMock(return_value=pending))
        monkeypatch.setattr(wg_supervisor.asyncio, "sleep", _sleep)
        with pytest.raises(asyncio.CancelledError):
            await wg_supervisor._retry_startup(pending.opts, wg_supervisor._RetryState(last_error=_DNS_ERROR))
        assert delays == [5, 10, 30, 60, 120, 300, 300, 300]

    @pytest.mark.parametrize("config", ["", "garbage"])
    async def test_permanent_failures_are_final(self, rig: _Rig, config: str) -> None:
        opts = VPNOptions(enabled=True, tunnel="wg0", config=config)
        assert await reconcile(opts, fallback_dir=wg_supervisor._FALLBACK_DIR) is None

    async def test_up_at_once_needs_no_retry(self, rig: _Rig) -> None:
        rig.dns = True
        opts = VPNOptions(enabled=True, tunnel="wg0", config=_HOSTNAME_CONF)
        result = await reconcile(opts, fallback_dir=wg_supervisor._FALLBACK_DIR)
        assert isinstance(result, ReconcileResult)


def test_quick_error_drops_command_echo_and_keys() -> None:
    key = "aB3" * 14 + "="
    text = wg.quick_error(
        f"[#] ip link add dev wg0\nKey is not the correct length or format: `{key}'\n[#] ip link delete\n"
    )
    assert text == "Key is not the correct length or format: `<redacted>'"
