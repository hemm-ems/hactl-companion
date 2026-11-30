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
a timer is a surprise). ``POST /v1/config/trash/empty`` (D-12) is the one way
anything in the trash is deleted, asked for with an age and an explicit
``dry_run: false``: :func:`plan_empty` and :func:`empty`, the only unlinks C-18
allows. :func:`move_back` undoes a removal whose validation
failed; ``POST /v1/config/trash/restore`` (D-8, C-20) undoes a finished one,
through :func:`plan_restore`, :func:`put_back` and :func:`close_restore`. A
restored batch leaves its manifest behind as ``<trash_id>.restored.json``:
renamed, never unlinked.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from companion.backups import BACKUP_DIRNAME
from companion.pathguard import DENIED_DIRS, confine_leaf, is_denied, is_denied_path
from companion.paths import hactl_dir

TRASH_DIRNAME = "trash"
MANIFEST_SUFFIX = ".manifest.json"
#: What a restored batch's manifest is renamed to (D-8): the record that it was restored.
RESTORED_SUFFIX = ".restored.json"
#: Every trash id :func:`_claim_batch` mints, and nothing else: a timestamp, ``-n`` on a collision.
TRASH_ID_RE = re.compile(r"(\d{8}T\d{6}Z)(?:-(\d{1,3}))?")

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

    def __init__(self, message: str, status: int = 409) -> None:  # 404 and 503 too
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
    mtime: float  # its own lstat mtime (a symlink's, never its target's)


@dataclass
class Survey:
    """A walk of one path: what a move of it would take, and what forbids one."""

    rel: str
    kind: str  # "file" | "dir" | "symlink"
    entries: list[Entry] = field(default_factory=list)
    bytes: int = 0
    over_cap: bool = False
    refused: list[str] = field(default_factory=list)
    # A directory's first-level subdirectories (names, walk order): the summary's rows, empty ones included.
    subdirs: list[str] = field(default_factory=list)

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
        found.entries.append(Entry(rel, kind, info.st_size, info.st_mtime))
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
                    if walk_root == str(leaf):
                        found.subdirs.append(name)
                continue
            found.entries.append(Entry(child, child_kind, child_info.st_size, child_info.st_mtime))
            found.bytes += child_info.st_size
            if found.files > MAX_FILES or found.bytes > MAX_BYTES:
                found.over_cap = True
                return found
        dirs[:] = kept
    return found


@dataclass
class _Tally:
    """One summary row: what a part of the path holds, and its newest entry's mtime."""

    path: str
    files: int = 0
    bytes: int = 0
    newest: float | None = None

    def add(self, entry: Entry) -> None:
        self.files += 1
        self.bytes += entry.size
        if self.newest is None or entry.mtime > self.newest:
            self.newest = entry.mtime

    def row(self) -> dict[str, Any]:
        newest = None
        if self.newest is not None:
            newest = datetime.fromtimestamp(self.newest, UTC).isoformat(timespec="seconds")
        return {"path": self.path, "files": self.files, "bytes": self.bytes, "newest": newest}


def summarize(found: Survey) -> dict[str, Any]:
    """What ``found`` holds one level down (D-15): its own entries, then one row per first-level subdirectory.

    Every entry is counted exactly once, so the rows add up to the survey's
    totals. A symlink to a directory is an entry of its parent (it is moved as
    the link, never entered); an empty subdirectory is a row counting nothing.
    """
    top = _Tally(found.rel)
    below = {name: _Tally(os.path.join(found.rel, name)) for name in found.subdirs}
    prefix = found.rel + os.sep
    for entry in found.entries:
        head, sep, _ = entry.rel.removeprefix(prefix).partition(os.sep)
        if found.kind == "dir" and sep:
            below.setdefault(head, _Tally(os.path.join(found.rel, head))).add(entry)
        else:
            top.add(entry)
    return {"top_level": top.row(), "subdirs": [below[name].row() for name in sorted(below)]}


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
        # A restored batch keeps its id: its record must never be overwritten by a new batch's.
        if any(
            os.path.lexists(directory.with_name(trash_id + suffix)) for suffix in (MANIFEST_SUFFIX, RESTORED_SUFFIX)
        ):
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


