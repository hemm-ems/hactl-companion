"""C-22: a write lands whole, one at a time, and its undo never erases another write (#187).

The route-table sweeps live in ``test_invariants.py`` with the other laws'
sweeps; this module holds the source gate, the helper's own behaviour, #187's
reproduction and the cases a sweep cannot express (a writer outside the
companion, the lock's wait bound).
"""

from __future__ import annotations

import ast
import asyncio
import errno
import os
import stat
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient

from companion import atomicio, core_api, trash, writelock
from companion.backups import BACKUP_DIRNAME

SRC = Path(__file__).resolve().parent.parent / "src" / "companion"

_CLEAN = core_api.ConfigReport(True, (), ())
_WARNED = core_api.ConfigReport(
    True, (), ("Invalid config for 'input_number' at probe.yaml, line 1: required key 'max' not provided",)
)


# ---------------------------------------------------------------------------
# The gate: no file is written any other way
# ---------------------------------------------------------------------------

# Where a write outside atomic_write is allowed, with the reason. Keyed by (file, function).
_ALLOWED: dict[tuple[str, str], str] = {
    ("atomicio.py", "atomic_write"): "the one writer",
    ("atomicio.py", "_write_all"): "the one writer's loop",
    ("atomicio.py", "_sync_dir"): "opens a directory read-only to fsync it",
    ("openapi.py", "write_spec"): "`make spec` writes the repo's spec file at build time; it never runs in the add-on",
}

# Calls that write or replace a file whatever their arguments.
_WRITERS = {
    "write_text",
    "write_bytes",
    "copy",
    "copy2",
    "copyfile",
    "copyfileobj",
    "move",
    "replace",
    "fdopen",
    "mkstemp",
    "NamedTemporaryFile",
    "TemporaryFile",
    "SpooledTemporaryFile",
    "touch",
    "truncate",
}


def _mode(call: ast.Call, position: int) -> str | None:
    """The mode a call to ``open`` passes, positionally at ``position`` or as ``mode=``; None if absent."""
    for keyword in call.keywords:
        if keyword.arg == "mode" and isinstance(keyword.value, ast.Constant):
            return str(keyword.value.value)
    if len(call.args) > position and isinstance(call.args[position], ast.Constant):
        return str(call.args[position].value)
    return None


def _writes(call: ast.Call) -> str | None:
    """Why ``call`` writes a file, or None."""
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
    if name is None:
        return None
    if name in _WRITERS:
        if name == "replace" and not (isinstance(func, ast.Attribute) and _is_os(func.value)):
            return None  # str.replace
        if name == "move" and not (isinstance(func, ast.Attribute) and _is_name(func.value, "shutil")):
            return None
        if name == "truncate" and isinstance(func, ast.Attribute) and not _is_os(func.value):
            return None  # an in-memory buffer's truncate
        return f"{name}()"
    if name == "write" and isinstance(func, ast.Attribute) and _is_os(func.value):
        return f"{name}()"
    if name == "open":
        if isinstance(func, ast.Attribute) and _is_os(func.value):
            return "os.open()"
        # builtin open(path, mode) or Path.open(mode)
        position = 1 if isinstance(func, ast.Name) else 0
        mode = _mode(call, position)
        if mode is not None and set(mode) & set("wax+"):
            return f"open(..., {mode!r})"
        # A mode the scan cannot read: on the builtin always suspicious, on a method only when named ``mode=``
        # (``SearchedLog.open(source, ...)`` is not a file).
        computed = len(call.args) > position if isinstance(func, ast.Name) else False
        if mode is None and (computed or any(k.arg == "mode" for k in call.keywords)):
            return "open() with a computed mode"
    return None


