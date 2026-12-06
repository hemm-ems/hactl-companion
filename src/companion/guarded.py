"""A config change Home Assistant validates: ``check_config`` before and after it, the undo when it broke something.

The rule is C-6 with D-7's verdict and D-9's comparison. It lived in
``routes/config.py`` while that module's routes were the only ones to use it;
``DELETE /v1/config/helper`` removes an entry from ``configuration.yaml`` or a
package through the same block removal as ``DELETE /v1/config/block`` (D-14),
and one copy of the guard is the only way the two stay the same guard.
``routes/config.py`` keeps its private names for these.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

from aiohttp import web

from companion import atomicio, blockrm, core_api
from companion.atomicio import RollbackRefusedError
from companion.backups import BACKUP_DIRNAME, backup_dir, make_backup


async def config_report() -> core_api.ConfigReport | str | bool:
    """``check_config`` with its warnings: the report, False when no validator exists, or why it could not run.

    False is a deployment without a validator (SUPERVISOR_TOKEN unset, a dev
    stack), where a change is kept unvalidated; a string is a validator that
    should exist and could not answer, which never un-gates a change.
    """
    if not os.environ.get("SUPERVISOR_TOKEN"):
        return False
    try:
        return await core_api.check_config_report()
    except core_api.CoreAPIUnavailableError as exc:
        return exc.reason


async def report_before(nothing_changed: str) -> core_api.ConfigReport | None:
    """``check_config`` before a change: the report, None without a validator, 503 when it cannot run.

    ``nothing_changed`` ends the 503's text ("Nothing was written.").
    """
    before = await config_report()
    if isinstance(before, str):
        raise web.HTTPServiceUnavailable(text=f"Config validation could not run: {before}. {nothing_changed}")
    return before if isinstance(before, core_api.ConfigReport) else None


async def validate_change(before: core_api.ConfigReport | None, *, change: str, undo: Callable[[], str]) -> bool:
    """Every write C-6 validates, judged one way: ``check_config`` after the change, compared with ``before``.

    The rule is D-7's, with D-9's comparison: an error or warning line the
    change added (:meth:`core_api.ConfigReport.added_since`) undoes it (400,
    naming the lines), and so does a check that cannot run now (503). A line
    already there in ``before`` never blocks, so a change that repairs part of
    a broken config is kept. ``undo`` reverts the change and returns the
    sentence saying so. Returns ``validated``: False when ``before`` is None
    (no validator, or a change that is not validated), True otherwise.
    """
    if before is None:
        return False
    after = await config_report()
    if not isinstance(after, core_api.ConfigReport):
        problem = f"Config validation could not run: {after or 'no validator'}"
        raise web.HTTPServiceUnavailable(text=f"{problem}. {_undo_or_refuse(undo, problem)}")
    added = after.added_since(before)
    if added:
        problem = f"Config validation failed: {change} adds: {'; '.join(added)}"
        raise web.HTTPBadRequest(text=f"{problem}. {_undo_or_refuse(undo, problem)}")
    return True


def _undo_or_refuse(undo: Callable[[], str], problem: str) -> str:
    """Run ``undo``; when it finds the file changed by another writer, the answer is 409 with ``problem`` (D-21)."""
    try:
        return undo()
    except RollbackRefusedError as exc:
        raise web.HTTPConflict(text=f"{problem}. {exc.reason}") from exc
    except OSError as exc:
        raise web.HTTPInternalServerError(
            text=f"{problem}. Undoing it failed too ({atomicio.os_reason(exc)}); the file keeps this write, and "
            f"its content before it is in {BACKUP_DIRNAME}/ beside it."
        ) from exc


def rollback(target: Path, backup_path: Path | None, existed: bool, *, written: str) -> None:
    """Undo a just-written file: restore the backup, or remove a brand-new file (C-22, D-21).

    ``written`` is the sha256 :func:`atomicio.atomic_write` returned for the
    write being undone. The companion's write lock keeps its own writers out
    of the window, but Home Assistant's UI writes these files too: when the
    file no longer has that hash, somebody else wrote it after this write, and
    restoring the backup over it would erase their write. The undo then
    refuses (:class:`RollbackRefusedError`), naming the backup.
    """
    if atomicio.file_digest(target) != written:
        if existed and backup_path is not None:
            kept = f"the content before this write is {BACKUP_DIRNAME}/{backup_path.name} beside it"
            msg = f"{target.name} changed after this write; the backup was not restored over it, and {kept}."
        else:
            msg = f"{target.name} changed after this write, which created it; it was not removed."
        raise RollbackRefusedError(msg)
    if existed and backup_path is not None and backup_path.is_file():
        atomicio.atomic_write(target, backup_path.read_bytes())
    elif not existed:
        target.unlink(missing_ok=True)


# Kept under its old name for the routes that import it from here.
os_reason = atomicio.os_reason


async def apply_block(plan: blockrm.BlockPlan, base: str) -> tuple[bool, str]:
    """Write a planned block removal under the guard; ``(validated, backup name)`` (D-11).

    In order: ``check_config`` before (when Home Assistant loads the file; one
    that cannot run writes nothing), the file re-read and refused (409) if it
    changed since the plan was proven against it, the backup (C-5), the cut,
    and ``check_config`` after, which restores the backup byte for byte when
    the cut added an error or warning line or the check cannot run.
    """
    before = await report_before("Nothing was written.") if plan.loaded else None

    # The plan was proven against the text it read; a file changed since is planned again by the caller.
    if not await asyncio.to_thread(blockrm.unchanged, plan):
        raise web.HTTPConflict(text=f"{plan.rel} changed since it was read; nothing was written. Ask again.")
    target = plan.target
    try:
        backup_name = make_backup(target, base=base)
    except OSError as exc:
        raise web.HTTPInternalServerError(
            text=f"{plan.rel} could not be backed up ({os_reason(exc)}); nothing was written"
        ) from exc
    backup_path = backup_dir(target) / backup_name if backup_name is not None else None
    if backup_name is None or backup_path is None:
        raise web.HTTPInternalServerError(text=f"{plan.rel} could not be backed up; nothing was written")
    try:
        written = await asyncio.to_thread(blockrm.write, plan)
    except OSError as exc:
        # The write is whole or not at all (C-22): the file was never touched.
        raise web.HTTPInternalServerError(
            text=f"{plan.rel} could not be written ({os_reason(exc)}); the file is unchanged"
        ) from exc

    def undo() -> str:
        rollback(target, backup_path, True, written=written)
        return "Backup restored."

    validated = await validate_change(before, change=f"removing {plan.key} from {plan.rel}", undo=undo)
    return validated, backup_name