def _manifest_rows(batch: Batch, root: Path, *, hashes: bool = True) -> Iterator[dict[str, Any]]:
    """One row per moved entry, read from where it now lives (the bytes really in the trash).

    Without ``hashes`` a file's row carries no ``sha256``: the cheap form the
    trash listing compares (presence, kind, size).
    """
    rel = os.path.relpath(batch.source, root)
    if batch.dest.is_symlink() or not batch.dest.is_dir():
        yield _row(rel, batch.dest, hashes=hashes)
        return
    for walk_root, dirs, files in os.walk(batch.dest):
        dirs.sort()
        names = sorted(files) + [d for d in dirs if os.path.islink(os.path.join(walk_root, d))]
        for name in names:
            path = Path(walk_root) / name
            yield _row(os.path.join(rel, os.path.relpath(path, batch.dest)), path, hashes=hashes)


def _row(rel: str, path: Path, *, hashes: bool = True) -> dict[str, Any]:
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        return {"path": rel, "size": info.st_size, "symlink": os.readlink(path)}
    if not hashes:
        return {"path": rel, "size": info.st_size}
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


# ---------------------------------------------------------------------------
# The way back: listing the trash and restoring a batch (D-8, C-20)
# ---------------------------------------------------------------------------

_KINDS = frozenset({"file", "dir", "symlink"})


def is_trash_id(value: str) -> bool:
    """True if ``value`` is a trash id :func:`_claim_batch` could have minted; never a path."""
    return TRASH_ID_RE.fullmatch(value) is not None


def _id_order(trash_id: str) -> tuple[str, int]:
    """Sort key: the timestamp, then the collision suffix as a number (``-10`` after ``-9``)."""
    match = TRASH_ID_RE.fullmatch(trash_id)
    assert match is not None
    return match.group(1), int(match.group(2) or 1)


def _trash_dir(root: Path) -> Path | None:
    """The trash directory, resolved and confined to ``root``; None when there is none yet.

    The ``realpath`` + ``startswith`` shape CodeQL models: every path below is
    built from the value this returns.
    """
    trash = os.path.realpath(trash_root(root))
    if not trash.startswith(str(root) + os.sep):
        raise RefusedError(f"{BACKUP_DIRNAME}/{TRASH_DIRNAME} resolves outside the config directory")
    return Path(trash) if os.path.isdir(trash) else None


def _batch_dir(trash: Path, trash_id: str) -> Path:
    directory = os.path.normpath(os.path.join(trash, trash_id))
    if not directory.startswith(str(trash) + os.sep):
        raise RefusedError(f"{trash_id} is not a trash id", status=400)
    return Path(directory)


@dataclass
class Stored:
    """One batch in the trash, as its manifest describes it; ``problem`` when it cannot be trusted."""

    trash_id: str
    directory: Path  # .hactl_backups/trash/<trash_id>, resolved
    problem: str | None = None
    readable: bool = False  # the manifest parsed; the fields below are its content
    rel: str = ""
    kind: str = ""
    created: str = ""
    loaded: bool = False
    validated: bool = False
    entries: list[dict[str, Any]] = field(default_factory=list)

    @property
    def manifest(self) -> Path:
        return self.directory.with_name(self.trash_id + MANIFEST_SUFFIX)

    @property
    def record(self) -> Path:
        return self.directory.with_name(self.trash_id + RESTORED_SUFFIX)

    @property
    def source(self) -> Path:
        """Where the path lives in the batch (confined below the batch directory)."""
        source = os.path.normpath(os.path.join(self.directory, self.rel))
        if not source.startswith(str(self.directory) + os.sep):
            raise RefusedError(f"the manifest of {self.trash_id} names {self.rel}, which does not map into its batch")
        return Path(source)

    @property
    def files(self) -> int:
        return len(self.entries)

    @property
    def bytes(self) -> int:
        return sum(row["size"] for row in self.entries)


