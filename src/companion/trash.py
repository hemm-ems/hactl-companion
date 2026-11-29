"""The trash: where a removed file or directory goes instead of being deleted (C-18).

``DELETE /v1/config/file`` never unlinks. It moves the path, with one
``os.rename``, to ``.hactl_backups/trash/<trash_id>/<original relpath>`` and
writes ``.hactl_backups/trash/<trash_id>.manifest.json`` beside the batch. A
rename is atomic on one filesystem and impossible across two: there it fails
with ``EXDEV``, and this module turns that (and every other ``OSError``) into a
refusal with nothing moved. A copy-then-unlink fallback is deliberately absent;
it is the one way a "move" could lose data halfway.

The location follows :mod:`companion.backups`: the leading dot keeps Home
Assistant's loader, the config listing and an operator's ``ls`` out of it, and
it shares the hidden root the C-5 backups already use, so the trash is the
backup a removal leaves behind (C-5 accepts it as such).

There is no automatic expiry (decided 2026-11-29: a delete that disappears on
a timer is a surprise). Restoring is :func:`move_back` for the rollback today,
and ``config trash restore`` later.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from companion.backups import BACKUP_DIRNAME
from companion.pathguard import DENIED_DIRS, is_denied
from companion.paths import hactl_dir

TRASH_DIRNAME = "trash"
MANIFEST_SUFFIX = ".manifest.json"

#: The removal cap (decided 2026-11-29): a directory holding more is refused,
#: naming both numbers. Tunable; the walk stops counting just past either.
MAX_FILES = 5_000
MAX_BYTES = 500_000_000

#: How many entry paths a description shows (the dry run's "first 20").
SAMPLE_PATHS = 20

# Home Assistant's own files and directories at the config root. Matched
# case-insensitively, like the path guard. Root only: these names mean Home
# Assistant's files *there*; an `old_backup/automations.yaml` is somebody's copy.
ROOT_FILES: frozenset[str] = frozenset(
    {"configuration.yaml", "automations.yaml", "scripts.yaml", "scenes.yaml", ".ha_version"}
)
ROOT_FILE_PREFIXES: tuple[str, ...] = ("home-assistant_v2.db", "home-assistant.log")
# `deps/` is HA's package cache; `custom_components/`, `www/` and `blueprints/`
# are refused until a reference check exists (decided 2026-11-29: a dashboard's
# `/local/` URL or an automation's `use_blueprint` would dangle silently);
# `hactl/` is hactl's own state (E-8).
ROOT_DIRS: frozenset[str] = frozenset({"deps", "custom_components", "www", "blueprints", hactl_dir(Path()).name})


class RefusedError(Exception):
    """The path may not be moved; nothing has been. ``status`` is the HTTP answer."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status
        # The answer reads this, never ``str(exc)``: a message this module wrote, not a traceback.
        self.reason = message


def refusal_reason(rel: str) -> str | None:
    """Why the config-relative path ``rel`` may never be moved, or None.

    The C-3 path guard is part of the list (``secrets.yaml`` anywhere,
    ``.storage``), and so is everything hactl keeps for undoing changes: a
    ``.hactl_backups`` directory, at any depth, holds C-5 backups or the trash.
    """
    parts = Path(rel).parts
    lowered = [part.lower() for part in parts]
    if BACKUP_DIRNAME in lowered:
        return f"{rel} is in a {BACKUP_DIRNAME} directory (hactl's backups and trash)"
    if any(part in DENIED_DIRS for part in lowered) or is_denied(parts[-1]):
        return f"{rel} is denied (the path guard: secrets.yaml, .storage)"
    if lowered[0] in ROOT_DIRS:
        return f"{rel} is in {parts[0]}/, which is never removed"
    if len(parts) == 1 and (lowered[0] in ROOT_FILES or lowered[0].startswith(ROOT_FILE_PREFIXES)):
        return f"{rel} is one of Home Assistant's own files"
    return None


@dataclass
class Entry:
    """One thing a move takes: a regular file or a symlink (never followed)."""

    rel: str
    kind: str  # "file" | "symlink"
    size: int


@dataclass
class Survey:
    """A walk of one path: what a move of it would take, and what forbids one."""

    rel: str
    kind: str  # "file" | "dir" | "symlink"
    entries: list[Entry] = field(default_factory=list)
    bytes: int = 0
    over_cap: bool = False
    refused: list[str] = field(default_factory=list)

    @property
    def files(self) -> int:
        return len(self.entries)

    def sample(self) -> list[str]:
        return [entry.rel for entry in self.entries[:SAMPLE_PATHS]]


