"""``POST /v1/config/trash/empty``: the one route that deletes, and only inside the trash (D-12, C-18).

Every apply is checked against the whole disk: what the answer lists is gone,
everything else (outside the trash, the younger batches, a symlink's target) is
byte-identical.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from companion import trash
from companion.backups import BACKUP_DIRNAME
from tests.test_config_rm import _rm, _seed, _tree
from tests.test_config_trash import TRASH, _make_batch, _manifest

if TYPE_CHECKING:
    from aiohttp.test_utils import TestClient

URL = "/v1/config/trash/empty"


def _age(root: Path, trash_id: str, days: float) -> None:
    """Back-date a batch's manifest ``created`` by ``days``."""
    manifest = _manifest(root, trash_id)
    doc = json.loads(manifest.read_text())
    doc["created"] = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    manifest.write_text(json.dumps(doc))


def _set_mtime(path: Path, days: float) -> None:
    moment = (datetime.now(UTC) - timedelta(days=days)).timestamp()
    os.utime(path, (moment, moment), follow_symlinks=False)


async def _empty(client: TestClient, headers: dict[str, str], body: Any) -> Any:
    return await client.post(URL, json=body, headers=headers)


def _trash_names(root: Path) -> set[str]:
    return set(os.listdir(root / TRASH)) if (root / TRASH).exists() else set()


def _seed_three(root: Path) -> None:
    """An old batch (10 days), a young one (1 hour), and an old restored record (20 days)."""
    _make_batch(root, "20261101T000000Z", "notebooks/old.txt", "old!")
    _age(root, "20261101T000000Z", 10)
    _make_batch(root, "20261130T000000Z", "notebooks/new.txt", "new")
    _age(root, "20261130T000000Z", 1 / 24)
    _make_batch(root, "20261020T000000Z", "esphome/x.yaml", "x")
    _age(root, "20261020T000000Z", 20)
    shutil.rmtree(root / TRASH / "20261020T000000Z")  # restored: the record is what is left
    _manifest(root, "20261020T000000Z").rename(root / TRASH / ("20261020T000000Z" + trash.RESTORED_SUFFIX))