def _parse_manifest(text: str, trash_id: str) -> dict[str, Any]:
    """The manifest :func:`write_manifest` wrote, checked field by field; ValueError says what is wrong.

    The manifest sits on disk where the File editor can change it, so it is
    untrusted input: a restore writes where it says.
    """
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        raise ValueError("it is not JSON") from None
    if not isinstance(doc, dict):
        raise ValueError("it is not a JSON object")
    if doc.get("trash_id") != trash_id:
        raise ValueError(f"it names trash id {doc.get('trash_id')!r}")
    rel = doc.get("path")
    if not isinstance(rel, str) or not rel or os.path.normpath(rel) != rel:
        raise ValueError("its path is not a normalized relative path")
    if doc.get("kind") not in _KINDS:
        raise ValueError(f"its kind is {doc.get('kind')!r}")
    for name in ("loaded", "validated"):
        if not isinstance(doc.get(name), bool):
            raise ValueError(f"its {name} is not a boolean")
    if not isinstance(doc.get("created"), str):
        raise ValueError("its created is not a string")
    entries = doc.get("entries")
    if not isinstance(entries, list):
        raise ValueError("its entries are not a list")
    for row in entries:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str):
            raise ValueError("an entry has no path")
        where = row["path"]
        inside = where == rel if doc["kind"] != "dir" else where.startswith(rel + "/")
        if not inside or os.path.normpath(where) != where:
            raise ValueError(f"entry {where!r} is not inside {rel}")
        size = row.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError(f"entry {where} has no size")
        digests = [key for key in ("sha256", "symlink") if isinstance(row.get(key), str)]
        if len(digests) != 1 or set(row) != {"path", "size", digests[0]}:
            raise ValueError(f"entry {where} needs exactly one of sha256 or symlink")
    if doc["kind"] != "dir" and len(entries) != 1:
        raise ValueError(f"a {doc['kind']} lists {len(entries)} entries")
    if doc["kind"] != "dir" and ("symlink" in entries[0]) != (doc["kind"] == "symlink"):
        raise ValueError(f"a {doc['kind']}'s entry has the other kind's digest")
    return doc


def read_stored(trash: Path, trash_id: str) -> Stored:
    """The batch ``trash_id`` with its manifest read; a problem recorded, never raised."""
    found = Stored(trash_id=trash_id, directory=_batch_dir(trash, trash_id))
    if not os.path.lexists(found.manifest):
        found.problem = "it has no manifest, so where it came from is unknown; restore it by hand"
        return found
    try:
        with open(found.manifest, encoding="utf-8") as stream:
            doc = _parse_manifest(stream.read(), trash_id)
    except (OSError, UnicodeDecodeError):
        found.problem = "its manifest cannot be read; restore it by hand"
        return found
    except ValueError as exc:
        found.problem = f"its manifest cannot be trusted ({exc}); restore it by hand"
        return found
    found.readable = True
    found.rel = doc["path"]
    found.kind = doc["kind"]
    found.created = doc["created"]
    found.loaded = doc["loaded"]
    found.validated = doc["validated"]
    found.entries = sorted(doc["entries"], key=lambda row: row["path"])
    return found


def restore_target(root: Path, rel: str) -> Path:
    """Where a restore of ``rel`` writes, checked as a removal would check it now; RefusedError if never.

    The parent is confined (:func:`pathguard.confine_leaf`) and must resolve to
    itself: the removal recorded the path with its parent resolved, so a
    symlink in it now would land the restore somewhere else.
    """
    try:
        target = confine_leaf(root, rel)
    except ValueError:
        raise RefusedError(f"{rel} is not a path inside the config directory") from None
    if os.path.relpath(target, root) != rel:
        raise RefusedError(f"a parent of {rel} is a symlink now; the restore would land somewhere else")
    if is_denied_path(target, root):
        raise RefusedError(f"{rel} is denied (the path guard: secrets.yaml, .storage)")
    if reason := refusal_reason(rel):
        raise RefusedError(reason)
    return target