def _kind(mode: int) -> str | None:
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "dir"
    return None


def survey(root: Path, leaf: Path) -> Survey:
    """Walk ``leaf`` (inside ``root``, as :func:`pathguard.confine_leaf` returned it).

    Symlinks are entries, never followed. Every name is walked, dot-names
    included, because a move takes them all; a directory the path guard denies
    is recorded as refused and not entered. The walk stops once the tree is past
    the cap (``over_cap``), so a huge tree costs a bounded walk.

    Refusals, raised as :class:`RefusedError`: a special file (fifo, socket,
    device), a directory that cannot be read (its contents would be unknown), and
    a directory on another filesystem than the path itself — a mount inside the
    tree, which one rename could not carry.
    """
    rel = os.path.relpath(leaf, root)
    info = os.lstat(leaf)
    kind = _kind(info.st_mode)
    if kind is None:
        raise RefusedError(f"{rel} is not a regular file, directory or symlink")
    found = Survey(rel=rel, kind=kind)
    if reason := refusal_reason(rel):
        found.refused.append(reason)
    if kind != "dir":
        found.entries.append(Entry(rel, kind, info.st_size))
        found.bytes = info.st_size
        return found

    device = info.st_dev

    def unreadable(exc: OSError) -> None:
        raise RefusedError(f"{os.path.relpath(exc.filename, root)} cannot be read, so what it holds is unknown")

    for walk_root, dirs, files in os.walk(leaf, onerror=unreadable):
        dirs.sort()
        here = os.path.relpath(walk_root, root)
        if os.lstat(walk_root).st_dev != device:
            raise RefusedError(f"{here} is another filesystem mounted inside {rel}; one rename cannot move it")
        kept: list[str] = []
        names = sorted(files) + [d for d in dirs]
        for name in names:
            path = os.path.join(walk_root, name)
            child = os.path.relpath(path, root)
            child_info = os.lstat(path)
            child_kind = _kind(child_info.st_mode)
            if child_kind is None:
                raise RefusedError(f"{child} is not a regular file, directory or symlink")
            if reason := refusal_reason(child):
                found.refused.append(reason)
            if child_kind == "dir":
                if name.lower() not in DENIED_DIRS:
                    kept.append(name)
                continue
            found.entries.append(Entry(child, child_kind, child_info.st_size))
            found.bytes += child_info.st_size
            if found.files > MAX_FILES or found.bytes > MAX_BYTES:
                found.over_cap = True
                return found
        dirs[:] = kept
    return found


def check_movable(found: Survey) -> None:
    """Raise :class:`RefusedError` unless every entry in ``found`` may be moved."""
    if found.refused:
        more = f" (and {len(found.refused) - 1} more)" if len(found.refused) > 1 else ""
        holds = "" if found.refused[0].startswith(found.rel + " ") else f"{found.rel} holds a refused path: "
        raise RefusedError(f"{holds}{found.refused[0]}{more}")
    if found.kind == "dir" and found.over_cap:
        raise RefusedError(
            f"{found.rel} holds more than {MAX_FILES:,} files or {MAX_BYTES // 1_000_000:,} MB, the removal cap"
        )


def trash_root(root: Path) -> Path:
    return root / BACKUP_DIRNAME / TRASH_DIRNAME


def check_same_filesystem(root: Path, leaf: Path) -> None:
    """Refuse before anything moves when the trash is on another filesystem than ``leaf``.

    ``os.rename`` would answer ``EXDEV`` anyway; asking first makes the dry run
    refuse exactly where the apply would. The nearest existing ancestor of the
    trash is asked, since the trash itself may not exist yet.
    """
    probe = trash_root(root)
    while not probe.exists():
        probe = probe.parent
    if os.lstat(leaf).st_dev != os.stat(probe).st_dev:
        rel = os.path.relpath(leaf, root)
        raise RefusedError(
            f"{rel} is on another filesystem than {BACKUP_DIRNAME}/{TRASH_DIRNAME}; a move would have to copy "
            "and delete, which this route never does"
        )


@dataclass
class Batch:
    """One move into the trash: where it went, so it can be described or moved back."""

    trash_id: str
    directory: Path  # .hactl_backups/trash/<trash_id>
    source: Path  # the original path
    dest: Path  # where it now lives

    @property
    def manifest(self) -> Path:
        return self.directory.with_name(self.directory.name + MANIFEST_SUFFIX)


