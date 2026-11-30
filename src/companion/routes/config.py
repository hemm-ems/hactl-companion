"""YAML config read/write endpoints."""

from __future__ import annotations

import asyncio
import difflib
import errno
import logging
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web

from companion import blockrm, core_api, trash
from companion.backups import backup_dir, make_backup
from companion.loadgraph import GraphUnreadableError, load_graph
from companion.params import parse_bool_param
from companion.pathguard import confine, confine_leaf, is_denied, is_denied_path
from companion.yaml_resolver import CircularIncludeError, ConfigYamlError, YamlResolver, round_trip_yaml

logger = logging.getLogger(__name__)

yaml = round_trip_yaml()
yaml.preserve_quotes = True


@dataclass
class RouteDef:
    method: str
    path: str
    handler: object


def _resolve_config_path(base: str, relative: str) -> Path:
    """Resolve and validate a config path, preventing traversal attacks.

    Through :func:`pathguard.confine`, whose shape CodeQL recognises: every route
    here touches the disk with the path returned from this function.
    """
    if not relative:
        raise web.HTTPBadRequest(text="Missing path parameter")

    base_path = Path(base).resolve()
    try:
        target = confine(base_path, relative)
    except ValueError:
        raise web.HTTPBadRequest(text="Path traversal is not allowed") from None

    if is_denied_path(target, base_path):
        raise web.HTTPForbidden(text=f"Access to {relative} is denied")

    return target


async def get_config_files(request: web.Request) -> web.Response:
    """GET /v1/config/files — list all YAML files in /config."""
    base = request.app["config_base_path"]
    base_path = Path(base)

    if not base_path.is_dir():
        raise web.HTTPNotFound(text="Config directory not found")

    files: list[str] = []
    for root, dirs, filenames in os.walk(base_path, followlinks=True):
        # Skip hidden/internal directories
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in sorted(filenames):
            if fname.endswith((".yaml", ".yml")) and not is_denied(fname):
                rel = os.path.relpath(os.path.join(root, fname), base_path)
                files.append(rel.replace("\\", "/"))

    return web.json_response({"files": sorted(files)})


async def get_config_file(request: web.Request) -> web.Response:
    """GET /v1/config/file?path=...&resolve=true|false — read a whole YAML file."""
    base = request.app["config_base_path"]
    rel_path = request.query.get("path", "")
    resolve = parse_bool_param(request, "resolve", default=True)
    target = _resolve_config_path(base, rel_path)

    if not target.is_file():
        raise web.HTTPNotFound(text=f"File not found: {rel_path}")

    if resolve:
        resolver = YamlResolver(base)
        try:
            data = resolver.load(rel_path, resolve=True)
            content = target.read_text(encoding="utf-8") if data is None else resolver.dump_to_string(data)
        except (PermissionError, ValueError) as exc:
            raise web.HTTPForbidden(text=str(exc)) from exc
        except FileNotFoundError as exc:
            raise web.HTTPNotFound(text=str(exc)) from exc
        except ConfigYamlError as exc:
            # 422, not a bare 500 (hactl-companion #166, D-13): the request is fine, the file cannot be
            # rendered resolved. The answer is composed here from the error's fields (file, ruamel's
            # problem, line and column), never from str() of an exception, which CodeQL treats as
            # stack-trace exposure and which, for ruamel's own error, quotes the source line.
            logger.warning("GET /v1/config/file %s: YAML error", rel_path, exc_info=exc)
            where = f" (line {exc.line}, column {exc.column})" if exc.line is not None else ""
            raise web.HTTPUnprocessableEntity(text=f"{exc.location}: {exc.problem}{where}") from exc
        except CircularIncludeError as exc:
            logger.warning("GET /v1/config/file %s: circular include", rel_path, exc_info=exc)
            raise web.HTTPUnprocessableEntity(
                text=f"Circular include detected: {exc.location} is included again through its own includes"
            ) from exc
    else:
        content = target.read_text(encoding="utf-8")

    return web.json_response({"path": rel_path, "content": content})


