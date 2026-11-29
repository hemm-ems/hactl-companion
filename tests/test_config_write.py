"""Tests for YAML config write endpoints (Phase 3)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from companion import core_api

if TYPE_CHECKING:
    from aiohttp.test_utils import TestClient


NEW_YAML_CONTENT = """- id: automation.door_light
  alias: Door Light Updated
  trigger:
    - platform: state
      entity_id: binary_sensor.front_door
      to: "on"
  action:
    - service: light.turn_on
      target:
        entity_id: light.hallway_new
"""


async def test_dry_run_returns_diff(client: TestClient, auth_headers: dict[str, str]) -> None:
    """dry_run=true should return a diff without modifying the file."""
    resp = await client.put(
        "/v1/config/file?path=automations.yaml&dry_run=true",
        data=NEW_YAML_CONTENT,
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "dry_run"
    assert "diff" in data
    # Diff should show changes
    assert "---" in data["diff"] or data["diff"] == ""


async def test_dry_run_is_default(client: TestClient, auth_headers: dict[str, str]) -> None:
    """Default should be dry_run=true."""
    resp = await client.put(
        "/v1/config/file?path=automations.yaml",
        data=NEW_YAML_CONTENT,
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "dry_run"


async def test_apply_creates_backup(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    """dry_run=false should create a backup file (core check-config is faked valid)."""
    resp = await client.put(
        "/v1/config/file?path=automations.yaml&dry_run=false",
        data=NEW_YAML_CONTENT,
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "applied"
    assert data["validated"] is True
    assert "backup" in data

    # Verify backup file exists
    backup_files = list((config_dir / ".hactl_backups").glob("automations.yaml.bak.*"))
    assert len(backup_files) == 1

    # Verify new content was written
    content = (config_dir / "automations.yaml").read_text()
    assert "Door Light Updated" in content


Report = core_api.ConfigReport
CLEAN = Report(True, (), ())
NO_MAX = "Invalid config for 'input_number' at numbers.yaml, line {n}: required key 'max' not provided"
WARNED = Report(True, (), (NO_MAX.format(n=1),))
INVALID = Report(False, ("Error loading /config/configuration.yaml: Unable to read file /config/x.yaml",), ())


class CheckCalls(list[str]):
    """Each check_config call, recorded; ``answers`` are what the calls return (or raise), in order.

    The last answer repeats, so a single answer stands for every call.
    """

    answers: list[Any] = [CLEAN]  # noqa: RUF012 - replaced per test, never mutated


@pytest.fixture
def check_calls(monkeypatch: pytest.MonkeyPatch) -> CheckCalls:
    calls = CheckCalls()

    async def _report() -> core_api.ConfigReport:
        answer = calls.answers[min(len(calls), len(calls.answers) - 1)]
        calls.append("check_config")
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[no-any-return]

    async def _verdict_only() -> tuple[bool, str]:
        raise AssertionError("PUT /v1/config/file validated by the verdict alone (C-6, #165)")

    monkeypatch.setattr(core_api, "check_config_report", _report)
    monkeypatch.setattr(core_api, "check_config", _verdict_only)
    return calls


async def _apply(client: TestClient, auth_headers: dict[str, str], path: str, content: str) -> Any:
    return await client.put(
        f"/v1/config/file?path={path}&dry_run=false",
        data=content,
        headers={**auth_headers, "Content-Type": "text/plain"},
    )


async def test_apply_validation_failure_restores(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    """A write that adds an error line restores the backup."""
    check_calls.answers = [CLEAN, INVALID]
    original = (config_dir / "automations.yaml").read_bytes()

    resp = await _apply(client, auth_headers, "automations.yaml", NEW_YAML_CONTENT)
    assert resp.status == 400
    body = await resp.text()
    assert "Backup restored" in body and "Unable to read file /config/x.yaml" in body, body
    assert (config_dir / "automations.yaml").read_bytes() == original
    assert check_calls == ["check_config", "check_config"], "checked before the write and after it"


async def test_a_warning_the_write_adds_restores_the_backup(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    """#165: HA answers "valid" with the breakage under warnings; the verdict alone kept this write."""
    check_calls.answers = [CLEAN, WARNED]
    original = (config_dir / "automations.yaml").read_bytes()

    resp = await _apply(client, auth_headers, "automations.yaml", NEW_YAML_CONTENT)
    assert resp.status == 400, await resp.text()
    body = await resp.text()
    assert "writing automations.yaml adds: " + NO_MAX.format(n=1) in body and "Backup restored" in body, body
    assert (config_dir / "automations.yaml").read_bytes() == original, "the file is not byte-identical to before"