def _disagreement(stored: Stored, root: Path, *, hashes: bool) -> str | None:
    """How the batch on disk differs from its manifest, or None (sha256 compared only with ``hashes``)."""
    try:
        source = stored.source
    except RefusedError as exc:
        return exc.reason
    if os.path.islink(stored.directory) or not os.path.isdir(stored.directory):
        return f"its batch directory {stored.trash_id} is missing or not a directory"
    if not os.path.lexists(source):
        return f"{stored.rel} is missing from the batch"
    info = os.lstat(source)
    if _kind(info.st_mode) != stored.kind:
        return (
            f"{stored.rel} is a {_kind(info.st_mode) or 'special file'} in the batch, the manifest says {stored.kind}"
        )
    batch = Batch(trash_id=stored.trash_id, directory=stored.directory, source=root / stored.rel, dest=source)
    try:
        found = list(_manifest_rows(batch, root, hashes=hashes))
    except OSError as exc:
        return f"the batch cannot be read ({errno.errorcode.get(exc.errno or 0, 'OSError')})"
    want = {row["path"]: row for row in stored.entries}
    have = {row["path"]: row for row in found}
    differences = [f"{path} is missing" for path in sorted(want.keys() - have.keys())]
    differences += [f"{path} is not in the manifest" for path in sorted(have.keys() - want.keys())]
    for path in sorted(want.keys() & have.keys()):
        expected, actual = want[path], have[path]
        if ("symlink" in expected) != ("symlink" in actual):
            differences.append(f"{path} changed kind")
        elif expected["size"] != actual["size"]:
            differences.append(f"{path} changed size")
        elif expected.get("symlink", actual.get("symlink")) != actual.get("symlink"):
            differences.append(f"{path} points somewhere else")
        elif hashes and "sha256" in expected and expected["sha256"] != actual["sha256"]:
            differences.append(f"{path} changed content (sha256)")
    if not differences:
        return None
    more = f" (and {len(differences) - 1} more)" if len(differences) > 1 else ""
    return f"the trash disagrees with its manifest: {differences[0]}{more}; restore it by hand"


def _stored_ids(trash: Path) -> list[str]:
    """Every trash id with a batch directory or a manifest, newest first."""
    ids: set[str] = set()
    for entry in os.scandir(trash):
        name = entry.name
        if name.endswith(MANIFEST_SUFFIX):
            name = name[: -len(MANIFEST_SUFFIX)]
        elif not entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
            continue
        if is_trash_id(name):
            ids.add(name)
    return sorted(ids, key=_id_order, reverse=True)


def list_batches(root: Path) -> list[dict[str, Any]]:
    """``GET /v1/config/trash``: every batch, newest first, a damaged one with its ``problem``."""
    trash = _trash_dir(root)
    if trash is None:
        return []
    rows: list[dict[str, Any]] = []
    for trash_id in _stored_ids(trash):
        stored = read_stored(trash, trash_id)
        row: dict[str, Any] = {"trash_id": trash_id, "trash": os.path.relpath(stored.directory, root)}
        if stored.readable:
            row |= {
                "moved_at": stored.created,
                "path": stored.rel,
                "kind": stored.kind,
                "files": stored.files,
                "bytes": stored.bytes,
                "loaded": stored.loaded,
                "validated": stored.validated,
            }
            try:
                row["occupied"] = os.path.lexists(restore_target(root, stored.rel))
            except RefusedError as exc:
                stored.problem = f"its manifest names a path a restore may not write ({exc.reason})"
            else:
                stored.problem = _disagreement(stored, root, hashes=False)
        if stored.problem is not None:
            row["problem"] = stored.problem
        rows.append(row)
    return rows


@dataclass
class RestorePlan:
    """A restore every check has passed: what moves from where to where, and what is created for it."""

    stored: Stored
    source: Path  # in the batch
    target: Path  # the original path
    recreate: list[Path]  # missing ancestors of the target, outermost first

    @property
    def restored(self) -> list[str]:
        return [row["path"] for row in self.stored.entries]


