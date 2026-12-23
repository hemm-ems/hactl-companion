"""Timestamped file backups with bounded retention.

Every applied write drops a ``<name>.bak.<ts>`` into a hidden ``.hactl_backups``
subfolder next to the file, rather than beside the file itself — a frequently
edited config root would otherwise fill up with ``.bak`` clutter. Without a cap
these accumulate forever; :func:`make_backup` prunes to the newest ``MAX_BACKUPS``
per file so a frequently-written config can't fill the volume.
"""

from __future__ import annotations

import contextlib
import glob
import re
import stat
from datetime import UTC, datetime
from pathlib import Path

from companion import atomicio
from companion.pathguard import confine

# How many timestamped backups to retain per file.
MAX_BACKUPS = 10

# Hidden subfolder (next to the backed-up file) that holds its timestamped
# copies. The leading dot keeps HA's config loader and the config tree walker
# in ``routes/config.py`` from descending into it, and keeps the backups out of
# an operator's ``ls`` of the config root.
BACKUP_DIRNAME = ".hactl_backups"


def backup_dir(path: str | Path) -> Path:
    """Directory that holds ``path``'s timestamped backups."""
    return Path(path).parent / BACKUP_DIRNAME


def make_backup(path: str | Path, *, base: str | Path, keep: int = MAX_BACKUPS) -> str | None:
    """Back up ``path`` into ``.hactl_backups/<name>.bak.<ts>`` and prune old backups.

    Returns the backup filename (not its path), or ``None`` if ``path`` does not
    exist yet (a brand-new file has nothing to back up). Reconstruct the full
    path with :func:`backup_dir` when you need it (e.g. for rollback).

    ``path`` is confined to ``base`` here as well as by every caller: this is
    where the copy and the prune touch the disk, so this is where the guard has
    to be visible.
    """
    path = confine(base, path)
    if not path.is_file():
        return None
    dest_dir = backup_dir(path)
    dest_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    backup_name = _free_name(dest_dir, f"{path.name}.bak.{timestamp}")
    # Whole or not at all (C-22): a half backup would be what a rollback restores.
    atomicio.atomic_write(dest_dir / backup_name, path.read_bytes(), mode=stat.S_IMODE(path.stat().st_mode))
    _prune_backups(path, keep=keep)
    return backup_name


def _free_name(directory: Path, name: str) -> str:
    """``name``, or ``name-02``, ``-03``… when there are backups of the same second: none replaces another.

    It counts on from the highest suffix there, not into a gap the prune left,
    and the suffix sorts after the bare name, so name order stays age order.
    """
    suffixes = [p.name[len(name) :] for p in directory.glob(f"{glob.escape(name)}*")]
    taken = [int(s[1:]) if s else 1 for s in suffixes if re.fullmatch(r"(-\d+)?", s)]
    return f"{name}-{max(taken) + 1:02d}" if taken else name


def list_backups(path: str | Path, *, base: str | Path) -> list[tuple[str, int]]:
    """``(name, bytes)`` of every backup of ``path``, newest first."""
    path = confine(base, path)
    pattern = re.compile(re.escape(path.name) + r"\.bak\.\d{8}T\d{6}(-\d+)?")
    directory = backup_dir(path)
    if not directory.is_dir():
        return []
    found = [p for p in directory.iterdir() if pattern.fullmatch(p.name) and p.is_file() and not p.is_symlink()]
    return [(p.name, p.stat().st_size) for p in sorted(found, reverse=True)]


def _prune_backups(path: Path, *, keep: int) -> None:
    """Delete all but the newest ``keep`` backups of ``path`` (no-op if keep <= 0 keeps all)."""
    if keep <= 0:
        return
    # Timestamp format sorts lexicographically == chronologically; oldest first.
    # The name is escaped: a file literally called `*.yaml` would otherwise
    # match — and prune — every other file's backups.
    backups = sorted(backup_dir(path).glob(f"{glob.escape(path.name)}.bak.*"))
    for stale in backups[:-keep]:
        with contextlib.suppress(OSError):
            stale.unlink()