def _claim_batch(root: Path) -> tuple[str, Path]:
    """Create a fresh, empty batch directory; its name is the trash id."""
    parent = trash_root(root)
    parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for n in range(1, 1000):
        trash_id = stamp if n == 1 else f"{stamp}-{n}"
        directory = parent / trash_id
        if directory.with_name(trash_id + MANIFEST_SUFFIX).exists():
            continue
        try:
            directory.mkdir()
        except FileExistsError:
            continue
        return trash_id, directory
    raise RefusedError("no free trash id for this second", status=503)


def _prune_empty(start: Path, batch_dir: Path) -> None:
    """Remove the empty directories a move prepared, from ``start`` up to ``batch_dir``.

    ``os.rmdir`` refuses a non-empty directory, so this can only ever take away
    a directory with nothing in it: the scaffolding of a move that did not
    happen, or of one that was moved back. It is the only removal C-18 allows,
    and only inside one batch.
    """
    current = start
    while current == batch_dir or batch_dir in current.parents:
        try:
            os.rmdir(current)
        except OSError:
            return
        if current == batch_dir:
            return
        current = current.parent


def move_to_trash(root: Path, leaf: Path) -> Batch:
    """Move ``leaf`` into a new batch with one ``os.rename``; on any ``OSError``, refuse.

    Nothing has moved when this raises: the rename either happened whole or not
    at all, and the empty batch directory it prepared is taken away again.
    """
    rel = os.path.relpath(leaf, root)
    trash_id, directory = _claim_batch(root)
    dest_path = os.path.normpath(os.path.join(directory, rel))
    if not dest_path.startswith(str(directory) + os.sep):
        _prune_empty(directory, directory)
        raise RefusedError(f"{rel} does not map into the trash")
    dest = Path(dest_path)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(leaf, dest)
    except OSError as exc:
        _prune_empty(dest.parent, directory)
        name = errno.errorcode.get(exc.errno or 0, "OSError")
        hint = " (another filesystem: a move would have to copy and delete)" if exc.errno == errno.EXDEV else ""
        msg = f"{rel} could not be moved to the trash: {name}{hint}: {exc.strerror}; nothing moved"
        raise RefusedError(msg) from exc
    return Batch(trash_id=trash_id, directory=directory, source=leaf, dest=dest)


def move_back(batch: Batch) -> None:
    """Undo :func:`move_to_trash`: the path goes back where it was, the empty batch away.

    Refuses to overwrite: if something was created at the original path in the
    meantime, the batch stays in the trash and the error says where.
    """
    if os.path.lexists(batch.source):
        msg = f"{batch.source} exists again; the moved copy stays in {batch.directory}"
        raise OSError(errno.EEXIST, msg)
    os.rename(batch.dest, batch.source)
    _prune_empty(batch.dest.parent, batch.directory)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest_rows(batch: Batch, root: Path) -> Iterator[dict[str, Any]]:
    """One row per moved entry, read from where it now lives (the bytes really in the trash)."""
    rel = os.path.relpath(batch.source, root)
    if batch.dest.is_symlink() or not batch.dest.is_dir():
        yield _row(rel, batch.dest)
        return
    for walk_root, dirs, files in os.walk(batch.dest):
        dirs.sort()
        names = sorted(files) + [d for d in dirs if os.path.islink(os.path.join(walk_root, d))]
        for name in names:
            path = Path(walk_root) / name
            yield _row(os.path.join(rel, os.path.relpath(path, batch.dest)), path)


def _row(rel: str, path: Path) -> dict[str, Any]:
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        return {"path": rel, "size": info.st_size, "symlink": os.readlink(path)}
    return {"path": rel, "size": info.st_size, "sha256": _sha256(path)}


def write_manifest(batch: Batch, root: Path, **fields: Any) -> list[dict[str, Any]]:
    """Write ``<batch>.manifest.json``: what moved, from where, with each file's size and sha256."""
    rows = list(_manifest_rows(batch, root))
    document = {
        "trash_id": batch.trash_id,
        "created": datetime.now(UTC).isoformat(timespec="seconds"),
        "path": os.path.relpath(batch.source, root),
        **fields,
        "entries": rows,
    }
    tmp = batch.manifest.with_name(batch.manifest.name + ".tmp")
    tmp.write_text(json.dumps(document, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    os.replace(tmp, batch.manifest)
    return rows