def _missing_ancestors(root: Path, rel: str, target: Path) -> list[Path]:
    """The target's ancestors that do not exist, outermost first; RefusedError for one that is not a directory."""
    missing: list[Path] = []
    for ancestor in reversed(target.parents):
        if ancestor == root or root not in ancestor.parents:
            continue
        if missing or not os.path.lexists(ancestor):
            missing.append(ancestor)
        elif os.path.islink(ancestor) or not os.path.isdir(ancestor):
            raise RefusedError(
                f"{os.path.relpath(ancestor, root)} is not a directory now; {rel} cannot go back into it"
            )
    return missing


def plan_restore(root: Path, trash_id: str) -> RestorePlan:
    """Every check ``POST /v1/config/trash/restore`` makes, dry run and apply alike; RefusedError if any fails.

    The bytes are compared last, sha256 included, because that is the one check
    that reads every file.
    """
    trash = _trash_dir(root)
    directory = _batch_dir(trash or trash_root(root), trash_id)
    stored = Stored(trash_id=trash_id, directory=directory)
    if trash is None or not (os.path.lexists(directory) or os.path.lexists(stored.manifest)):
        if trash is not None and os.path.lexists(stored.record):
            raise RefusedError(f"{trash_id} was restored already ({os.path.relpath(stored.record, root)})")
        raise RefusedError(f"no trash batch {trash_id}", status=404)
    stored = read_stored(trash, trash_id)
    if stored.problem is not None:
        raise RefusedError(f"{trash_id} cannot be restored: {stored.problem}")
    target = restore_target(root, stored.rel)
    for row in stored.entries:
        if row["path"] != stored.rel and (reason := refusal_reason(row["path"])):
            raise RefusedError(f"{trash_id} holds a path a removal refuses: {reason}")
    if os.path.lexists(target):
        raise RefusedError(
            f"{stored.rel} exists again; a restore never overwrites. Move it away first, or keep it and leave "
            f"{trash_id} in the trash"
        )
    recreate = _missing_ancestors(root, stored.rel, target)
    if recreate:
        missing = {os.path.relpath(path, root) for path in recreate}
        for other in _stored_ids(trash):
            held = read_stored(trash, other) if other != trash_id else None
            if held is not None and held.readable and held.rel in missing:
                raise RefusedError(
                    f"{held.rel}, which {stored.rel} goes back into, is in the trash as {other}; restore {other} first"
                )
    if problem := _disagreement(stored, root, hashes=True):
        raise RefusedError(f"{trash_id} cannot be restored: {problem}")
    return RestorePlan(stored=stored, source=stored.source, target=target, recreate=recreate)


def _remove_created(created: list[Path]) -> None:
    """Take away the directories a refused restore created, innermost first; ``rmdir`` only, so empty only."""
    for directory in reversed(created):
        try:
            os.rmdir(directory)
        except OSError:
            return


def put_back(plan: RestorePlan) -> list[Path]:
    """Create the missing parents and move the path back with one ``os.rename``; on any failure, refuse.

    Returns the directories it created. ``lexists`` is asked again right before
    the rename, since the checks ran before a ``check_config`` that may have
    taken seconds: POSIX ``rename`` would replace a file there silently.
    Nothing has changed when this raises.
    """
    rel = plan.stored.rel
    created: list[Path] = []
    try:
        for directory in plan.recreate:
            os.mkdir(directory)
            created.append(directory)
        if os.path.lexists(plan.target):
            raise RefusedError(f"{rel} exists again; a restore never overwrites; nothing restored")
        os.rename(plan.source, plan.target)
    except RefusedError:
        _remove_created(created)
        raise
    except OSError as exc:
        _remove_created(created)
        name = errno.errorcode.get(exc.errno or 0, "OSError")
        raise RefusedError(f"{rel} could not be moved back: {name}: {exc.strerror}; nothing restored") from exc
    return created


def take_back(plan: RestorePlan, created: list[Path]) -> None:
    """Undo :func:`put_back`: the path goes back into its batch, the created parents away. Raises OSError."""
    if os.path.lexists(plan.source):
        raise OSError(errno.EEXIST, f"{plan.source} exists in the batch again")
    os.rename(plan.target, plan.source)
    _remove_created(created)