async def test_apply_new_file_validation_failure_removes_file(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    """A NEW file that adds a problem must be deleted — there is no backup to restore."""
    check_calls.answers = [CLEAN, WARNED]
    target = config_dir / "brand_new.yaml"
    assert not target.exists()

    resp = await _apply(client, auth_headers, "brand_new.yaml", "some_key: value\n")
    assert resp.status == 400
    assert "New file removed" in await resp.text()
    # The invalid new file must NOT be left on disk.
    assert not target.exists()


async def test_a_problem_that_was_already_there_does_not_block_the_write(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    """An already-broken config does not block an unrelated write, invalid verdict included."""
    for broken in (WARNED, INVALID):
        check_calls.clear()
        check_calls.answers = [broken]

        resp = await _apply(client, auth_headers, "automations.yaml", NEW_YAML_CONTENT)
        assert resp.status == 200, await resp.text()
        assert (await resp.json())["validated"] is True
        assert "Door Light Updated" in (config_dir / "automations.yaml").read_text()
        assert check_calls == ["check_config", "check_config"]


async def test_a_write_that_repairs_part_of_a_broken_config_passes(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    """Fixing one of two problems moves the other one's line: the same problem, so the repair is kept (D-9)."""
    two = Report(True, (), (NO_MAX.format(n=1), NO_MAX.format(n=3)))
    moved = Report(True, (), (NO_MAX.format(n=4),))
    check_calls.answers = [two, moved]

    resp = await _apply(client, auth_headers, "numbers.yaml", "a:\n  min: 0\n  max: 1\nb:\n  min: 0\n")
    assert resp.status == 200, await resp.text()
    assert (await resp.json())["validated"] is True


async def test_a_second_copy_of_a_problem_is_new(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    """Two entries missing `max` differ only in their line: the count grew, so the write is undone."""
    check_calls.answers = [WARNED, Report(True, (), (NO_MAX.format(n=1), NO_MAX.format(n=3)))]

    resp = await _apply(client, auth_headers, "numbers.yaml", "a:\n  min: 0\nb:\n  min: 0\n")
    assert resp.status == 400, await resp.text()
    body = await resp.text()
    # Nothing says which copy is the new one, so both are named.
    assert NO_MAX.format(n=1) in body and NO_MAX.format(n=3) in body, body
    assert not (config_dir / "numbers.yaml").exists()


async def test_unavailable_validation_before_the_write_writes_nothing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    check_calls.answers = [core_api.CoreAPIUnavailableError("timed out")]
    before = (config_dir / "automations.yaml").read_bytes()

    resp = await _apply(client, auth_headers, "automations.yaml", NEW_YAML_CONTENT)
    assert resp.status == 503
    assert "timed out" in (body := await resp.text()) and "Nothing was written" in body, body
    assert (config_dir / "automations.yaml").read_bytes() == before
    assert not (config_dir / ".hactl_backups").exists(), "a backup was taken for a write that never happened"
    assert check_calls == ["check_config"]


async def test_apply_validation_unavailable_rolls_back(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    """A validator that cannot run after the write (timeout/unreachable) must gate the write, not skip it."""
    check_calls.answers = [CLEAN, core_api.CoreAPIUnavailableError("timed out")]
    original_content = (config_dir / "automations.yaml").read_text()

    resp = await _apply(client, auth_headers, "automations.yaml", NEW_YAML_CONTENT)
    assert resp.status == 503
    assert "Backup restored" in await resp.text()
    # Write must have been rolled back — a failed check never un-gates the write.
    assert (config_dir / "automations.yaml").read_text() == original_content


async def test_apply_skipped_when_no_supervisor_token(
    client: TestClient, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No SUPERVISOR_TOKEN -> validation is skipped and the write is allowed (dev stack).

    Auth fails closed for bearer when the token is unset, so this exercises the
    handler via a trusted ingress source instead.
    """
    monkeypatch.setenv("SUPERVISOR_TOKEN", "")
    monkeypatch.setenv("INGRESS_PROXY_IPS", "127.0.0.1")

    resp = await client.put(
        "/v1/config/file?path=automations.yaml&dry_run=false",
        data=NEW_YAML_CONTENT,
        headers={"X-Ingress-Path": "/api/hassio_ingress/x", "Content-Type": "text/plain"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "applied"
    assert data["validated"] is False


async def test_write_empty_body_rejected(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await client.put(
        "/v1/config/file?path=automations.yaml&dry_run=false",
        data="",
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 400


async def test_write_invalid_yaml_rejected(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await client.put(
        "/v1/config/file?path=automations.yaml&dry_run=false",
        data=": invalid:\n  - :\n  [broken",
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 400


async def test_write_path_traversal_rejected(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await client.put(
        "/v1/config/file?path=../etc/passwd&dry_run=false",
        data="hacked: true\n",
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 400


async def test_write_secrets_denied(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    (config_dir / "secrets.yaml").write_text("wifi_password: hunter2\n")
    resp = await client.put(
        "/v1/config/file?path=secrets.yaml&dry_run=false",
        data="wifi_password: newpassword\n",
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 403


async def test_write_storage_denied(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    """The write route refuses `.storage` exactly like the two read routes.

    A guard applied to one route and not its siblings is the "two of four
    sites" defect class this project keeps hitting (see INVARIANTS.md C-3).
    """
    resp = await client.put(
        "/v1/config/file?path=.storage/core.config_entries&dry_run=false",
        data="hacked: true\n",
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 403
    # Nothing must have been written under .storage by a refused request.
    assert not (config_dir / ".storage" / "core.config_entries").exists()


async def test_concurrent_writes_no_corruption(client: TestClient, auth_headers: dict[str, str]) -> None:
    """Two simultaneous writes to the same file must not corrupt it — last write wins cleanly."""
    import asyncio

    payload_a = "concurrent_test:\n  writer: A\n  value: 1\n"
    payload_b = "concurrent_test:\n  writer: B\n  value: 2\n"

    async def write(payload: str) -> int:
        resp = await client.put(
            "/v1/config/file?path=concurrent-test.yaml&dry_run=false",
            data=payload,
            headers={**auth_headers, "Content-Type": "text/plain"},
        )
        return resp.status

    results = await asyncio.gather(write(payload_a), write(payload_b))

    # Both must succeed (200) — no 500/lock errors
    for status in results:
        assert status == 200, f"unexpected status {status} during concurrent write"

    # File must be valid YAML and match exactly one of the two payloads
    resp = await client.get(
        "/v1/config/file?path=concurrent-test.yaml",
        headers=auth_headers,
    )
    assert resp.status == 200
    content = (await resp.json())["content"]

    assert content in (payload_a, payload_b), (
        f"file content is neither payload_a nor payload_b — possible corruption:\n{content!r}"
    )