async def get_config_block(request: web.Request) -> web.Response:
    """GET /v1/config/block?path=...&id=... — read a specific block from a YAML file."""
    base = request.app["config_base_path"]
    rel_path = request.query.get("path", "")
    block_id = request.query.get("id", "")

    if not block_id:
        raise web.HTTPBadRequest(text="Missing id parameter")

    target = _resolve_config_path(base, rel_path)

    if not target.is_file():
        raise web.HTTPNotFound(text=f"File not found: {rel_path}")

    with open(target, encoding="utf-8") as f:
        data = yaml.load(f)

    if data is None:
        raise web.HTTPNotFound(text=f"Block not found: {block_id}")

    # Search for block by id or alias in list-type configs. This scan runs
    # BEFORE the index fallback below on purpose: HA's UI mints purely
    # numeric automation ids (millisecond timestamps), so a bare number must
    # keep resolving as the id it always was — a printed id that stopped
    # resolving would be the H-17 failure. Index addressing loses that tie;
    # the bracketed form (`[3]`) never collides with an id.
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                item_id = item.get("id") or item.get("alias")
                if item_id == block_id:
                    from io import StringIO

                    stream = StringIO()
                    yaml.dump(item, stream)
                    return web.json_response({"path": rel_path, "id": block_id, "content": stream.getvalue()})

    # A list-rooted file is also addressable by position, bare (`3`) or
    # bracketed (`[3]`) — the exact prefix `ref scan` prints in its paths, so
    # a printed address pastes back (hemm-ems/hactl#107 / hactl D-13). For
    # template.yaml this is the FIRST working address: its blocks carry
    # neither id nor alias. Deliberately the only new scheme — nested
    # unique_ids stay `tpl cat`'s job, not a fourth addressing form here.
    index_match = re.fullmatch(r"\[?(\d+)\]?", block_id)
    if index_match and isinstance(data, list):
        index = int(index_match.group(1))
        if index >= len(data):
            raise web.HTTPNotFound(
                text=(
                    f"Block not found: {block_id} (index out of range; "
                    f"{rel_path} has {len(data)} blocks, 0..{len(data) - 1})"
                )
            )
        from io import StringIO

        stream = StringIO()
        yaml.dump(data[index], stream)
        return web.json_response({"path": rel_path, "id": block_id, "content": stream.getvalue()})

    # Search in dict-type configs
    if isinstance(data, dict) and block_id in data:
        from io import StringIO

        stream = StringIO()
        yaml.dump({block_id: data[block_id]}, stream)
        return web.json_response({"path": rel_path, "id": block_id, "content": stream.getvalue()})

    raise web.HTTPNotFound(text=f"Block not found: {block_id}")


async def put_config_file(request: web.Request) -> web.Response:
    """PUT /v1/config/file?path=...&dry_run=true|false — write a YAML config file."""
    base = request.app["config_base_path"]
    rel_path = request.query.get("path", "")
    dry_run = parse_bool_param(request, "dry_run", default=True)

    target = _resolve_config_path(base, rel_path)
    new_content = await request.text()

    if not new_content.strip():
        raise web.HTTPBadRequest(text="Request body must not be empty")

    # Validate that the content is valid YAML
    try:
        from io import StringIO

        yaml.load(StringIO(new_content))
    except Exception as exc:
        raise web.HTTPBadRequest(text=f"Invalid YAML: {exc}") from exc

    # Read existing content for diff
    old_content = ""
    if target.is_file():
        old_content = target.read_text(encoding="utf-8")

    if dry_run:
        diff = difflib.unified_diff(
            old_content.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
        )
        diff_text = "".join(diff)
        return web.json_response({"status": "dry_run", "diff": diff_text})

    # Checked before the write too (C-6, D-9): HA reports an integration's broken config as a warning under
    # "valid" (observed, HA 2026.11.2), so only a before/after comparison sees what this write broke, and a
    # problem that was already there must not block the write that repairs it. A check that cannot run here
    # writes nothing.
    before = await _report_before("Nothing was written.")

    # Back up the existing file (a brand-new file has nothing to back up — this
    # distinction drives the rollback path below).
    backup_name = make_backup(target, base=base)
    existed = backup_name is not None
    backup_path = backup_dir(target) / backup_name if backup_name is not None else None

    # Write new content
    target.write_text(new_content, encoding="utf-8")

    def undo() -> str:
        _rollback(target, backup_path, existed)
        return _rollback_note(existed)

    # A check that cannot run after the write undoes it, as before #165: a slow or failing validator must
    # never silently un-gate the write.
    validated = await _validate_change(before, change=f"writing {rel_path}", undo=undo)

    response: dict[str, object] = {"status": "applied", "validated": validated}
    if backup_name is not None:
        response["backup"] = backup_name
    return web.json_response(response)