def close_restore(plan: RestorePlan) -> Path:
    """After a restore: the empty batch scaffolding away (``rmdir``), the manifest renamed to the record.

    Never an unlink (C-18): the manifest becomes ``<trash_id>.restored.json``,
    which no batch id is minted over (:func:`_claim_batch`). Returns the record.
    """
    _prune_empty(plan.source.parent, plan.stored.directory)
    record = plan.stored.record
    if os.path.lexists(record):
        raise OSError(errno.EEXIST, f"{record} exists")
    os.rename(plan.stored.manifest, record)
    return record


# ---------------------------------------------------------------------------
# Emptying the trash (D-12): the one place C-18 lets anything be unlinked
# ---------------------------------------------------------------------------


@dataclass
class EmptyItem:
    """One batch or record the empty removes: its top-level paths in the trash and its answer row."""

    trash_id: str
    age_seconds: int
    paths: list[Path]  # the batch directory and/or its manifest; or the record
    files: int  # every file and symlink these paths hold, the manifest or record included
    bytes: int
    row: dict[str, Any]


@dataclass
class EmptyPlan:
    """What ``POST /v1/config/trash/empty`` removes, every check passed, oldest first."""

    trash: Path | None
    device: int
    batches: list[EmptyItem] = field(default_factory=list)
    records: list[EmptyItem] = field(default_factory=list)
    kept: int = 0

    @property
    def files(self) -> int:
        return sum(item.files for item in [*self.batches, *self.records])

    @property
    def bytes(self) -> int:
        return sum(item.bytes for item in [*self.batches, *self.records])


class EmptyFailedError(Exception):
    """The empty stopped halfway: ``done`` were removed, ``failed`` was not (or only partly)."""

    def __init__(self, done: list[str], failed: str, cause: OSError) -> None:
        super().__init__(failed)
        self.done = done
        self.failed = failed
        name = errno.errorcode.get(cause.errno or 0, "OSError")
        self.reason = f"{name}: {cause.strerror}" if cause.strerror else name


def _below(trash: Path, path: str) -> Path:
    """``path``, proven to be strictly inside the resolved trash by its normalized text (never by following it)."""
    normal = os.path.normpath(path)
    if not normal.startswith(str(trash) + os.sep):
        raise RefusedError(f"{path} is not inside {BACKUP_DIRNAME}/{TRASH_DIRNAME}")
    return Path(normal)


def _measure(trash: Path, top: Path, device: int) -> tuple[int, int]:
    """Files and symlinks under ``top`` (itself included) and their sizes, by ``lstat``; links never followed.

    A directory on another device is a mount inside the trash that no removal
    made: refused, so the empty never reaches into another filesystem.
    """
    files = size = 0
    stack = [top]
    while stack:
        current = stack.pop()
        info = os.lstat(current)
        if stat.S_ISDIR(info.st_mode):
            if info.st_dev != device:
                raise RefusedError(
                    f"{os.path.relpath(current, trash.parent.parent)} is another filesystem mounted inside the "
                    "trash; nothing is removed"
                )
            with os.scandir(current) as entries:
                stack.extend(_below(trash, os.path.join(current, entry.name)) for entry in entries)
        else:
            files += 1
            size += info.st_size
    return files, size


def _age(created: str | None, fallback: Path, now: datetime) -> int:
    """Whole seconds since ``created`` (ISO 8601), or since ``fallback``'s own mtime when it is not one; never < 0."""
    moment: float | None = None
    if created:
        try:
            parsed = datetime.fromisoformat(created)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            moment = parsed.timestamp()
    if moment is None:
        moment = os.lstat(fallback).st_mtime
    return max(0, int(now.timestamp() - moment))


def _record_created(path: Path) -> str | None:
    """A restored record's ``created`` (the removal's), or None when the record cannot be read as one."""
    try:
        with open(path, encoding="utf-8") as stream:
            doc = json.load(stream)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    created = doc.get("created") if isinstance(doc, dict) else None
    return created if isinstance(created, str) else None


