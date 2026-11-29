"""``GET /v1/config/trash`` and ``POST /v1/config/trash/restore``: the way back out of the trash (D-8, C-20).

Each refusal is asserted twice, as in ``test_config_rm.py``: by its status and
message, and by the disk being byte-identical afterwards (the trash included),
so a refusal that happened after something moved cannot pass.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from companion import core_api, trash
from companion.backups import BACKUP_DIRNAME
from tests.test_config_rm import CLEAN, WARNED, CheckCalls, Report, _rm, _seed, _tree

if TYPE_CHECKING:
    from aiohttp.test_utils import TestClient

TRASH = Path(BACKUP_DIRNAME) / trash.TRASH_DIRNAME


@pytest.fixture
def check_calls(monkeypatch: pytest.MonkeyPatch) -> CheckCalls:
    calls = CheckCalls()
    calls.answers = [CLEAN]

    async def _report() -> core_api.ConfigReport:
        answer = calls.answers[min(len(calls), len(calls.answers) - 1)]
        calls.append("check_config")
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[no-any-return]

    monkeypatch.setattr(core_api, "check_config_report", _report)
    return calls


async def _remove(client: TestClient, headers: dict[str, str], path: str) -> dict[str, Any]:
    resp = await _rm(client, headers, path, apply=True)
    body = await resp.json()
    assert resp.status == 200, body
    return body  # type: ignore[no-any-return]


async def _restore(
    client: TestClient, headers: dict[str, str], trash_id: Any, *, apply: bool = False, body: Any = None
) -> Any:
    payload = body if body is not None else {"trash_id": trash_id}
    if apply:
        payload["dry_run"] = False
    return await client.post("/v1/config/trash/restore", json=payload, headers=headers)


async def _list(client: TestClient, headers: dict[str, str]) -> list[dict[str, Any]]:
    resp = await client.get("/v1/config/trash", headers=headers)
    body = await resp.json()
    assert resp.status == 200, body
    return body["batches"]  # type: ignore[no-any-return]


def _outside_trash(root: Path) -> dict[str, Any]:
    return {k: v for k, v in _tree(root).items() if not k.startswith(BACKUP_DIRNAME)}


def _dirs(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_dir() and not p.is_symlink()}


def _make_batch(root: Path, trash_id: str, rel: str, body: str = "x") -> trash.Batch:
    """A batch built the way a removal builds it, under a chosen id (for ordering and damage tests)."""
    _seed(root, {rel: body})
    real = root.resolve()
    directory = real / TRASH / trash_id
    directory.mkdir(parents=True)
    dest = directory / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.rename(real / rel, dest)
    batch = trash.Batch(trash_id=trash_id, directory=directory, source=real / rel, dest=dest)
    trash.write_manifest(batch, real, kind="file", loaded=False, validated=False)
    return batch


def _manifest(root: Path, trash_id: str) -> Path:
    return root / TRASH / (trash_id + trash.MANIFEST_SUFFIX)


# ---------------------------------------------------------------------------
# The round trip: rm then restore is byte-identical, the inode kept
# ---------------------------------------------------------------------------


def _seed_dir(root: Path) -> str:
    _seed(root, {"appdaemon/apps/hello.py": "print('hi')\n", "appdaemon/.venv/x": "v", "appdaemon/a.yaml": "a: 1\n"})
    (root / "appdaemon" / "to_conf").symlink_to("../configuration.yaml")
    return "appdaemon"


def _seed_file(root: Path) -> str:
    _seed(root, {"esphome/archive/old_node.yaml": "esphome:\n  name: old\n"})
    return "esphome/archive/old_node.yaml"


def _seed_symlink(root: Path) -> str:
    (root / "link.yaml").symlink_to("configuration.yaml")
    return "link.yaml"


@pytest.mark.parametrize("seed", [_seed_file, _seed_dir, _seed_symlink], ids=["file", "dir", "symlink"])
async def test_rm_then_restore_is_byte_identical(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, seed: Any
) -> None:
    rel = seed(config_dir)
    before = _tree(config_dir)
    inode = os.lstat(config_dir / rel).st_ino
    moved = await _remove(client, auth_headers, rel)
    assert _tree(config_dir) != before

    dry = await _restore(client, auth_headers, moved["trash_id"])
    dry_body = await dry.json()
    assert dry.status == 200, dry_body
    assert dry_body["status"] == "dry_run" and dry_body["restored"] == moved["moved"]
    assert not os.path.lexists(config_dir / rel), "the dry run must not restore"

    resp = await _restore(client, auth_headers, moved["trash_id"], apply=True)
    body = await resp.json()
    assert resp.status == 200, body
    assert body == {
        "status": "restored",
        "trash_id": moved["trash_id"],
        "trash": moved["trash"],
        "path": rel,
        "kind": moved["kind"],
        "files": moved["files"],
        "bytes": moved["bytes"],
        "restored": moved["moved"],
        "recreated": [],
        "loaded": False,
        "validated": False,
    }
    assert {k: v for k, v in dry_body.items() if k != "status"} == {
        k: v for k, v in body.items() if k in dry_body and k != "status"
    }, "the dry run reports exactly what the apply does"

    assert _outside_trash(config_dir) == {k: v for k, v in before.items() if not k.startswith(BACKUP_DIRNAME)}
    assert os.lstat(config_dir / rel).st_ino == inode, "the restore copied instead of renaming"
    assert not (config_dir / moved["trash"]).exists(), "the empty batch scaffolding must go"
    record = config_dir / TRASH / (moved["trash_id"] + trash.RESTORED_SUFFIX)
    assert json.loads(record.read_text(encoding="utf-8"))["path"] == rel, "the manifest is kept as the record"
    assert not _manifest(config_dir, moved["trash_id"]).exists()
    assert await _list(client, auth_headers) == []


async def test_dry_run_is_the_default_and_changes_nothing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"notebooks/a.txt": "a"})
    moved = await _remove(client, auth_headers, "notebooks")
    before = _tree(config_dir)
    resp = await client.post("/v1/config/trash/restore", json={"trash_id": moved["trash_id"]}, headers=auth_headers)
    assert resp.status == 200 and (await resp.json())["status"] == "dry_run"
    assert _tree(config_dir) == before


async def test_a_restored_batch_cannot_be_restored_twice(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"a.txt": "a"})
    moved = await _remove(client, auth_headers, "a.txt")
    assert (await _restore(client, auth_headers, moved["trash_id"], apply=True)).status == 200
    resp = await _restore(client, auth_headers, moved["trash_id"], apply=True)
    text = await resp.text()
    assert resp.status == 409 and "restored already" in text and trash.RESTORED_SUFFIX in text, text


async def test_an_unknown_batch_is_404(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await _restore(client, auth_headers, "20200101T000000Z", apply=True)
    assert resp.status == 404, await resp.text()


@pytest.mark.parametrize(
    "body",
    [
        {"trash_id": "../configuration.yaml"},
        {"trash_id": "20261129T143012Z/../.."},
        {"trash_id": "20261129T143012Z-1000"},
        {"trash_id": "20261129T143012"},
        {"trash_id": ""},
        {"trash_id": 20261129},
        {},
        {"trash_id": "20261129T143012Z", "dry_run": "false"},
        {"trash_id": "20261129T143012Z", "dry_run": 0},
        ["20261129T143012Z"],
    ],
    ids=[
        "traversal",
        "id-then-traversal",
        "suffix-too-long",
        "no-z",
        "empty",
        "number",
        "missing",
        "str-dry",
        "0-dry",
        "list",
    ],
)
async def test_a_bad_body_is_400(client: TestClient, auth_headers: dict[str, str], config_dir: Path, body: Any) -> None:
    before = _tree(config_dir)
    resp = await client.post("/v1/config/trash/restore", json=body, headers=auth_headers)
    assert resp.status == 400, f"{body!r}: {resp.status} {await resp.text()}"
    assert _tree(config_dir) == before


def test_the_trash_id_grammar_is_exactly_what_a_removal_mints() -> None:
    for good in ("20261129T143012Z", "20261129T143012Z-2", "20261129T143012Z-999"):
        assert trash.is_trash_id(good), good
    for bad in ("20261129T143012Z-1000", "x20261129T143012Z", "20261129T143012Z\n", "20261129T143012Z.manifest"):
        assert not trash.is_trash_id(bad), bad


# ---------------------------------------------------------------------------
# Refusals: occupied, damaged, mismatched, refused paths, parents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("what", ["file", "dir", "dangling-symlink"])
async def test_an_occupied_original_is_refused_and_never_overwritten(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, what: str
) -> None:
    _seed(config_dir, {"notes.txt": "old"})
    moved = await _remove(client, auth_headers, "notes.txt")
    if what == "file":
        _seed(config_dir, {"notes.txt": "new"})
    elif what == "dir":
        (config_dir / "notes.txt").mkdir()
    else:
        (config_dir / "notes.txt").symlink_to("nowhere")
    before = _tree(config_dir)

    listed = await _list(client, auth_headers)
    assert listed[0]["occupied"] is True and "problem" not in listed[0], listed
    for apply in (False, True):
        resp = await _restore(client, auth_headers, moved["trash_id"], apply=apply)
        text = await resp.text()
        assert resp.status == 409 and "exists again" in text and "never overwrites" in text, text
    assert _tree(config_dir) == before


async def test_a_path_created_while_validating_is_never_overwritten(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The checks run before a ``check_config`` that may take seconds; the rename asks ``lexists`` again."""
    moved = await _remove(client, auth_headers, "packages/energy.yaml")

    async def _meanwhile() -> core_api.ConfigReport:
        if not (config_dir / "packages/energy.yaml").exists():
            _seed(config_dir, {"packages/energy.yaml": "made meanwhile\n"})
        return CLEAN

    monkeypatch.setattr(core_api, "check_config_report", _meanwhile)
    resp = await _restore(client, auth_headers, moved["trash_id"], apply=True)
    text = await resp.text()
    assert resp.status == 409 and "exists again" in text and "nothing restored" in text, text
    assert (config_dir / "packages/energy.yaml").read_text() == "made meanwhile\n"
    assert (config_dir / moved["trash"] / "packages/energy.yaml").is_file()
    assert _manifest(config_dir, moved["trash_id"]).is_file()