def _rollback(target: Path, backup_path: Path | None, existed: bool) -> None:
    """Undo a just-written file: restore the backup, or remove a brand-new file."""
    if existed and backup_path is not None and backup_path.is_file():
        shutil.copy2(backup_path, target)
    elif not existed:
        target.unlink(missing_ok=True)


def _rollback_note(existed: bool) -> str:
    return "Backup restored." if existed else "New file removed."


def _resolve_leaf(base: str, relative: str) -> tuple[Path, Path]:
    """``(config root, leaf)`` for a path to describe or move, the leaf never followed.

    :func:`_resolve_config_path` resolves the whole path, which for a move would
    check, and move, a symlink's target (``rm link.yaml`` taking
    ``configuration.yaml``). Here the parent is confined and the leaf is
    ``lstat``-ed as named (:func:`pathguard.confine_leaf`). The path guard
    applies as on every route (C-3): 403, before anything is read.
    """
    if not relative:
        raise web.HTTPBadRequest(text="Missing path parameter")
    root = Path(base).resolve()
    try:
        leaf = confine_leaf(root, relative)
    except ValueError:
        raise web.HTTPBadRequest(
            text=f"{relative!r} is not a path inside the config directory (and never the directory itself)"
        ) from None
    if is_denied_path(leaf, root):
        raise web.HTTPForbidden(text=f"Access to {relative} is denied")
    if not os.path.lexists(leaf):
        raise web.HTTPNotFound(text=f"Not found: {relative}")
    return root, leaf


def _survey_or_refuse(root: Path, leaf: Path) -> trash.Survey:
    try:
        return trash.survey(root, leaf)
    except trash.RefusedError as exc:
        raise web.HTTPConflict(text=exc.reason) from exc


async def get_config_tree(request: web.Request) -> web.Response:
    """GET /v1/config/tree?path=... — describe one path: entries, bytes, the first 20 paths."""
    root, leaf = _resolve_leaf(request.app["config_base_path"], request.query.get("path", ""))
    found = await asyncio.to_thread(_survey_or_refuse, root, leaf)
    return web.json_response(
        {
            "path": found.rel,
            "kind": found.kind,
            "files": found.files,
            "bytes": found.bytes,
            "paths": found.sample(),
            "truncated": found.files > len(found.sample()),
            "over_cap": found.over_cap,
        }
    )


def _plan_removal(root: Path, leaf: Path) -> tuple[trash.Survey, bool]:
    """Every check a removal makes, in the dry run and the apply alike: the survey and ``loaded``.

    Raises the HTTP refusal; returns only for a path that may be moved.
    """
    found = _survey_or_refuse(root, leaf)
    try:
        trash.check_movable(found)
        trash.check_same_filesystem(root, leaf)
    except trash.RefusedError as exc:
        raise _refusal(exc) from exc
    try:
        graph = load_graph(root)
    except GraphUnreadableError as exc:
        raise web.HTTPConflict(text=exc.reason) from exc
    hit = graph.plain_under(str(leaf))
    if hit is not None:
        target, includer = hit
        named = os.path.relpath(target, root)
        inside = "" if named == found.rel else f"{found.rel} holds {named}, which "
        subject = inside or f"{found.rel} "
        raise web.HTTPConflict(
            text=(
                f"{subject}is loaded by Home Assistant through a plain !include in {includer}; removing it "
                f"would make the config fail to load. Remove the !include first."
            )
        )
    return found, graph.loads_under(str(leaf))


def _refusal(exc: trash.RefusedError) -> web.HTTPException:
    if exc.status == 503:
        return web.HTTPServiceUnavailable(text=exc.reason)
    if exc.status == 404:
        return web.HTTPNotFound(text=exc.reason)
    if exc.status == 400:
        return web.HTTPBadRequest(text=exc.reason)
    return web.HTTPConflict(text=exc.reason)