def plan_empty(root: Path, older_than_seconds: int, *, now: datetime | None = None) -> EmptyPlan:
    """Every batch and record at least ``older_than_seconds`` old, measured; RefusedError for a mount inside.

    A batch is aged by its manifest's ``created``; one whose manifest cannot be
    read or trusted by its directory's own mtime (the manifest file's when there
    is no directory), so a batch nobody can restore can still be emptied. A
    record goes by its ``created`` (the removal's), else its own mtime. A name
    that is not a trash id is never selected.
    """
    moment = now or datetime.now(UTC)
    trash = _trash_dir(root)
    if trash is None:
        return EmptyPlan(trash=None, device=0)
    found = EmptyPlan(trash=trash, device=os.lstat(trash).st_dev)
    for trash_id in _stored_ids(trash):
        stored = read_stored(trash, trash_id)
        paths = [_below(trash, str(p)) for p in (stored.directory, stored.manifest) if os.path.lexists(p)]
        age = _age(stored.created if stored.readable else None, paths[0], moment)
        if age < older_than_seconds:
            found.kept += 1
            continue
        files = size = batch_files = 0
        for path in paths:
            count, measured = _measure(trash, path, found.device)
            files += count
            size += measured
            if path == stored.directory:
                batch_files = count
        row: dict[str, Any] = {
            "trash_id": trash_id,
            "trash": os.path.relpath(stored.directory, root),
            "age_seconds": age,
            "files": batch_files,
            "bytes": size,
        }
        if stored.readable:
            row |= {"path": stored.rel, "moved_at": stored.created}
        else:
            row["problem"] = stored.problem
        found.batches.append(EmptyItem(trash_id, age, paths, files, size, row))
    with os.scandir(trash) as entries:
        names = sorted(entry.name for entry in entries)
    for name in names:
        trash_id = name[: -len(RESTORED_SUFFIX)]
        if not name.endswith(RESTORED_SUFFIX) or not is_trash_id(trash_id):
            continue
        record = _below(trash, os.path.join(trash, name))
        if not stat.S_ISREG(os.lstat(record).st_mode):
            continue
        age = _age(_record_created(record), record, moment)
        if age < older_than_seconds:
            found.kept += 1
            continue
        size = os.lstat(record).st_size
        row = {"trash_id": trash_id, "record": os.path.relpath(record, root), "age_seconds": age, "bytes": size}
        found.records.append(EmptyItem(trash_id, age, [record], 1, size, row))
    found.batches.sort(key=lambda item: (-item.age_seconds, _id_order(item.trash_id)))
    found.records.sort(key=lambda item: (-item.age_seconds, _id_order(item.trash_id)))
    return found


def _remove(trash: Path, top: Path, device: int) -> None:
    """Delete ``top`` and everything under it, bottom-up, by ``lstat``: a symlink is unlinked, never followed.

    Only names joined below the resolved trash are touched (:func:`_below`), a
    directory is entered only on the trash's own device, and ``rmdir`` runs only
    after a directory's entries are gone.
    """
    stack: list[tuple[Path, bool]] = [(top, False)]
    while stack:
        current, emptied = stack.pop()
        info = os.lstat(current)
        if not stat.S_ISDIR(info.st_mode):
            os.unlink(current)
            continue
        if emptied:
            os.rmdir(current)
            continue
        if info.st_dev != device:
            raise OSError(errno.EXDEV, "another filesystem is mounted here", str(current))
        stack.append((current, True))
        with os.scandir(current) as entries:
            stack.extend((_below(trash, os.path.join(current, entry.name)), False) for entry in entries)


def empty(found: EmptyPlan) -> None:
    """Remove what :func:`plan_empty` selected; on an ``OSError``, :class:`EmptyFailedError` names what went.

    A batch's directory goes before its manifest, so a batch interrupted halfway
    is still listed (as a damaged batch) and can be emptied again.
    """
    if found.trash is None:
        return
    done: list[str] = []
    for item in [*found.batches, *found.records]:
        try:
            for path in item.paths:
                _remove(found.trash, path, found.device)
        except OSError as exc:
            raise EmptyFailedError(done, item.trash_id, exc) from exc
        done.append(item.trash_id)