@pytest.mark.parametrize(
    ("damage", "said"),
    [
        ("missing-manifest", "has no manifest"),
        ("not-json", "cannot be trusted (it is not JSON)"),
        ("wrong-id", "cannot be trusted (it names trash id"),
        ("entry-outside", "is not inside"),
        ("no-sha", "needs exactly one of sha256 or symlink"),
        ("missing-file", "notebooks/a.txt is missing"),
        ("added-file", "notebooks/extra.txt is not in the manifest"),
        ("resized", "notebooks/a.txt changed size"),
        ("missing-batch-dir", "is missing or not a directory"),
    ],
)
async def test_a_damaged_batch_is_listed_with_its_problem_and_refused(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, damage: str, said: str
) -> None:
    _seed(config_dir, {"notebooks/a.txt": "a", "notebooks/b.txt": "b"})
    moved = await _remove(client, auth_headers, "notebooks")
    manifest = _manifest(config_dir, moved["trash_id"])
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    batch = config_dir / moved["trash"]
    if damage == "missing-manifest":
        manifest.rename(manifest.with_name("aside.json"))
    elif damage == "not-json":
        manifest.write_text("{", encoding="utf-8")
    elif damage == "wrong-id":
        manifest.write_text(json.dumps({**doc, "trash_id": "20200101T000000Z"}), encoding="utf-8")
    elif damage == "entry-outside":
        doc["entries"][0]["path"] = "configuration.yaml"
        manifest.write_text(json.dumps(doc), encoding="utf-8")
    elif damage == "no-sha":
        del doc["entries"][0]["sha256"]
        manifest.write_text(json.dumps(doc), encoding="utf-8")
    elif damage == "missing-file":
        (batch / "notebooks/a.txt").rename(config_dir / "elsewhere.txt")
    elif damage == "added-file":
        (batch / "notebooks/extra.txt").write_text("e")
    elif damage == "resized":
        (batch / "notebooks/a.txt").write_text("aaaa")
    else:
        batch.rename(config_dir / "elsewhere")
    before = _tree(config_dir)

    listed = await _list(client, auth_headers)
    assert [row["trash_id"] for row in listed] == [moved["trash_id"]], "a damaged batch is never hidden"
    assert said in listed[0].get("problem", ""), listed
    if damage in {"missing-manifest", "not-json", "wrong-id", "entry-outside", "no-sha"}:
        assert set(listed[0]) == {"trash_id", "trash", "problem"}, listed

    for apply in (False, True):
        resp = await _restore(client, auth_headers, moved["trash_id"], apply=apply)
        text = await resp.text()
        assert resp.status == 409 and said in text, text
    assert _tree(config_dir) == before