async def delete_config_file(request: web.Request) -> web.Response:
    """DELETE /v1/config/file?path=...&dry_run=true|false — move a path into the trash (C-18)."""
    root, leaf = _resolve_leaf(request.app["config_base_path"], request.query.get("path", ""))
    dry_run = parse_bool_param(request, "dry_run", default=True)
    # The walk and the include graph read the disk; up to the cap, off the event loop.
    found, loaded = await asyncio.to_thread(_plan_removal, root, leaf)
    moved = sorted(entry.rel for entry in found.entries)
    answer: dict[str, object] = {
        "path": found.rel,
        "kind": found.kind,
        "files": found.files,
        "bytes": found.bytes,
        "moved": moved,
        "loaded": loaded,
        # Taken before the move, so the apply answers the same rows the dry run showed (D-15).
        "summary": trash.summarize(found),
    }
    if dry_run:
        return web.json_response({"status": "dry_run", **answer})

    # A loaded path is checked before the move too: HA reports an integration's broken config as a
    # warning under "valid" (observed, HA 2026.11.2), so only a before/after comparison can see what
    # the removal broke, and a problem that was already there must not block the cleanup.
    before = await _report_before("Nothing was moved.") if loaded else None

    try:
        batch = trash.move_to_trash(root, leaf)
    except trash.RefusedError as exc:
        raise _refusal(exc) from exc

    validated = await _validate_change(before, change=f"removing {found.rel}", undo=lambda: _move_back_note(batch))

    try:
        await asyncio.to_thread(trash.write_manifest, batch, root, kind=found.kind, loaded=loaded, validated=validated)
    except OSError as exc:
        rel = os.path.relpath(batch.directory, root)
        raise web.HTTPInternalServerError(
            text=f"{found.rel} was moved to {rel}, but its manifest could not be written ({_os_reason(exc)})"
        ) from exc
    return web.json_response(
        {
            "status": "moved",
            **answer,
            "validated": validated,
            "trash_id": batch.trash_id,
            "trash": os.path.relpath(batch.directory, root),
        }
    )


async def _config_report() -> core_api.ConfigReport | str | bool:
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


async def _report_before(nothing_changed: str) -> core_api.ConfigReport | None:
    """``check_config`` before a change: the report, None without a validator, 503 when it cannot run.

    ``nothing_changed`` ends the 503's text ("Nothing was written.").
    """
    before = await _config_report()
    if isinstance(before, str):
        raise web.HTTPServiceUnavailable(text=f"Config validation could not run: {before}. {nothing_changed}")
    return before if isinstance(before, core_api.ConfigReport) else None


async def _validate_change(before: core_api.ConfigReport | None, *, change: str, undo: Callable[[], str]) -> bool:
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
    after = await _config_report()
    if not isinstance(after, core_api.ConfigReport):
        note = undo()
        raise web.HTTPServiceUnavailable(text=f"Config validation could not run: {after or 'no validator'}. {note}")
    added = after.added_since(before)
    if added:
        note = undo()
        raise web.HTTPBadRequest(text=f"Config validation failed: {change} adds: {'; '.join(added)}. {note}")
    return True


def _os_reason(exc: OSError) -> str:
    """An OSError as ``ENOSPC: No space left on device``: its code and text, not its repr."""
    name = errno.errorcode.get(exc.errno or 0, "OSError")
    return f"{name}: {exc.strerror}" if exc.strerror else name


def _move_back_note(batch: trash.Batch) -> str:
    """Undo a validated move that failed; a move back that fails too is a 500 naming the batch."""
    try:
        trash.move_back(batch)
    except OSError as exc:
        raise web.HTTPInternalServerError(
            text=f"Config validation failed after the move, and moving it back failed too ({_os_reason(exc)}); "
            f"the path is in {batch.directory}"
        ) from exc
    return "Moved back; nothing is in the trash."


async def get_config_trash(request: web.Request) -> web.Response:
    """GET /v1/config/trash — every batch a removal left, newest first; a damaged one with its ``problem`` (D-8)."""
    root = Path(request.app["config_base_path"]).resolve()
    try:
        rows = await asyncio.to_thread(trash.list_batches, root)
    except trash.RefusedError as exc:
        raise _refusal(exc) from exc
    return web.json_response({"batches": rows})


def _plan_restore(root: Path, trash_id: str) -> tuple[trash.RestorePlan, bool]:
    """Every check a restore makes, in the dry run and the apply alike: the plan and whether it is validated.

    Validated when the removal was (the manifest says so) or when Home Assistant
    would load the path now (D-8): a config that started loading the path after
    it was removed must not get it back unchecked.
    """
    try:
        plan = trash.plan_restore(root, trash_id)
    except trash.RefusedError as exc:
        raise _refusal(exc) from exc
    try:
        graph = load_graph(root)
    except GraphUnreadableError as exc:
        raise web.HTTPConflict(text=exc.reason) from exc
    entries = [str(root / rel) for rel in plan.restored]
    return plan, plan.stored.validated or graph.would_load(str(plan.target), entries)


