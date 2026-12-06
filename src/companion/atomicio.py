"""Every file write this service makes: whole or not at all (C-22).

A config file written in place is truncated first and filled after, so any
failure in between (ENOSPC, EIO, the watchdog killing the add-on) leaves Home
Assistant a half file: ``DELETE /v1/config/automation`` under a simulated
ENOSPC once left ``automations.yaml`` at 10 of its 709 bytes (#187).
:func:`atomic_write` writes a temp file beside the target, fsyncs it and
renames it over the target, so the target holds either its old bytes or the
new ones, never a mix.

It returns the sha256 of what it wrote. A rollback compares that with the file
before restoring a backup (:func:`companion.guarded.rollback`): the companion's
write lock (:mod:`companion.writelock`) keeps its own writers apart, but Home
Assistant's UI writes ``automations.yaml`` too, and a restore over a file that
changed after this write would erase that write (D-21).

``tests/test_write_safety.py`` scans the source tree and fails on any other way
of writing a file, so a new write path cannot bypass this one.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import secrets
from pathlib import Path

# The temp file's suffix. Not ``.yaml``: an ``!include_dir_*`` loads every
# ``*.yaml`` in its tree, and the name starts with a dot, which every
# directory include skips, so Home Assistant never reads a half-made file.
TEMP_SUFFIX = ".hactl-tmp"

# The mode of a file that did not exist: what ``open(path, "w")`` gave under
# the add-on's umask (022).
NEW_FILE_MODE = 0o644


class RollbackRefusedError(Exception):
    """An undo found the file changed after the write it undoes, and left it alone (D-21).

    ``reason`` is the caller-facing sentence; responses are built from it, never
    from ``str(exc)`` (CodeQL py/stack-trace-exposure).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def os_reason(exc: OSError) -> str:
    """An OSError as ``ENOSPC: No space left on device``: its code and text, not its repr."""
    name = errno.errorcode.get(exc.errno or 0, "OSError")
    return f"{name}: {exc.strerror}" if exc.strerror else name


def digest(data: bytes) -> str:
    """The sha256 of ``data``, hex."""
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str | None:
    """The sha256 of the file at ``path``, or None when nothing is there (or it cannot be read)."""
    try:
        with open(path, "rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return None


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte of ``data`` to ``fd``, then flush it to the disk."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]
    os.fsync(fd)


def _sync_dir(directory: Path) -> None:
    """Make the rename itself durable; a filesystem that cannot fsync a directory is left as it is."""
    with contextlib.suppress(OSError):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_write(target: Path, data: str | bytes, *, mode: int | None = None) -> str:
    """Replace ``target`` with ``data`` whole or not at all; the sha256 of what was written.

    ``data`` as ``str`` is written as UTF-8 with no newline translation (the
    text is the file, byte for byte). A temp file in the target's directory is
    written, flushed and fsynced, given the target's mode (``mode`` when given,
    0644 for a new file) and owner, and renamed over the target with
    ``os.replace``. On any failure the temp file is removed and the error
    raised; the target was never opened for writing, so it is unchanged.

    ``target`` must be the resolved path (every caller confines it first): a
    symlink is refused rather than replaced by a regular file.
    """
    payload = data.encode("utf-8") if isinstance(data, str) else data
    if target.is_symlink():
        raise OSError(errno.ELOOP, f"{target.name} is a symlink; a write takes the resolved path")
    try:
        current = os.stat(target)
    except FileNotFoundError:
        current = None
    wanted = mode if mode is not None else (current.st_mode & 0o7777 if current is not None else NEW_FILE_MODE)

    temp = target.with_name(f".{target.name}.{secrets.token_hex(4)}{TEMP_SUFFIX}")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            if current is not None and (current.st_uid, current.st_gid) != (os.getuid(), os.getgid()):
                with contextlib.suppress(OSError):
                    os.fchown(fd, current.st_uid, current.st_gid)
            os.fchmod(fd, wanted)
            _write_all(fd, payload)
        finally:
            os.close(fd)
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    _sync_dir(target.parent)
    return digest(payload)


__all__ = [
    "NEW_FILE_MODE",
    "TEMP_SUFFIX",
    "RollbackRefusedError",
    "atomic_write",
    "digest",
    "file_digest",
    "os_reason",
]