async def test_a_sha_mismatch_is_refused_though_the_listing_cannot_see_it(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """Same size, other bytes: the listing compares sizes only (D-8); the restore hashes and refuses."""
    _seed(config_dir, {"notes.txt": "abc"})
    moved = await _remove(client, auth_headers, "notes.txt")
    (config_dir / moved["trash"] / "notes.txt").write_text("xyz")
    before = _tree(config_dir)

    assert "problem" not in (await _list(client, auth_headers))[0]
    for apply in (False, True):
        resp = await _restore(client, auth_headers, moved["trash_id"], apply=apply)
        text = await resp.text()
        assert resp.status == 409 and "notes.txt changed content (sha256)" in text, text
    assert _tree(config_dir) == before


async def test_a_symlink_that_points_elsewhere_in_the_trash_is_refused(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "ab.yaml").symlink_to("cd")
    moved = await _remove(client, auth_headers, "ab.yaml")
    link = config_dir / moved["trash"] / "ab.yaml"
    link.rename(config_dir / "aside")
    link.symlink_to("xy")
    resp = await _restore(client, auth_headers, moved["trash_id"])
    text = await resp.text()
    assert resp.status == 409 and "points somewhere else" in text, text


@pytest.mark.parametrize(
    ("rel", "said"),
    [
        ("hactl/policy.yaml", "hactl/, which is never removed"),
        (".storage/core.config_entries", "denied"),
        ("secrets.yaml", "denied"),
        ("configuration.yaml", "Home Assistant's own files"),
        ("../outside.yaml", "not a path inside the config directory"),
        ("/etc/passwd", "not a path inside the config directory"),
    ],
)
async def test_a_manifest_naming_a_refused_path_is_never_written(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, rel: str, said: str
) -> None:
    """The manifest is on disk where the File editor can change it: untrusted input (D-8)."""
    _seed(config_dir, {"plant.txt": "p"})
    moved = await _remove(client, auth_headers, "plant.txt")
    manifest = _manifest(config_dir, moved["trash_id"])
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    doc["path"] = rel
    doc["entries"][0]["path"] = rel
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    if (config_dir / rel).exists() and not rel.startswith(("/", "..")):
        (config_dir / rel).rename(config_dir / "aside")  # not occupied, so only the refusal can stop it
    before = _tree(config_dir)

    listed = await _list(client, auth_headers)
    assert said in listed[0]["problem"], listed
    for apply in (False, True):
        resp = await _restore(client, auth_headers, moved["trash_id"], apply=apply)
        text = await resp.text()
        assert resp.status == 409 and said in text, text
    assert _tree(config_dir) == before


async def test_a_tree_holding_a_refused_path_is_never_restored(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """A batch whose tree and manifest were both edited to carry a ``secrets.yaml``."""
    _seed(config_dir, {"notebooks/a.txt": "a"})
    moved = await _remove(client, auth_headers, "notebooks")
    batch = config_dir / moved["trash"]
    (batch / "notebooks/secrets.yaml").write_text("k: v\n")
    manifest = _manifest(config_dir, moved["trash_id"])
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    doc["entries"].append({"path": "notebooks/secrets.yaml", "size": 5, "sha256": "0" * 64})
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    resp = await _restore(client, auth_headers, moved["trash_id"])
    text = await resp.text()
    assert resp.status == 409 and "holds a path a removal refuses" in text, text


# ---------------------------------------------------------------------------
# Parents: recreated when missing, refused when replaced or held by another batch
# ---------------------------------------------------------------------------


async def test_missing_parents_are_recreated_and_only_those(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"esphome/archive/old.yaml": "esphome: {}\n"})
    moved = await _remove(client, auth_headers, "esphome/archive/old.yaml")
    os.rmdir(config_dir / "esphome/archive")
    os.rmdir(config_dir / "esphome")

    dry = await (await _restore(client, auth_headers, moved["trash_id"])).json()
    assert dry["recreated"] == ["esphome", "esphome/archive"], dry
    assert not (config_dir / "esphome").exists()

    body = await (await _restore(client, auth_headers, moved["trash_id"], apply=True)).json()
    assert body["recreated"] == ["esphome", "esphome/archive"], body
    assert (config_dir / "esphome/archive/old.yaml").read_text() == "esphome: {}\n"


async def test_a_refused_restore_takes_back_the_parents_it_created(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    _seed(config_dir, {"packages/sub/extra.yaml": "input_boolean: {}\n"})
    moved = await _remove(client, auth_headers, "packages/sub/extra.yaml")
    os.rmdir(config_dir / "packages/sub")
    check_calls.clear()
    check_calls.answers = [CLEAN, WARNED]
    dirs, before = _dirs(config_dir), _tree(config_dir)

    resp = await _restore(client, auth_headers, moved["trash_id"], apply=True)
    text = await resp.text()
    assert resp.status == 400 and "Moved back into the trash" in text, text
    assert _tree(config_dir) == before and _dirs(config_dir) == dirs, "packages/sub must be gone again"


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EACCES])
async def test_a_refused_rename_restores_nothing_and_takes_back_its_parents(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    _seed(config_dir, {"old/dir/a.txt": "a"})
    moved = await _remove(client, auth_headers, "old/dir/a.txt")
    os.rmdir(config_dir / "old/dir")
    dirs, before = _dirs(config_dir), _tree(config_dir)

    def _refuse(src: Any, dst: Any) -> None:
        raise OSError(code, os.strerror(code), str(src))

    monkeypatch.setattr(trash.os, "rename", _refuse)
    resp = await _restore(client, auth_headers, moved["trash_id"], apply=True)
    text = await resp.text()
    assert resp.status == 409 and errno.errorcode[code] in text and "nothing restored" in text, text
    assert _tree(config_dir) == before and _dirs(config_dir) == dirs


@pytest.mark.parametrize("what", ["file", "symlink"])
async def test_a_parent_that_is_no_directory_now_is_refused(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, what: str
) -> None:
    _seed(config_dir, {"esphome/archive/old.yaml": "e", "elsewhere/keep.txt": "k"})
    moved = await _remove(client, auth_headers, "esphome/archive/old.yaml")
    os.rmdir(config_dir / "esphome/archive")
    if what == "file":
        (config_dir / "esphome/archive").write_text("a file now")
        said = "esphome/archive is not a directory now"
    else:
        os.rmdir(config_dir / "esphome")
        (config_dir / "esphome").symlink_to("elsewhere")
        said = "is a symlink now"
    before = _tree(config_dir)
    for apply in (False, True):
        resp = await _restore(client, auth_headers, moved["trash_id"], apply=apply)
        text = await resp.text()
        assert resp.status == 409 and said in text, text
    assert _tree(config_dir) == before


async def test_a_parent_held_by_another_batch_names_the_batch_to_restore_first(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """Recreating ``appdaemon/`` would make the batch that holds it unrestorable (occupied)."""
    _seed(config_dir, {"appdaemon/apps/x.py": "x", "appdaemon/apps/y.py": "y"})
    inner = await _remove(client, auth_headers, "appdaemon/apps/x.py")
    outer = await _remove(client, auth_headers, "appdaemon")

    resp = await _restore(client, auth_headers, inner["trash_id"], apply=True)
    text = await resp.text()
    assert resp.status == 409 and f"restore {outer['trash_id']} first" in text, text
    assert not (config_dir / "appdaemon").exists()

    assert (await _restore(client, auth_headers, outer["trash_id"], apply=True)).status == 200
    assert (await _restore(client, auth_headers, inner["trash_id"], apply=True)).status == 200
    assert sorted(os.listdir(config_dir / "appdaemon/apps")) == ["x.py", "y.py"]


# ---------------------------------------------------------------------------
# Validation: exactly when the removal validated, or Home Assistant would load it now
# ---------------------------------------------------------------------------


async def test_a_validated_removal_is_restored_validated(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    moved = await _remove(client, auth_headers, "packages/energy.yaml")
    assert moved["validated"] is True and check_calls == ["check_config"] * 2

    dry = await (await _restore(client, auth_headers, moved["trash_id"])).json()
    assert dry["loaded"] is True and len(check_calls) == 2, "the dry run must not validate"

    body = await (await _restore(client, auth_headers, moved["trash_id"], apply=True)).json()
    assert body["loaded"] is True and body["validated"] is True, body
    assert check_calls == ["check_config"] * 4, "checked before the move back and after it"


@pytest.mark.parametrize(
    ("answers", "status", "said"),
    [
        ([CLEAN, WARNED], 400, "adds: Invalid config for 'input_number'"),
        ([CLEAN, Report(False, ("Integration error: duplicate key",), ())], 400, "adds: Integration error"),
        ([CLEAN, core_api.CoreAPIUnavailableError("timeout")], 503, "Config validation could not run: timeout"),
    ],
    ids=["new-warning", "new-error", "unavailable-after"],
)
async def test_a_restore_that_adds_a_problem_goes_back_into_the_trash(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    check_calls: CheckCalls,
    answers: list[Any],
    status: int,
    said: str,
) -> None:
    moved = await _remove(client, auth_headers, "packages/energy.yaml")
    check_calls.clear()
    check_calls.answers = answers
    before = _tree(config_dir)

    resp = await _restore(client, auth_headers, moved["trash_id"], apply=True)
    text = await resp.text()
    assert resp.status == status, text
    assert said in text and "Moved back into the trash; nothing was restored" in text, text
    assert check_calls == ["check_config", "check_config"]
    assert _tree(config_dir) == before, "the batch, its manifest and the config must be exactly as before"
    assert [row["trash_id"] for row in await _list(client, auth_headers)] == [moved["trash_id"]]


async def test_unavailable_validation_before_the_move_restores_nothing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    moved = await _remove(client, auth_headers, "packages/energy.yaml")
    check_calls.clear()
    check_calls.answers = [core_api.CoreAPIUnavailableError("timeout")]
    before = _tree(config_dir)
    resp = await _restore(client, auth_headers, moved["trash_id"], apply=True)
    text = await resp.text()
    assert resp.status == 503 and "Nothing was restored" in text, text
    assert check_calls == ["check_config"]
    assert _tree(config_dir) == before


async def test_a_problem_that_was_already_there_does_not_block_a_restore(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    moved = await _remove(client, auth_headers, "packages/energy.yaml")
    check_calls.clear()
    check_calls.answers = [WARNED, WARNED]
    resp = await _restore(client, auth_headers, moved["trash_id"], apply=True)
    assert resp.status == 200 and (await resp.json())["validated"] is True, await resp.text()


async def test_an_unloaded_removal_is_restored_unvalidated(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    """An already-broken config must not block putting back a file Home Assistant does not read."""
    _seed(config_dir, {"notebooks/a.txt": "a"})
    moved = await _remove(client, auth_headers, "notebooks")
    check_calls.answers = [Report(False, ("already broken",), ())]
    body = await (await _restore(client, auth_headers, moved["trash_id"], apply=True)).json()
    assert body["loaded"] is False and body["validated"] is False, body
    assert check_calls == []


@pytest.mark.parametrize(
    ("wiring", "rel"),
    [
        ("sensor: !include_dir_merge_list extra\n", "extra/x.yaml"),
        ("sensor: !include_dir_named extra\n", "extra"),
        ("sensor: !include extra.yaml\n", "extra.yaml"),
    ],
    ids=["dir-member", "dir-itself", "plain-include"],
)
async def test_a_path_home_assistant_loads_now_is_validated_though_its_removal_was_not(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls, wiring: str, rel: str
) -> None:
    """D-8: the removal's rule re-asked; a config that started loading the path never gets it back unchecked."""
    _seed(config_dir, {"extra/x.yaml": "[]\n", "extra.yaml": "[]\n"})
    moved = await _remove(client, auth_headers, rel)
    assert moved["loaded"] is False and check_calls == []
    with (config_dir / "configuration.yaml").open("a", encoding="utf-8") as f:
        f.write(wiring)

    body = await (await _restore(client, auth_headers, moved["trash_id"], apply=True)).json()
    assert body["loaded"] is True and body["validated"] is True, body
    assert check_calls == ["check_config", "check_config"]


@pytest.mark.parametrize("rel", ["extra/README.md", "extra/.hidden/x.yaml", "extra/old.yml"])
async def test_a_file_an_include_dir_skips_is_not_validated(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls, rel: str
) -> None:
    _seed(config_dir, {rel: "a: 1\n"})
    moved = await _remove(client, auth_headers, rel)
    with (config_dir / "configuration.yaml").open("a", encoding="utf-8") as f:
        f.write("sensor: !include_dir_merge_list extra\n")
    body = await (await _restore(client, auth_headers, moved["trash_id"], apply=True)).json()
    assert body["loaded"] is False, body
    assert check_calls == []


async def test_an_unparseable_configuration_yaml_refuses_a_restore(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"notebooks/a.txt": "a"})
    moved = await _remove(client, auth_headers, "notebooks")
    (config_dir / "configuration.yaml").write_text("homeassistant: [unclosed\n", encoding="utf-8")
    resp = await _restore(client, auth_headers, moved["trash_id"])
    text = await resp.text()
    assert resp.status == 409 and "configuration.yaml cannot be read" in text, text


# ---------------------------------------------------------------------------
# The listing
# ---------------------------------------------------------------------------


async def test_an_empty_trash_lists_nothing(client: TestClient, auth_headers: dict[str, str]) -> None:
    assert await _list(client, auth_headers) == []


async def test_the_listing_is_newest_first_with_the_suffix_as_a_number(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    ids = ["20261128T100000Z", "20261129T100000Z", "20261129T100000Z-2", "20261129T100000Z-9", "20261129T100000Z-10"]
    for n, trash_id in enumerate(ids):
        _make_batch(config_dir, trash_id, f"f{n}.txt")
    (config_dir / TRASH / "not-a-batch").mkdir()
    (config_dir / TRASH / "notes.txt").write_text("n")
    (config_dir / TRASH / ("20261127T100000Z" + trash.RESTORED_SUFFIX)).write_text("{}")

    listed = await _list(client, auth_headers)
    assert [row["trash_id"] for row in listed] == list(reversed(ids))


async def test_a_listed_batch_carries_its_manifest_fields(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"notebooks/a.txt": "a", "notebooks/sub/b.txt": "bb"})
    moved = await _remove(client, auth_headers, "notebooks")
    manifest = json.loads(_manifest(config_dir, moved["trash_id"]).read_text(encoding="utf-8"))
    assert await _list(client, auth_headers) == [
        {
            "trash_id": moved["trash_id"],
            "trash": moved["trash"],
            "moved_at": manifest["created"],
            "path": "notebooks",
            "kind": "dir",
            "files": 2,
            "bytes": 3,
            "loaded": False,
            "validated": False,
            "occupied": False,
        }
    ]


def test_a_new_batch_never_takes_the_id_of_a_restored_one(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A record is never overwritten: the id it names is not minted again."""
    root = config_dir.resolve()
    fixed = trash.datetime(2026, 11, 29, 12, 0, 0, tzinfo=trash.UTC)

    class _Clock(trash.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return fixed

    monkeypatch.setattr(trash, "datetime", _Clock)
    (root / TRASH).mkdir(parents=True)
    (root / TRASH / ("20261129T120000Z" + trash.RESTORED_SUFFIX)).write_text("{}")
    _seed(config_dir, {"a.txt": "a"})
    assert trash.move_to_trash(root, root / "a.txt").trash_id == "20261129T120000Z-2"