async def post_config_trash_restore(request: web.Request) -> web.Response:
    """POST /v1/config/trash/restore {trash_id, dry_run} — move a batch back where it came from (C-20)."""
    try:
        body = await request.json()
    except ValueError as exc:
        raise web.HTTPBadRequest(text="Request body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    trash_id = body.get("trash_id")
    if not isinstance(trash_id, str) or not trash.is_trash_id(trash_id):
        raise web.HTTPBadRequest(
            text="'trash_id' must be a trash id as GET /v1/config/trash lists it, e.g. 20261129T143012Z"
        )
    dry_run = body.get("dry_run", True)
    if not isinstance(dry_run, bool):
        raise web.HTTPBadRequest(text="'dry_run' must be a JSON boolean")

    root = Path(request.app["config_base_path"]).resolve()
    # The sha256 comparison reads every file in the batch; up to the cap, off the event loop.
    plan, loaded = await asyncio.to_thread(_plan_restore, root, trash_id)
    stored = plan.stored
    answer: dict[str, object] = {
        "trash_id": trash_id,
        "trash": os.path.relpath(stored.directory, root),
        "path": stored.rel,
        "kind": stored.kind,
        "files": stored.files,
        "bytes": stored.bytes,
        "restored": plan.restored,
        "recreated": [os.path.relpath(path, root) for path in plan.recreate],
        "loaded": loaded,
    }
    if dry_run:
        return web.json_response({"status": "dry_run", **answer})

    # As on DELETE: before and after, every error and warning line compared (D-7, D-8, D-9).
    before = await _report_before("Nothing was restored.") if loaded else None

    try:
        created = trash.put_back(plan)
    except trash.RefusedError as exc:
        raise _refusal(exc) from exc

    validated = await _validate_change(
        before, change=f"restoring {stored.rel}", undo=lambda: _take_back_note(plan, created)
    )

    try:
        await asyncio.to_thread(trash.close_restore, plan)
    except OSError as exc:
        raise web.HTTPInternalServerError(
            text=f"{stored.rel} was restored, but its batch {trash_id} could not be closed ({_os_reason(exc)}); "
            "the trash still lists it"
        ) from exc
    return web.json_response({"status": "restored", **answer, "validated": validated})


def _take_back_note(plan: trash.RestorePlan, created: list[Path]) -> str:
    """Undo a validated restore that failed; a move back that fails too is a 500 naming where the path is."""
    try:
        trash.take_back(plan, created)
    except OSError as exc:
        raise web.HTTPInternalServerError(
            text=f"Config validation failed after the restore, and moving it back into the trash failed too "
            f"({_os_reason(exc)}); the path is at {plan.stored.rel}"
        ) from exc
    return f"Moved back into the trash; nothing was restored ({plan.stored.trash_id} is unchanged)."


def _plan_block(root: Path, target: Path, key: str) -> blockrm.BlockPlan:
    """Every check a block removal makes, dry run and apply alike; the refusal as its HTTP answer."""
    try:
        return blockrm.plan(root, target, key)
    except blockrm.BlockRefusedError as exc:
        raise _refusal(trash.RefusedError(exc.reason, status=exc.status)) from exc
    except GraphUnreadableError as exc:
        raise web.HTTPConflict(text=exc.reason) from exc


async def delete_config_block(request: web.Request) -> web.Response:
    """DELETE /v1/config/block?path=...&key=...&dry_run=true|false — remove one YAML node, surgically (D-11)."""
    base = request.app["config_base_path"]
    root = Path(base).resolve()
    rel_path = request.query.get("path", "")
    key = request.query.get("key", "")
    dry_run = parse_bool_param(request, "dry_run", default=True)
    target = _resolve_config_path(base, rel_path)
    if not key:
        raise web.HTTPBadRequest(text="Missing key parameter")

    # The include graph and the splice proof read the disk; off the event loop.
    plan = await asyncio.to_thread(_plan_block, root, target, key)
    answer: dict[str, object] = {
        "path": plan.rel,
        "key": plan.key,
        "domain": plan.domain,
        "loaded": plan.loaded,
        "removed": plan.cut.text,
        "lines": [plan.cut.first_line, plan.cut.last_line],
        "comments": plan.cut.comments,
        "orphaned": plan.orphaned,
        "takes_effect": plan.takes_effect,
    }
    if dry_run:
        return web.json_response({"status": "dry_run", **answer})

    # As on PUT (C-6, D-9): before and after, every error and warning line compared. A file Home Assistant
    # does not load is not validated: an already-broken config must not block unrelated cleanup.
    before = await _report_before("Nothing was written.") if plan.loaded else None

    # The plan was proven against the text it read; a file changed since is planned again by the caller.
    if not await asyncio.to_thread(blockrm.unchanged, plan):
        raise web.HTTPConflict(text=f"{plan.rel} changed since it was read; nothing was written. Ask again.")
    backup_name = make_backup(target, base=base)
    backup_path = backup_dir(target) / backup_name if backup_name is not None else None
    if backup_path is None:
        raise web.HTTPInternalServerError(text=f"{plan.rel} could not be backed up; nothing was written")
    try:
        await asyncio.to_thread(blockrm.write, plan)
    except OSError as exc:
        _rollback(target, backup_path, True)
        raise web.HTTPInternalServerError(
            text=f"{plan.rel} could not be written ({_os_reason(exc)}); the backup was restored"
        ) from exc

    def undo() -> str:
        _rollback(target, backup_path, True)
        return "Backup restored."

    validated = await _validate_change(before, change=f"removing {plan.key} from {plan.rel}", undo=undo)
    return web.json_response({"status": "removed", **answer, "validated": validated, "backup": backup_name})


def _empty_threshold(body: object) -> tuple[int, bool]:
    """``(older_than_seconds, dry_run)`` from the body, strictly typed; a 400 for anything else (D-12)."""
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    unknown = sorted(set(body) - {"older_than_seconds", "dry_run"})
    if unknown:
        raise web.HTTPBadRequest(text=f"Unknown field(s): {', '.join(map(str, unknown))}")
    older = body.get("older_than_seconds")
    if not isinstance(older, int) or isinstance(older, bool) or older < 0:
        raise web.HTTPBadRequest(
            text="'older_than_seconds' is required: a JSON integer >= 0 (0 empties everything in the trash)"
        )
    dry_run = body.get("dry_run", True)
    if not isinstance(dry_run, bool):
        raise web.HTTPBadRequest(text="'dry_run' must be a JSON boolean")
    return older, dry_run


async def post_config_trash_empty(request: web.Request) -> web.Response:
    """POST /v1/config/trash/empty {older_than_seconds, dry_run} — delete old batches and records (D-12, C-18)."""
    try:
        body = await request.json()
    except ValueError as exc:
        raise web.HTTPBadRequest(text="Request body must be valid JSON") from exc
    older, dry_run = _empty_threshold(body)

    root = Path(request.app["config_base_path"]).resolve()
    try:
        plan = await asyncio.to_thread(trash.plan_empty, root, older)
    except trash.RefusedError as exc:
        raise _refusal(exc) from exc
    answer: dict[str, object] = {
        "older_than_seconds": older,
        "batches": [item.row for item in plan.batches],
        "records": [item.row for item in plan.records],
        "kept": plan.kept,
        "files": plan.files,
        "bytes": plan.bytes,
    }
    if dry_run:
        return web.json_response({"status": "dry_run", **answer})
    try:
        await asyncio.to_thread(trash.empty, plan)
    except trash.EmptyFailedError as exc:
        gone = ", ".join(exc.done) if exc.done else "nothing"
        raise web.HTTPInternalServerError(
            text=f"Emptying the trash stopped at {exc.failed} ({exc.reason}); emptied before it: {gone}. "
            f"{exc.failed} may be partly removed; the trash lists what is left"
        ) from exc
    return web.json_response({"status": "emptied", **answer})


routes: list[RouteDef] = [
    RouteDef("GET", "/v1/config/files", get_config_files),
    RouteDef("GET", "/v1/config/file", get_config_file),
    RouteDef("GET", "/v1/config/block", get_config_block),
    RouteDef("PUT", "/v1/config/file", put_config_file),
    RouteDef("DELETE", "/v1/config/file", delete_config_file),
    RouteDef("GET", "/v1/config/tree", get_config_tree),
    RouteDef("GET", "/v1/config/trash", get_config_trash),
    RouteDef("POST", "/v1/config/trash/restore", post_config_trash_restore),
    RouteDef("POST", "/v1/config/trash/empty", post_config_trash_empty),
    RouteDef("DELETE", "/v1/config/block", delete_config_block),
]