def _is_name(node: ast.expr, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _is_os(node: ast.expr) -> bool:
    return _is_name(node, "os")


class _Scan(ast.NodeVisitor):
    """Every writing call in one module, with the innermost function it sits in."""

    def __init__(self, rel: Path) -> None:
        self.rel = rel
        self.stack = ["<module>"]
        self.hits: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815 (ast.NodeVisitor dispatches on this name)

    def visit_Call(self, node: ast.Call) -> None:
        why = _writes(node)
        if why is not None and (self.rel.name, self.stack[-1]) not in _ALLOWED:
            self.hits.append(f"{self.rel}:{node.lineno} in {self.stack[-1]}: {why}")
        self.generic_visit(node)


def _violations(root: Path = SRC) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        scan = _Scan(path.relative_to(root))
        scan.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        found += scan.hits
    return found


def test_no_file_is_written_outside_atomic_write() -> None:
    """C-22: every file write goes through ``atomicio.atomic_write``; nothing truncates a file in place.

    #187 found four writers that opened their target with ``"w"`` and so
    truncated it before the first byte: an ENOSPC halfway left Home Assistant
    a half file. A new writer has to use the helper or be listed in
    ``_ALLOWED`` with its reason.
    """
    assert _violations() == [], "write files with companion.atomicio.atomic_write"


def test_the_gate_sees_each_kind_of_write(tmp_path: Path) -> None:
    """The scan is not vacuous: each way of writing that the gate exists for is reported."""
    planted = tmp_path / "planted.py"
    planted.write_text(
        "import os, shutil\n"
        "from pathlib import Path\n"
        "def a(p):\n    open(p, 'w')\n"
        "def b(p):\n    Path(p).open('a', encoding='utf-8')\n"
        "def c(p):\n    Path(p).write_text('x')\n"
        "def d(p, q):\n    shutil.copy2(p, q)\n"
        "def e(p, q):\n    os.replace(p, q)\n"
        "def f(p):\n    os.open(p, os.O_WRONLY)\n"
        "def g(p):\n    open(p, mode='r+b')\n"
        "def h(p):\n    Path(p).touch()\n"
        "def i(p):\n    os.truncate(p, 0)\n"
        "def j(fd):\n    os.write(fd, b'x')\n"
        "def ok(p, buf):\n    open(p, encoding='utf-8'); open(p, 'rb'); 'x'.replace('a', 'b'); buf.truncate(0)\n",
        encoding="utf-8",
    )
    hits = _violations(tmp_path)
    names = [h.split(" in ")[1].split(":")[0] for h in hits]
    assert names == ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"], hits


# ---------------------------------------------------------------------------
# atomic_write itself
# ---------------------------------------------------------------------------


def test_atomic_write_replaces_the_bytes_and_returns_their_digest(tmp_path: Path) -> None:
    target = tmp_path / "a.yaml"
    target.write_bytes(b"old\r\n")
    digest = atomicio.atomic_write(target, "new\r\nline\n")
    assert target.read_bytes() == b"new\r\nline\n", "no newline translation"
    assert digest == atomicio.digest(b"new\r\nline\n") == atomicio.file_digest(target)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.yaml"]


def test_atomic_write_keeps_the_mode_and_gives_a_new_file_0644(tmp_path: Path) -> None:
    kept = tmp_path / "kept.yaml"
    kept.write_text("x", encoding="utf-8")
    kept.chmod(0o640)
    atomicio.atomic_write(kept, "y")
    assert stat.S_IMODE(kept.stat().st_mode) == 0o640
    new = tmp_path / "new.yaml"
    atomicio.atomic_write(new, "y")
    assert stat.S_IMODE(new.stat().st_mode) == atomicio.NEW_FILE_MODE
    secret = tmp_path / "wg0.conf"
    secret.write_text("x", encoding="utf-8")
    atomicio.atomic_write(secret, "key", mode=0o600)
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600


def test_atomic_write_that_fails_leaves_the_old_bytes_and_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "automations.yaml"
    target.write_text("- id: a\n- id: b\n", encoding="utf-8")

    def _enospc(fd: int, data: bytes) -> None:
        os.write(fd, data[:10])
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(atomicio, "_write_all", _enospc)
    with pytest.raises(OSError) as raised:
        atomicio.atomic_write(target, "- id: c\n" * 100)
    assert raised.value.errno == errno.ENOSPC
    assert target.read_text(encoding="utf-8") == "- id: a\n- id: b\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["automations.yaml"]


def test_atomic_write_refuses_a_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real.yaml"
    real.write_text("x", encoding="utf-8")
    link = tmp_path / "link.yaml"
    link.symlink_to(real)
    with pytest.raises(OSError, match="symlink"):
        atomicio.atomic_write(link, "y")
    assert link.is_symlink() and real.read_text(encoding="utf-8") == "x"


def test_atomic_write_temp_file_is_never_loaded_by_an_include_dir(tmp_path: Path) -> None:
    """The temp name is hidden and does not end in .yaml: no ``!include_dir_*`` can read a half-made file."""
    seen: list[str] = []
    real_replace = os.replace

    def _replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        seen.append(Path(src).name)
        real_replace(src, dst)

    target = tmp_path / "x.yaml"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(atomicio.os, "replace", _replace)
        atomicio.atomic_write(target, "a: 1\n")
    assert len(seen) == 1 and seen[0].startswith(".") and not seen[0].endswith((".yaml", ".yml")), seen


# ---------------------------------------------------------------------------
# #187's reproduction, and what the lock cannot see
# ---------------------------------------------------------------------------


def _gated_report(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """``check_config`` clean before; the after check waits for ``release`` and reports a new warning."""
    calls: list[int] = []
    validating, release = asyncio.Event(), asyncio.Event()

    async def _report() -> core_api.ConfigReport:
        calls.append(1)
        if len(calls) == 2:
            validating.set()
            await release.wait()
            return _WARNED
        return _CLEAN

    monkeypatch.setattr(core_api, "check_config_report", _report)
    return validating, release


async def test_the_reported_race_no_longer_erases_the_queued_create(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#187 as filed: A's PUT blocks in validation, B creates an automation, A rolls back; B's automation stays."""
    validating, release = _gated_report(monkeypatch)
    original = (config_dir / "automations.yaml").read_text(encoding="utf-8")
    text = {**auth_headers, "Content-Type": "text/plain"}
    a = asyncio.create_task(
        client.put("/v1/config/file?path=automations.yaml&dry_run=false", headers=text, data=original + "\n# A\n")
    )
    await validating.wait()
    b = asyncio.create_task(
        client.post("/v1/config/automation", headers=text, data="id: created_by_b\nalias: B\ntrigger: []\naction: []\n")
    )
    await asyncio.sleep(0.2)
    assert not b.done(), "B was answered while A's write was still being validated"
    release.set()
    a_resp, b_resp = await a, await b
    assert a_resp.status == 400, await a_resp.text()
    assert b_resp.status == 201, await b_resp.text()
    after = (config_dir / "automations.yaml").read_text(encoding="utf-8")
    assert "created_by_b" in after, "A's rollback erased B's acknowledged write"
    assert "# A" not in after


def _outside_writer(path: Path, text: str) -> None:
    """A write the companion cannot see (Home Assistant's UI): straight to the disk, no lock."""
    path.write_text(text, encoding="utf-8")


async def test_a_rollback_never_overwrites_a_write_made_outside_the_companion(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-21: the file changed after this write, so the rollback refuses (409), keeps those bytes, names the backup."""
    validating, release = _gated_report(monkeypatch)
    target = config_dir / "automations.yaml"
    original = target.read_text(encoding="utf-8")
    a = asyncio.create_task(
        client.put(
            "/v1/config/file?path=automations.yaml&dry_run=false",
            headers={**auth_headers, "Content-Type": "text/plain"},
            data=original + "\n# A\n",
        )
    )
    await validating.wait()
    _outside_writer(target, original + "\n# saved in the HA UI\n")
    release.set()
    resp = await a
    body = await resp.json()
    assert resp.status == 409, body
    message = body["error"]["message"]
    assert "Config validation failed" in message and "required key 'max'" in message, message
    assert "changed after this write" in message and BACKUP_DIRNAME in message, message
    backup = message.split(f"{BACKUP_DIRNAME}/", 1)[1].split()[0].rstrip(".;,")
    assert (config_dir / BACKUP_DIRNAME / backup).read_text(encoding="utf-8") == original, "the named backup"
    assert target.read_text(encoding="utf-8") == original + "\n# saved in the HA UI\n", "the outside write was erased"


async def test_a_new_file_changed_outside_is_not_removed_by_the_rollback(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-21, the new-file half: the rollback would unlink the file it created; it was rewritten since, so it stays."""
    validating, release = _gated_report(monkeypatch)
    target = config_dir / "fresh.yaml"
    a = asyncio.create_task(
        client.put(
            "/v1/config/file?path=fresh.yaml&dry_run=false",
            headers={**auth_headers, "Content-Type": "text/plain"},
            data="a: 1\n",
        )
    )
    await validating.wait()
    _outside_writer(target, "b: 2\n")
    release.set()
    resp = await a
    assert resp.status == 409, await resp.text()
    assert target.read_text(encoding="utf-8") == "b: 2\n"


async def test_a_block_removal_rollback_never_overwrites_a_write_made_outside(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-21 on ``DELETE /v1/config/block`` (and so on the helper delete that shares ``guarded.apply_block``)."""
    target = config_dir / "configuration.yaml"
    target.write_text(
        target.read_text(encoding="utf-8") + "shell_command:\n  probe_old: echo old\n  probe_keep: echo keep\n",
        encoding="utf-8",
    )
    validating, release = _gated_report(monkeypatch)
    a = asyncio.create_task(
        client.delete(
            "/v1/config/block?path=configuration.yaml&key=shell_command.probe_old&dry_run=false", headers=auth_headers
        )
    )
    await validating.wait()
    outside = target.read_text(encoding="utf-8") + "# saved elsewhere\n"
    _outside_writer(target, outside)
    release.set()
    resp = await a
    body = await resp.json()
    assert resp.status == 409, body
    assert "changed after this write" in body["error"]["message"], body
    assert target.read_text(encoding="utf-8") == outside


async def test_a_write_that_cannot_get_the_lock_answers_503_and_writes_nothing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-20: the wait is bounded; the answer says nothing was written and when to try again."""
    monkeypatch.setattr(writelock, "WAIT_SECONDS", 0.1)
    before = (config_dir / "automations.yaml").read_bytes()
    lock = client.app[writelock.WRITE_LOCK]
    await lock.acquire()
    try:
        resp = await client.delete("/v1/config/automation?id=automation.door_light", headers=auth_headers)
        body = await resp.json()
    finally:
        lock.release()
    assert resp.status == 503, body
    assert resp.headers["Retry-After"] == writelock.RETRY_AFTER
    assert "nothing was written" in body["error"]["message"], body
    assert (config_dir / "automations.yaml").read_bytes() == before


async def test_a_stalled_request_body_never_holds_the_write_lock(
    client: TestClient, auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """C-22 / D-20: the body is read before the lock, so a client that stalls mid-body blocks no other write.

    Review of #193: with the body read inside the handler, a tunnel dropping in the
    middle of a PUT held the lock until TCP keepalive gave up, and every other write
    answered 503 for that long.
    """
    monkeypatch.setattr(writelock, "BODY_SECONDS", 1.0)
    monkeypatch.setattr(writelock, "WAIT_SECONDS", 0.3)
    assert client.server is not None
    reader, writer = await asyncio.open_connection(client.server.host, client.server.port)
    head = "".join(f"{k}: {v}\r\n" for k, v in auth_headers.items())
    writer.write(
        (
            "PUT /v1/config/file?path=automations.yaml&dry_run=true HTTP/1.1\r\n"
            f"Host: localhost\r\n{head}Content-Type: text/plain\r\nContent-Length: 100\r\n\r\n- id"
        ).encode()
    )
    await writer.drain()
    try:
        await asyncio.sleep(0.1)  # the stalled request is now inside the middleware, waiting for its body
        resp = await client.put("/v1/config/file?path=automations.yaml&dry_run=true", data="[]\n", headers=auth_headers)
        assert resp.status != 503, await resp.text()
        stalled = await asyncio.wait_for(reader.read(4096), timeout=5)
        assert stalled.startswith(b"HTTP/1.1 408"), stalled[:200]
    finally:
        writer.close()


async def test_a_removal_whose_manifest_cannot_be_written_is_moved_back(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C-22 on ``DELETE /v1/config/file``: a batch without a manifest cannot be restored, so the move is undone."""
    (config_dir / "notebooks").mkdir()
    (config_dir / "notebooks" / "a.txt").write_text("a\n", encoding="utf-8")

    def _enospc(fd: int, data: bytes) -> None:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(atomicio, "_write_all", _enospc)
    resp = await client.delete("/v1/config/file?path=notebooks&dry_run=false", headers=auth_headers)
    body = await resp.json()
    assert resp.status == 500, body
    assert "ENOSPC" in body["error"]["message"] and "moved back" in body["error"]["message"].lower(), body
    assert (config_dir / "notebooks" / "a.txt").read_text(encoding="utf-8") == "a\n"
    trash_dir = config_dir / BACKUP_DIRNAME / trash.TRASH_DIRNAME
    assert not trash_dir.exists() or not any(trash_dir.iterdir()), list(trash_dir.iterdir())