async def test_dry_run_is_the_default_and_lists_what_would_go(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed_three(config_dir)
    before = _tree(config_dir)
    resp = await _empty(client, auth_headers, {"older_than_seconds": 7 * 86400})
    assert resp.status == 200, await resp.text()
    body = await resp.json()

    manifest_size = _manifest(config_dir, "20261101T000000Z").stat().st_size
    record_size = (config_dir / TRASH / ("20261020T000000Z" + trash.RESTORED_SUFFIX)).stat().st_size
    assert body["status"] == "dry_run"
    assert body["older_than_seconds"] == 7 * 86400
    assert [row["trash_id"] for row in body["batches"]] == ["20261101T000000Z"]
    row = body["batches"][0]
    assert row["path"] == "notebooks/old.txt"
    assert row["trash"] == f"{TRASH}/20261101T000000Z"
    assert (row["files"], row["bytes"]) == (1, 4 + manifest_size)
    assert 10 * 86400 - 5 <= row["age_seconds"] <= 10 * 86400 + 5
    assert [rec["trash_id"] for rec in body["records"]] == ["20261020T000000Z"]
    assert body["records"][0]["bytes"] == record_size
    assert body["kept"] == 1
    assert (body["files"], body["bytes"]) == (3, 4 + manifest_size + record_size)
    assert _tree(config_dir) == before


async def test_apply_removes_exactly_what_the_dry_run_listed(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed_three(config_dir)
    outside = {k: v for k, v in _tree(config_dir).items() if not k.startswith(BACKUP_DIRNAME)}
    young = {k: v for k, v in _tree(config_dir).items() if "20261130T000000Z" in k}

    resp = await _empty(client, auth_headers, {"older_than_seconds": 7 * 86400, "dry_run": False})
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["status"] == "emptied"
    assert _trash_names(config_dir) == {"20261130T000000Z", "20261130T000000Z" + trash.MANIFEST_SUFFIX}
    after = _tree(config_dir)
    assert {k: v for k, v in after.items() if not k.startswith(BACKUP_DIRNAME)} == outside
    assert {k: v for k, v in after.items() if "20261130T000000Z" in k} == young


async def test_zero_empties_everything(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    _seed_three(config_dir)
    resp = await _empty(client, auth_headers, {"older_than_seconds": 0, "dry_run": False})
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert (len(body["batches"]), len(body["records"]), body["kept"]) == (2, 1, 0)
    assert _trash_names(config_dir) == set()


async def test_after_a_real_rm(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    _seed(config_dir, {"appdaemon/apps/a.py": "a", "appdaemon/apps/b.py": "bb"})
    resp = await _rm(client, auth_headers, "appdaemon", apply=True)
    assert resp.status == 200, await resp.text()
    trash_id = (await resp.json())["trash_id"]

    resp = await _empty(client, auth_headers, {"older_than_seconds": 3600, "dry_run": False})
    assert (await resp.json())["kept"] == 1  # a minute-old batch is younger than an hour
    resp = await _empty(client, auth_headers, {"older_than_seconds": 0, "dry_run": False})
    body = await resp.json()
    assert [row["trash_id"] for row in body["batches"]] == [trash_id]
    assert body["batches"][0]["files"] == 2
    assert _trash_names(config_dir) == set()


async def test_a_problem_batch_is_aged_by_its_directory(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _make_batch(config_dir, "20261101T000000Z", "a.txt")
    _manifest(config_dir, "20261101T000000Z").write_text("not json")
    _make_batch(config_dir, "20261102T000000Z", "b.txt")
    _manifest(config_dir, "20261102T000000Z").unlink()
    _set_mtime(config_dir / TRASH / "20261101T000000Z", 30)
    _set_mtime(config_dir / TRASH / "20261102T000000Z", 0)

    resp = await _empty(client, auth_headers, {"older_than_seconds": 86400, "dry_run": False})
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert [row["trash_id"] for row in body["batches"]] == ["20261101T000000Z"]
    assert "problem" in body["batches"][0]
    assert "path" not in body["batches"][0]
    assert body["kept"] == 1
    assert _trash_names(config_dir) == {"20261102T000000Z"}


async def test_a_manifest_without_its_directory_goes_by_its_own_mtime(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _make_batch(config_dir, "20261101T000000Z", "a.txt")
    _manifest(config_dir, "20261101T000000Z").write_text("{}")
    batch_dir = config_dir / TRASH / "20261101T000000Z"
    (batch_dir / "a.txt").unlink()
    batch_dir.rmdir()
    _set_mtime(_manifest(config_dir, "20261101T000000Z"), 3)
    resp = await _empty(client, auth_headers, {"older_than_seconds": 86400, "dry_run": False})
    body = await resp.json()
    assert [row["files"] for row in body["batches"]] == [0]
    assert _trash_names(config_dir) == set()


async def test_a_symlink_in_a_batch_is_unlinked_never_followed(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (outside / "precious.txt").write_text("keep me")
    (outside / "sub").mkdir()
    (outside / "sub" / "deep.txt").write_text("keep me too")
    _make_batch(config_dir, "20261101T000000Z", "a.txt")
    batch_dir = config_dir / TRASH / "20261101T000000Z"
    (batch_dir / "to_file").symlink_to(outside / "precious.txt")
    (batch_dir / "to_dir").symlink_to(outside / "sub", target_is_directory=True)
    (batch_dir / "to_conf").symlink_to("../../../configuration.yaml")
    conf = (config_dir / "configuration.yaml").read_bytes()

    resp = await _empty(client, auth_headers, {"older_than_seconds": 0, "dry_run": False})
    assert resp.status == 200, await resp.text()
    assert (await resp.json())["batches"][0]["files"] == 4
    assert _trash_names(config_dir) == set()
    assert (outside / "precious.txt").read_text() == "keep me"
    assert (outside / "sub" / "deep.txt").read_text() == "keep me too"
    assert (config_dir / "configuration.yaml").read_bytes() == conf


async def test_a_batch_directory_that_is_itself_a_symlink_is_unlinked_as_the_link(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (outside / "precious.txt").write_text("keep me")
    _make_batch(config_dir, "20261101T000000Z", "a.txt")
    batch_dir = config_dir / TRASH / "20261101T000000Z"
    (batch_dir / "a.txt").unlink()
    batch_dir.rmdir()
    batch_dir.symlink_to(outside, target_is_directory=True)

    resp = await _empty(client, auth_headers, {"older_than_seconds": 0, "dry_run": False})
    assert resp.status == 200, await resp.text()
    assert not os.path.lexists(batch_dir)
    assert (outside / "precious.txt").read_text() == "keep me"


async def test_names_that_are_not_trash_ids_are_never_touched(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _make_batch(config_dir, "20261101T000000Z", "a.txt")
    (config_dir / TRASH / "README.txt").write_text("mine")
    (config_dir / TRASH / "notes").mkdir()
    (config_dir / TRASH / "notes" / "n.txt").write_text("n")
    (config_dir / TRASH / "x.restored.json").write_text("{}")
    resp = await _empty(client, auth_headers, {"older_than_seconds": 0, "dry_run": False})
    assert resp.status == 200, await resp.text()
    assert _trash_names(config_dir) == {"README.txt", "notes", "x.restored.json"}


async def test_a_trash_that_resolves_outside_the_config_is_refused(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("elsewhere")
    (outside / "20261101T000000Z").mkdir()
    (outside / "20261101T000000Z" / "f").write_text("keep")
    (config_dir / BACKUP_DIRNAME).mkdir(exist_ok=True)
    (config_dir / TRASH).symlink_to(outside, target_is_directory=True)
    resp = await _empty(client, auth_headers, {"older_than_seconds": 0, "dry_run": False})
    assert resp.status == 409, await resp.text()
    assert (outside / "20261101T000000Z" / "f").read_text() == "keep"


async def test_no_trash_is_an_empty_answer(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    resp = await _empty(client, auth_headers, {"older_than_seconds": 0, "dry_run": False})
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert (body["batches"], body["records"], body["kept"], body["files"], body["bytes"]) == ([], [], 0, 0, 0)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"older_than_seconds": -1},
        {"older_than_seconds": 1.5},
        {"older_than_seconds": "3600"},
        {"older_than_seconds": True},
        {"older_than_seconds": None},
        {"older_than_seconds": 0, "dry_run": "false"},
        {"older_than_seconds": 0, "dry_run": 0},
        {"older_than_seconds": 0, "dryrun": False},
        [0],
    ],
)
async def test_bodies_that_are_not_strictly_typed_are_a_400(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, body: Any
) -> None:
    _make_batch(config_dir, "20261101T000000Z", "a.txt")
    before = _tree(config_dir)
    resp = await _empty(client, auth_headers, body)
    assert resp.status == 400, await resp.text()
    assert _tree(config_dir) == before


async def test_a_failure_halfway_names_what_was_emptied(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_batch(config_dir, "20261101T000000Z", "a.txt")
    _age(config_dir, "20261101T000000Z", 2)
    _make_batch(config_dir, "20261102T000000Z", "b.txt")
    _age(config_dir, "20261102T000000Z", 1)
    real_remove = trash._remove

    def failing(trash_dir: Path, top: Path, device: int) -> None:
        if "20261102T000000Z" in str(top):
            raise PermissionError(13, "Permission denied", str(top))
        real_remove(trash_dir, top, device)

    monkeypatch.setattr(trash, "_remove", failing)
    resp = await _empty(client, auth_headers, {"older_than_seconds": 0, "dry_run": False})
    assert resp.status == 500
    text = await resp.text()
    assert "stopped at 20261102T000000Z (EACCES: Permission denied)" in text
    assert "emptied before it: 20261101T000000Z" in text
    assert "Traceback" not in text


def test_below_refuses_a_path_outside_the_trash(tmp_path: Path) -> None:
    trash_dir = tmp_path.resolve() / "t"
    with pytest.raises(trash.RefusedError):
        trash._below(trash_dir, str(trash_dir / ".." / "x"))
    with pytest.raises(trash.RefusedError):
        trash._below(trash_dir, str(trash_dir))
    assert trash._below(trash_dir, str(trash_dir / "a" / "b")) == trash_dir / "a" / "b"


def test_another_device_inside_a_batch_is_refused_before_anything_goes(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_batch(config_dir, "20261101T000000Z", "sub/a.txt")
    root = config_dir.resolve()
    real_lstat = os.lstat
    mounted = str(root / TRASH / "20261101T000000Z" / "sub")

    def fake_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        info = real_lstat(path, *args, **kwargs)
        if str(path) == mounted:
            values = list(info)
            values[2] = info.st_dev + 1  # st_dev
            return os.stat_result(values)
        return info

    monkeypatch.setattr(trash.os, "lstat", fake_lstat)
    before = _tree(config_dir)
    with pytest.raises(trash.RefusedError, match="another filesystem"):
        trash.plan_empty(root, 0)
    assert _tree(config_dir) == before
