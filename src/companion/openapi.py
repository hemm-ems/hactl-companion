"""OpenAPI schema generation from registered routes."""

from __future__ import annotations

from typing import Any

from companion import __version__
from companion.domains import HELPER_DOMAINS, READABLE_HELPER_DOMAINS, TEMPLATE_ENTITY_DOMAINS
from companion.refsources import GREP_ENTRY_DOMAINS


def _helper_domain_schema() -> dict[str, object]:
    """``?domain=`` of the helper routes: the writable YAML set. Each route answered 400 for any other (D-30)."""
    return {"type": "string", "enum": sorted(HELPER_DOMAINS)}


def _helper_answer_domain_schema() -> dict[str, object]:
    """The ``domain`` a helper answer carries: the readable set (``input_button`` has no YAML form, but is read)."""
    return {"type": "string", "enum": sorted(READABLE_HELPER_DOMAINS)}


def _template_entity_domain_schema() -> dict[str, object]:
    """The template entity domains a bare template item may be created in (D-30)."""
    return {"type": "string", "enum": sorted(TEMPLATE_ENTITY_DOMAINS)}


# Response schemas for each endpoint group
_HEALTH_SCHEMA = {"type": "object", "properties": {"status": {"type": "string"}, "version": {"type": "string"}}}

_CONFIG_FILES_SCHEMA = {
    "type": "object",
    "properties": {"files": {"type": "array", "items": {"type": "string"}}},
}
_CONFIG_FILE_SCHEMA = {
    "type": "object",
    "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
}
_CONFIG_BLOCK_SCHEMA = {
    "type": "object",
    "properties": {"path": {"type": "string"}, "id": {"type": "string"}, "content": {"type": "string"}},
}
_BASE_SHA_ANSWER_DESC = (
    "Dry run: the sha256 of the file this preview was made from (`none` when there is no file). Sent back as "
    "`base_sha256`, it makes the apply refuse (409) when the file changed since."
)
_BASE_SHA_PARAM_DESC = (
    "The `base_sha256` a dry run answered (`none`: the file must not exist). When the file is another one now, "
    "the answer is a 409 and nothing is written. Without it the write does not look."
)
_CONFIG_WRITE_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string"},
        # dry-run returns a diff; apply returns whether validation ran and the backup name.
        "diff": {"type": "string"},
        "base_sha256": {"type": "string", "description": _BASE_SHA_ANSWER_DESC},
        "validated": {
            "type": "boolean",
            "description": (
                "Apply only. True when `check_config` ran before and after the write and the write added no error "
                "or warning line. A problem that was there before may still be there, so this does not say the "
                "config is valid. False when the deployment has no validator (no `SUPERVISOR_TOKEN`)."
            ),
        },
        "backup": {"type": "string"},
    },
}
# `PUT /v1/config/file` validates the way `DELETE /v1/config/file` does (C-6, D-7, D-9, hactl-companion #165):
# Home Assistant answers `"result": "valid"` for an integration whose config is broken, so the verdict alone
# kept exactly the writes it exists to undo.
_CONFIG_FILE_DESC = (
    "`resolve=false` answers the file's text as it is on disk. `resolve=true` (the default) parses it, inlines "
    "every `!include` and `!include_dir_*` it names, and answers the result dumped back to YAML; `!secret`, "
    "`!env_var` and `!input` keep their directive text.\n\n"
    "A merge key whose value carries a tag, `<<: !include common.yaml` (ESPHome's way of merging a file into "
    "a list item), is not a YAML merge here: `<<` is read as an ordinary key and its value as the include. "
    "Resolved, the include's content stands under `<<:`, which reads back as the merge ESPHome makes. A merge "
    "key with an untagged mapping, alias or list of mappings is a YAML merge as always (D-13).\n\n"
    "Refused: 400 for a path outside the config directory or an unimplemented include tag (C-11); 403 for "
    "the path guard (`secrets.yaml`, `.storage`, C-3) or an include leading out of the config directory; 404 "
    "for a file or included file that is not there; **422** "
    "when `resolve=true` cannot render the file: it, or a file it includes, is not valid YAML, or its "
    "includes form a cycle. The 422 message names the file and the problem, and for a YAML error its line "
    "and column; `resolve=false` still answers the text."
)
_CONFIG_WRITE_DESC = (
    "Writes the whole file; a missing parent directory is created. Dry run by default (C-4): the answer is a "
    "unified diff and nothing is written. Refused: `secrets.yaml` and `.storage` (403, C-3), `hactl/` and any "
    "`.hactl_backups` (409), a file that is not `*.yaml`/`*.yml` (400), a file that changed since the preview "
    "named by `base_sha256` (409). On "
    "apply the prior content is backed up (C-5) and Home Assistant's `check_config` runs before and after the "
    "write. An error or warning line the write added restores the backup (400, naming the lines; a brand-new "
    "file is removed instead), and so does a check that cannot run after the write (503); a check that cannot "
    "run before it writes nothing (503). Warnings count because Home Assistant reports an integration's broken "
    "config (an `input_number` without `max`) as a warning under `valid`. Lines are compared with their `line N` "
    "and `column N` positions masked, and counted: a problem the write only moved to another line is not new, a "
    "second copy of one is. A problem already there does not block, so a write that repairs part of a broken "
    "config passes. While Home Assistant cannot load the config at all it reports only that error, so nothing "
    "behind it is checked. Without a validator in the deployment (no `SUPERVISOR_TOKEN`) the write is kept "
    "unvalidated (`validated: false`)."
)
# `GET /v1/config/tree` and `DELETE /v1/config/file` (hactl #201, C-18, D-7).
# Both describe the same walk of one path, so they share the field meanings; the
# dicts are separate so ruamel emits no anchors into the committed spec.
_TREE_KIND_DESC = (
    "`file`, `dir` or `symlink`. A symlink is described, and moved, as the link itself: it is never "
    "followed, so a link to `configuration.yaml` names the link and never the file it points to."
)
_TREE_FILES_DESC = (
    "Regular files and symlinks in the path (a file or symlink counts itself). Directories are not "
    "counted. With `over_cap`, a lower bound."
)
_TREE_BYTES_DESC = (
    "Their sizes summed (a symlink counts its own size, not its target's). With `over_cap`, a lower bound."
)
_CONFIG_TREE_SCHEMA = {
    "type": "object",
    "required": ["path", "kind", "files", "bytes", "paths", "truncated", "over_cap"],
    "properties": {
        "path": {"type": "string", "description": "The path, relative to the config directory."},
        "kind": {"type": "string", "enum": ["file", "dir", "symlink"], "description": _TREE_KIND_DESC},
        "files": {"type": "integer", "description": _TREE_FILES_DESC},
        "bytes": {"type": "integer", "description": _TREE_BYTES_DESC},
        "paths": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "The first 20 of those entries, config-relative, in walk order (each directory's files sorted)."
            ),
        },
        "truncated": {"type": "boolean", "description": "True when `paths` shows fewer entries than `files` counts."},
        "over_cap": {
            "type": "boolean",
            "description": (
                "True when the walk stopped at the removal cap (more than 5,000 files or 500 MB): "
                "`DELETE /v1/config/file` refuses this path."
            ),
        },
    },
}


def _rm_summary_row(path_desc: str) -> dict[str, object]:
    """One row of `DELETE /v1/config/file`'s `summary` (D-15); a fresh dict per use, so the spec has no anchors."""
    return {
        "type": "object",
        "required": ["path", "files", "bytes", "newest"],
        "properties": {
            "path": {"type": "string", "description": path_desc},
            "files": {"type": "integer", "description": "Regular files and symlinks counted in this row."},
            "bytes": {"type": "integer", "description": "Their sizes summed (a symlink counts its own size)."},
            "newest": {
                "type": "string",
                "nullable": True,
                "description": (
                    "The newest modification time of any entry counted in this row (its own `lstat`, so a "
                    "symlink's own time), ISO 8601 in UTC to the second (`2026-11-29T14:02:05+00:00`). Directory "
                    "times are not read: adding or removing an entry changes them, editing a file does not. Null "
                    "when the row counts nothing (an empty subfolder)."
                ),
            },
        },
    }


_CONFIG_RM_SUMMARY_DESC = (
    "What the move takes, one level below the path (D-15), so a caller can tell an untouched sample (an old "
    "`newest`) from work in progress without a dry run per subfolder. `top_level` counts the entries directly in "
    "the path (for a file or symlink, the path itself); `subdirs` has one row per first-level subdirectory, sorted "
    "by name, counting everything below it. A symlink to a directory is an entry of its parent, never a "
    "subdirectory, because it moves as the link. The rows add up to `files` and `bytes`. The same in the dry run "
    "as on apply."
)
_CONFIG_RM_SCHEMA = {
    "type": "object",
    "required": ["status", "path", "kind", "files", "bytes", "moved", "loaded", "summary"],
    "properties": {
        "status": {"type": "string", "enum": ["dry_run", "moved"]},
        "path": {"type": "string", "description": "The path, relative to the config directory."},
        "kind": {"type": "string", "enum": ["file", "dir", "symlink"], "description": _TREE_KIND_DESC},
        "files": {"type": "integer", "description": "How many entries move (regular files and symlinks)."},
        "bytes": {"type": "integer", "description": "Their sizes summed."},
        "moved": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Every entry that moves (dry run: would move), config-relative, sorted. The same list in the "
                "dry run as on apply. Never a sample: the removal cap (5,000 files) bounds it."
            ),
        },
        "summary": {
            "type": "object",
            "required": ["top_level", "subdirs"],
            "description": _CONFIG_RM_SUMMARY_DESC,
            "properties": {
                "top_level": _rm_summary_row(
                    "The path itself: its own entries (a directory's files and symlinks directly in it)."
                ),
                "subdirs": {
                    "type": "array",
                    "items": _rm_summary_row("The subdirectory, config-relative (`<path>/<name>`)."),
                    "description": "One row per first-level subdirectory, sorted by name; empty for a file.",
                },
            },
        },
        "loaded": {
            "type": "boolean",
            "description": (
                "True when Home Assistant loads something in this path through an `!include_dir_*` tree, so the "
                "apply runs `check_config` before and after the move and moves the path back when the move adds "
                "an error or warning line, or when the check cannot run. False: Home Assistant does not load it, "
                "and the move is not validated."
            ),
        },
        "validated": {
            "type": "boolean",
            "description": (
                "Apply only: true when `check_config` ran before and after the move and the move added no error "
                "or warning line (one already there does not count). False when it did not run (`loaded` false, "
                "or no validator in this deployment). A failed check never reaches this field: the path is moved "
                "back and the answer is a 400 naming the new lines, or a 503 when the check could not run."
            ),
        },
        "trash_id": {
            "type": "string",
            "description": "Apply only: the trash batch, a UTC timestamp (`20261129T143012Z`, `-2` on a collision).",
        },
        "trash": {
            "type": "string",
            "description": (
                "Apply only: the batch's directory, config-relative (`.hactl_backups/trash/<trash_id>`). The path "
                "sits under it at its original relative path; `<trash>.manifest.json` beside it records each "
                "entry's original path, size and sha256 (a symlink: its target)."
            ),
        },
    },
}
_CONFIG_RM_DESC = (
    "Moves a file or a directory out of the config tree into "
    "`.hactl_backups/trash/<trash_id>/<original path>` with one `os.rename` and writes a manifest. Nothing is "
    "ever unlinked (C-18): a rename the filesystem refuses (`EXDEV`, a busy or read-only path, any `OSError`) is "
    "a 409 with nothing moved, never a copy-then-delete. Dry run by default (C-4); the dry run makes every "
    "check the apply makes and refuses with the same answer.\n\n"
    "Refused (403 for the path guard, 409 otherwise, the message names the path and why): `secrets.yaml` and "
    "anything under `.storage` (C-3); at the config root `configuration.yaml`, `automations.yaml`, "
    "`scripts.yaml`, `scenes.yaml`, `home-assistant_v2.db*`, `home-assistant.log*`, `.HA_VERSION`, `deps/`, "
    "`custom_components/`, `www/`, `blueprints/` and `hactl/`; anything in a `.hactl_backups` directory; any "
    "file Home Assistant loads through a plain `!include` (C-15); a directory holding any of these, more than "
    "5,000 files or 500 MB, a special file, an unreadable directory or another filesystem's mount. A path "
    "Home Assistant loads through `!include_dir_*` is validated with `check_config` before and after the move: "
    "an error or warning line the move added (compared as `PUT /v1/config/file` compares them) moves the path "
    "back (400, naming the lines), and so does a check "
    "that cannot run (503; before the move, nothing moves). Warnings count because Home Assistant reports an "
    "integration's broken config as a warning under `valid`. A problem already there does not block the "
    "removal, and a path Home Assistant does not load moves without validation, so an already-broken config "
    "never blocks cleanup."
)
# `GET /v1/config/trash` and `POST /v1/config/trash/restore` (hactl #201 PR 2, C-18, C-20, D-8).
_TRASH_ID_DESC = "The batch: a UTC timestamp (`20261129T143012Z`, `-2`, `-3`... on a collision)."
_TRASH_DIR_DESC = (
    "The batch's directory, config-relative (`.hactl_backups/trash/<trash_id>`); the path sits under it at its "
    "original relative path, and `<trash>.manifest.json` beside it is the manifest."
)
_TRASH_PATH_DESC = "The original path, config-relative: where the removal took it from and a restore puts it back."
_TRASH_LOADED_DESC = (
    "True when the restore runs `check_config` before and after the move back and returns the path to the trash "
    "when the move adds an error or warning line, or when the check cannot run: the removal was validated (the "
    "manifest's `validated`), or Home Assistant would load the path now (a plain `!include` target, or a `*.yaml` "
    "an `!include_dir_*` tree reaches)."
)
_TRASH_BATCH_SCHEMA = {
    "type": "object",
    "required": ["trash_id", "trash"],
    "properties": {
        "trash_id": {"type": "string", "description": _TRASH_ID_DESC},
        "trash": {"type": "string", "description": _TRASH_DIR_DESC},
        "moved_at": {
            "type": "string",
            "description": "When the removal moved it, ISO 8601 UTC (the manifest's `created`).",
        },
        "path": {"type": "string", "description": _TRASH_PATH_DESC},
        "kind": {"type": "string", "enum": ["file", "dir", "symlink"], "description": _TREE_KIND_DESC},
        "files": {"type": "integer", "description": "Entries the manifest lists (regular files and symlinks)."},
        "bytes": {"type": "integer", "description": "Their sizes summed."},
        "loaded": {
            "type": "boolean",
            "description": "The removal's `loaded`: Home Assistant loaded the path through `!include_dir_*` then.",
        },
        "validated": {
            "type": "boolean",
            "description": "The removal's `validated`: `check_config` ran before and after the move.",
        },
        "occupied": {
            "type": "boolean",
            "description": (
                "True when something exists at the original path again (a file, directory or symlink, dangling "
                "or not): a restore refuses (409) and never overwrites."
            ),
        },
        "problem": {
            "type": "string",
            "description": (
                "Present only when the batch is damaged, and then a restore refuses (409): no manifest, a "
                "manifest that cannot be read or names a path a restore may not write, or a manifest that "
                "disagrees with the disk (an entry missing, added, of another kind or size). The listing "
                "compares presence, kind and size; a restore compares every sha256 too. With an unreadable "
                "manifest only `trash_id`, `trash` and `problem` are present; the batch is still listed, never "
                "hidden, so it can be restored by hand."
            ),
        },
    },
}
_CONFIG_TRASH_SCHEMA = {
    "type": "object",
    "required": ["batches"],
    "properties": {
        "batches": {
            "type": "array",
            "description": "Every batch in the trash, newest first. A restored batch is no longer listed.",
            "items": _TRASH_BATCH_SCHEMA,
        },
    },
}
_CONFIG_TRASH_DESC = (
    "Lists what `DELETE /v1/config/file` moved into `.hactl_backups/trash/`, read from each batch's manifest. "
    "Read-only. There is no automatic expiry: a batch stays until it is restored (or, later, emptied). A name in "
    "the trash that is not a trash id is not a batch and is not listed."
)
_TRASH_RESTORE_SCHEMA = {
    "type": "object",
    "required": ["status", "trash_id", "trash", "path", "kind", "files", "bytes", "restored", "recreated", "loaded"],
    "properties": {
        "status": {"type": "string", "enum": ["dry_run", "restored"]},
        "trash_id": {"type": "string", "description": _TRASH_ID_DESC},
        "trash": {"type": "string", "description": _TRASH_DIR_DESC},
        "path": {"type": "string", "description": _TRASH_PATH_DESC},
        "kind": {"type": "string", "enum": ["file", "dir", "symlink"], "description": _TREE_KIND_DESC},
        "files": {"type": "integer", "description": "How many entries come back (regular files and symlinks)."},
        "bytes": {"type": "integer", "description": "Their sizes summed."},
        "restored": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Every entry that comes back (dry run: would come back), at its original config-relative path, "
                "sorted. The same list in the dry run as on apply, and the removal's `moved`."
            ),
        },
        "recreated": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Directories above `path` that no longer exist and are (dry run: would be) created again, "
                "config-relative, outermost first. Only the original path's own ancestors are ever created. "
                "Usually empty."
            ),
        },
        "loaded": {"type": "boolean", "description": _TRASH_LOADED_DESC},
        "validated": {
            "type": "boolean",
            "description": (
                "Apply only: true when `check_config` ran before and after the move back and the move added no "
                "error or warning line (one already there does not count). False when it did not run (`loaded` "
                "false, or no validator in this deployment). A failed check never reaches this field: the path "
                "goes back into the trash and the answer is a 400 naming the new lines, or a 503 when the check "
                "could not run."
            ),
        },
    },
}
_TRASH_RESTORE_BODY = {
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "required": ["trash_id"],
                "properties": {
                    "trash_id": {
                        "type": "string",
                        "description": "The batch to restore, as `GET /v1/config/trash` lists it.",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": True,
                        "description": "A JSON boolean; anything else is a 400.",
                    },
                },
            },
        },
    },
    "required": True,
}
_TRASH_RESTORE_DESC = (
    "Moves a trash batch back to its original path with one `os.rename`. Dry run by default (C-4); the dry run "
    "makes every check the apply makes (sha256 included) and refuses with the same answer, except that it never "
    "runs `check_config`.\n\n"
    "Refused, nothing moved: an id that is not a trash id (400); an id with no batch (404); a batch already "
    "restored (409); something at the original path again (409, never overwritten: C-20); a batch without a "
    "readable manifest, or whose bytes disagree with it (409; restore it by hand); a parent of the original path "
    "that is now a file or a symlink, or that another trash batch holds (409, naming the batch to restore first); "
    "an original path or entry the removal would refuse now (409: the path guard, Home Assistant's own files, "
    "`hactl/`); an unreadable `configuration.yaml` (409); a rename the filesystem refuses (409). A missing parent "
    "directory is created again, and only the original path's own ancestors are (`recreated`). When `loaded`, "
    "`check_config` runs before and after the move back: an error or warning line the move added returns the path "
    "to the trash (400, naming the lines), and so does a check that cannot run (503; before the move, nothing "
    "moves). After a restore the empty batch directory is removed (`rmdir`) and the manifest is renamed to "
    "`<trash_id>.restored.json`, never deleted (C-18)."
)
# `DELETE /v1/config/block` (hactl #201 PR 3, C-14, D-11) and `POST /v1/config/trash/empty` (C-18, D-12).
_BLOCK_RM_LOADED_DESC = (
    "True when Home Assistant loads the file (configuration.yaml, or a file it reaches through `!include`, "
    "`!include_dir_*` or `homeassistant: packages:`), and so the apply runs `check_config` before and after the "
    "write and restores the backup when the write adds an error or warning line, or when the check cannot run. "
    "False: Home Assistant does not load the file, and the removal is not validated."
)
_CONFIG_BLOCK_RM_SCHEMA = {
    "type": "object",
    "required": [
        "status",
        "path",
        "key",
        "domain",
        "loaded",
        "removed",
        "lines",
        "comments",
        "orphaned",
        "takes_effect",
    ],
    "properties": {
        "status": {"type": "string", "enum": ["dry_run", "removed"]},
        "path": {"type": "string", "description": "The file, relative to the config directory."},
        "key": {
            "type": "string",
            "description": "The node's address, as `ref scan` prints it (`shell_command.old`, `[3].sensor[0]`).",
        },
        "domain": {
            "type": "string",
            "nullable": True,
            "description": (
                "The integration the node belongs to as Home Assistant loads it: the top-level key "
                "(`shell_command`; a labelled `sensor old` is `sensor`), or the key inside a package for a package "
                "file. When Home Assistant loads the file at more than one place, the first in load order. Null "
                "when Home Assistant does not load the file."
            ),
        },
        "loaded": {"type": "boolean", "description": _BLOCK_RM_LOADED_DESC},
        "removed": {
            "type": "string",
            "description": (
                "The bytes that go (dry run: would go), exactly as they sit in the file: the key line through the "
                "node's last content line, a comment on that line included, and the full-line comments directly "
                "above it at its own indentation with no blank line between. Blank lines and comments after it "
                "stay, and so does a deeper-indented comment above it (the tail of the block before)."
            ),
        },
        "lines": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "`[first, last]`: the 1-based line numbers of `removed` in the file as it was.",
        },
        "comments": {
            "type": "integer",
            "description": "How many full-line comments directly above the node go with it (they are in `removed`).",
        },
        "orphaned": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Files Home Assistant loads now only through an `!include` inside the node, and so stops loading, "
                "config-relative, sorted. They stay on disk; `DELETE /v1/config/file` can move them. Usually empty."
            ),
        },
        "takes_effect": {
            "type": "string",
            "description": (
                "When Home Assistant notices: `after a restart of Home Assistant or a reload of <domain>`; for a file "
                "it does not load (`loaded` false), `never by itself: Home Assistant does not load this file`. The "
                "route writes the file and reloads nothing."
            ),
        },
        "validated": {
            "type": "boolean",
            "description": (
                "Apply only: true when `check_config` ran before and after the write and the write added no error "
                "or warning line (one already there does not count). False when it did not run (`loaded` false, "
                "or no validator in this deployment). A failed check never reaches this field: the backup is "
                "restored and the answer is a 400 naming the new lines, or a 503 when the check could not run."
            ),
        },
        "backup": {
            "type": "string",
            "description": "Apply only: the backup of the file as it was, in `.hactl_backups/` beside it (C-5).",
        },
    },
}
_CONFIG_BLOCK_RM_DESC = (
    "Removes one key (with its value) or one list item, at any depth, from a YAML file, and changes no other "
    "byte of the file. Dry run by default (C-4); the dry run makes every check the apply makes, shows the exact "
    "text that goes and refuses with the same answer, except that it never runs `check_config`.\n\n"
    "The splice is verified before anything is written: the result must parse to the old tree minus the node, "
    "with every byte outside the removed lines unchanged. There is no whole-file fallback: a removal that cannot "
    "be proven so is a 409 `reformatted would be needed`, naming why (a parent in flow style, a node sharing its "
    "first line with its parent, an anchor the rest of the file aliases). Also 409: the last entry of a mapping "
    "or list (the parent would become null; remove the parent), the only top-level entry (remove the file with "
    "`DELETE /v1/config/file`), a file that changed while the request ran, and a node Home Assistant loads as, "
    "inside, or holding an automation, script, template block or helper (`input_*`, `counter`, `timer`, "
    "`schedule`): those have their own delete (`hactl auto delete`, `script delete`, `tpl delete`, "
    "`helper delete`), which removes one entry as one body. An empty domain key goes.\n\n"
    "The address is the one `ref scan` prints, matched against the file's own keys, so a key holding a dot "
    "matches as written; an address readable two ways is a 400 naming both, a missing one a 404, and one that "
    "runs into an `!include` a 404 naming the included file. Refused paths: outside the config directory (400), "
    "`secrets.yaml` and `.storage` (403, C-3), `hactl/` and any `.hactl_backups` (409), a file that is not "
    "`*.yaml`/`*.yml` (400). An `!include` pointer may go; `orphaned` lists the files Home Assistant then no "
    "longer loads.\n\n"
    "On apply the file is backed up (C-5). When Home Assistant loads the file, `check_config` runs before and "
    "after the write: an error or warning line the write added restores the backup (400, naming the lines), and "
    "so does a check that cannot run after it (503); one that cannot run before it writes nothing (503). "
    "Nothing is reloaded: the change takes effect after a restart or the domain's reload (`takes_effect`)."
)
# `/v1/config/split` (C-25, D-33) and `/v1/config/backups` (D-34).


def _dry_run_field() -> dict[str, object]:
    """The body's ``dry_run``; a fresh dict per use, so the spec has no anchors."""
    return {"type": "boolean", "default": True, "description": "A JSON boolean; anything else is a 400."}


_CONFIG_SPLIT_LIST_SCHEMA = {
    "type": "object",
    "required": ["path", "lines", "blocks", "duplicates"],
    "properties": {
        "path": {"type": "string", "description": "The file, relative to the config directory."},
        "lines": {"type": "integer", "description": "Lines in the file."},
        "blocks": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["key", "line", "lines", "target", "recommended", "reason"],
                "properties": {
                    "key": {"type": "string", "description": "The top-level key, its label included (`sensor old`)."},
                    "line": {"type": "integer", "description": "The key's 1-based line."},
                    "lines": {"type": "integer", "description": "Lines from the key to its last content line."},
                    "target": {
                        "type": "string",
                        "nullable": True,
                        "description": (
                            "The file a split writes when `to` is not given, beside the source. Null when the block "
                            "cannot be split."
                        ),
                    },
                    "recommended": {"type": "boolean", "description": "True when nothing speaks against moving it."},
                    "reason": {
                        "type": "string",
                        "nullable": True,
                        "description": "Why it stays, or what speaks against moving it. Null when recommended.",
                    },
                },
            },
        },
        "duplicates": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Keys the file has more than once. Home Assistant loads only the last one and `check_config` says "
                "nothing (observed, HA 2026.12.3). While there is one, no block of the file can be split."
            ),
        },
    },
}
_CONFIG_SPLIT_LIST_DESC = (
    "Read only. Every top-level block with its size, the file it could move to, and why it stays when it does. "
    "`automation`, `script` and `scene` go to the file Home Assistant's own editor writes. Refused: a file that "
    "is not a YAML mapping of blocks (409), and the paths `PUT /v1/config/file` refuses."
)
_CONFIG_SPLIT_DESC = (
    "Moves one top-level block of a YAML file into a new file and leaves `<key>: !include <file>` in its place. "
    "Dry run by default (C-4); it makes every check the apply makes except `check_config`.\n\n"
    "The block's own bytes move, less their indentation: comments and quoting stay as they are. Runs of blank "
    "lines the block leaves behind collapse to one. Nothing is written unless the move is proven: the new file "
    "parses to the value the key had, and the old file to its old tree with that value replaced by the include, "
    "every key in the same order. There is no whole-file fallback.\n\n"
    "Refused with 409: a target that exists, or that Home Assistant would load a second time through an "
    "`!include_dir_*`; `homeassistant:`; a block that is already an `!include`, a single value, empty, in flow "
    "style, or tied to the rest of the file by an anchor; a file with a duplicated key; a block holding an "
    "`!include` (or a `!secret` another `secrets.yaml` could answer) that would change directory; a file that "
    "changed since the preview (`base_sha256`). 404: the file or the key is not there.\n\n"
    "On apply the old file is backed up (C-5) and the new one written first. When Home Assistant loads the file, "
    "`check_config` runs before and after: a new error or warning line, or a check that cannot run after the "
    "write, restores the old file and removes the new one (400 or 503). Nothing needs a restart or a reload: "
    "Home Assistant loads the same config as before."
)
_CONFIG_SPLIT_BODY = {
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "required": ["path", "key"],
                "properties": {
                    "path": {"type": "string", "description": "Config-relative path of the file to split."},
                    "key": {"type": "string", "description": "The top-level key, its label included."},
                    "to": {
                        "type": "string",
                        "description": (
                            "Config-relative path of the new `*.yaml` file; a missing directory is created. Default: "
                            "the `target` the listing names, beside the source."
                        ),
                    },
                    "base_sha256": {"type": "string", "description": _BASE_SHA_PARAM_DESC},
                    "dry_run": _dry_run_field(),
                },
            },
        },
    },
    "required": True,
}
_CONFIG_SPLIT_SCHEMA = {
    "type": "object",
    "required": [
        "status",
        "path",
        "key",
        "target",
        "include",
        "lines",
        "moved",
        "lines_before",
        "lines_after",
        "loaded",
        "base_sha256",
    ],
    "properties": {
        "status": {"type": "string", "enum": ["dry_run", "split"]},
        "path": {"type": "string", "description": "The file split, relative to the config directory."},
        "key": {"type": "string", "description": "The block's key."},
        "target": {"type": "string", "description": "The new file, relative to the config directory."},
        "include": {"type": "string", "description": "The line that stays in the file."},
        "lines": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "`[first, last]`: the block's 1-based lines in the file as it was, the key's included.",
        },
        "moved": {"type": "string", "description": "The new file's text."},
        "lines_before": {"type": "integer", "description": "Lines in the file before the split."},
        "lines_after": {"type": "integer", "description": "Lines in the file after it."},
        "loaded": {
            "type": "boolean",
            "description": "True when Home Assistant loads the file, and so the apply runs `check_config`.",
        },
        "base_sha256": {"type": "string", "description": "The sha256 of the file this answer was made from."},
        "validated": {
            "type": "boolean",
            "description": "Apply only: true when `check_config` ran before and after and found no new line.",
        },
        "backup": {
            "type": "string",
            "description": "Apply only: the backup of the file as it was, in `.hactl_backups/` beside it (C-5).",
        },
    },
}
_CONFIG_BACKUPS_SCHEMA = {
    "type": "object",
    "required": ["path", "backups"],
    "properties": {
        "path": {"type": "string", "description": "The file, relative to the config directory."},
        "backups": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "bytes"],
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "`<file>.bak.<UTC time>`, `-02` and up for more in the same second.",
                    },
                    "bytes": {"type": "integer"},
                },
            },
        },
    },
}
_BACKUP_RESTORE_DESC = (
    "Writes the text a backup holds back over its file, through the same guard as `PUT /v1/config/file`: the file "
    "as it is now is backed up first, `check_config` runs before and after, and a new error or warning line undoes "
    "it. Dry run by default (C-4), answering the diff. The backup stays. A file that is gone is created again. "
    "404: a name `GET /v1/config/backups` does not list. 409: the file changed since the preview (`base_sha256`)."
)
_BACKUP_RESTORE_BODY = {
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "required": ["path", "backup"],
                "properties": {
                    "path": {"type": "string", "description": "Config-relative path of the file to restore."},
                    "backup": {"type": "string", "description": "A name `GET /v1/config/backups` lists."},
                    "base_sha256": {"type": "string", "description": _BASE_SHA_PARAM_DESC},
                    "dry_run": _dry_run_field(),
                },
            },
        },
    },
    "required": True,
}
_BACKUP_RESTORE_SCHEMA = {
    "type": "object",
    "required": ["status", "path", "backup"],
    "properties": {
        "status": {"type": "string", "enum": ["dry_run", "restored"]},
        "path": {"type": "string", "description": "The file, relative to the config directory."},
        "backup": {"type": "string", "description": "The backup restored."},
        "diff": {"type": "string", "description": "Dry run only: the file now against the backup."},
        "base_sha256": {"type": "string", "description": _BASE_SHA_ANSWER_DESC},
        "replaced": {
            "type": "string",
            "nullable": True,
            "description": "Apply only: the backup of the file as it was before the restore; null when it was gone.",
        },
        "validated": {
            "type": "boolean",
            "description": "Apply only: true when `check_config` ran before and after and found no new line.",
        },
    },
}
_TRASH_EMPTY_BATCH_SCHEMA = {
    "type": "object",
    "required": ["trash_id", "trash", "age_seconds", "files", "bytes"],
    "properties": {
        "trash_id": {"type": "string", "description": _TRASH_ID_DESC},
        "trash": {"type": "string", "description": _TRASH_DIR_DESC},
        "path": {"type": "string", "description": "The original path, from the manifest; absent with `problem`."},
        "moved_at": {
            "type": "string",
            "description": "When the removal moved it (the manifest's `created`); absent with `problem`.",
        },
        "age_seconds": {
            "type": "integer",
            "description": (
                "Its age in whole seconds: from the manifest's `created`, or, with `problem`, from the batch "
                "directory's own modification time (the manifest file's when there is no directory)."
            ),
        },
        "files": {
            "type": "integer",
            "description": (
                "Files and symlinks removed from the batch directory (as on disk, not as the manifest says)."
            ),
        },
        "bytes": {"type": "integer", "description": "Their sizes summed, the manifest's own size included."},
        "problem": {
            "type": "string",
            "description": "Present when the manifest cannot be read or trusted, as `GET /v1/config/trash` says it.",
        },
    },
}
_TRASH_EMPTY_RECORD_SCHEMA = {
    "type": "object",
    "required": ["trash_id", "record", "age_seconds", "bytes"],
    "properties": {
        "trash_id": {"type": "string", "description": "The restored batch the record is of."},
        "record": {
            "type": "string",
            "description": "The record, config-relative (`.hactl_backups/trash/<trash_id>.restored.json`).",
        },
        "age_seconds": {
            "type": "integer",
            "description": "Its age: from its `created` (the removal's), or its own modification time.",
        },
        "bytes": {"type": "integer", "description": "Its size."},
    },
}
_TRASH_EMPTY_SCHEMA = {
    "type": "object",
    "required": ["status", "older_than_seconds", "batches", "records", "kept", "files", "bytes"],
    "properties": {
        "status": {"type": "string", "enum": ["dry_run", "emptied"]},
        "older_than_seconds": {"type": "integer", "description": "The threshold, as given."},
        "batches": {
            "type": "array",
            "description": "Every batch removed (dry run: that would be), oldest first.",
            "items": _TRASH_EMPTY_BATCH_SCHEMA,
        },
        "records": {
            "type": "array",
            "description": "Every `.restored.json` record removed (dry run: that would be), oldest first.",
            "items": _TRASH_EMPTY_RECORD_SCHEMA,
        },
        "kept": {"type": "integer", "description": "Batches and records younger than the threshold, which stay."},
        "files": {"type": "integer", "description": "Every file and symlink removed, manifests and records included."},
        "bytes": {"type": "integer", "description": "Their sizes summed: what the apply frees."},
    },
}
_TRASH_EMPTY_BODY = {
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "required": ["older_than_seconds"],
                "additionalProperties": False,
                "properties": {
                    "older_than_seconds": {
                        "type": "integer",
                        "minimum": 0,
                        "description": (
                            "Remove what is at least this old, in seconds; `0` is everything. A JSON integer; a "
                            "bool, a float, a string or a negative number is a 400."
                        ),
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": True,
                        "description": "A JSON boolean; anything else is a 400.",
                    },
                },
            },
        },
    },
    "required": True,
}
_TRASH_EMPTY_DESC = (
    "Deletes trash batches and restored records at least `older_than_seconds` old: the one route that deletes "
    "(C-18). Dry run by default (C-4); the dry run makes every check the apply makes and lists exactly what the "
    "apply removes. A batch's age is its manifest's `created`; a batch whose manifest cannot be read or trusted is "
    "aged by its directory's own modification time, so it can still be emptied. A `<trash_id>.restored.json` "
    "record goes by the same rule.\n\n"
    "Only under the trash's real path, and never through a link: every entry is `lstat`-ed and a symlink is "
    "unlinked as the link, its target never touched. A name in the trash that is not a trash id is left alone. A "
    "directory on another device inside a batch refuses the whole request (409, nothing removed). A failure "
    "halfway is a 500 naming what was already removed. Nothing Home Assistant loads lives in the trash, so "
    "`check_config` never runs, and no backup is kept: this is the deliberate end of the backup a removal left."
)
_RELATED_ENTITY_SCHEMA = {
    "type": "object",
    "required": ["entity_id", "stale", "related", "stale_refs"],
    "properties": {
        "entity_id": {"type": "string"},
        "stale": {"type": "boolean"},
        "related": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["entity_id", "relationship", "detail"],
                "properties": {
                    "entity_id": {"type": "string"},
                    "relationship": {
                        "type": "string",
                        "description": (
                            "How the two are related: config-entry-reference, referenced-entity, "
                            "device-reference, yaml-reference (entities co-occurring in one YAML node), "
                            "or automation-reference. yaml-reference: detail is 'file:path-within-file' "
                            "of the smallest node holding both (just 'file' when that is the file's "
                            "root), one row per such node; two entities in different files never "
                            "co-occur. automation-reference means an automation's config "
                            "mentions the queried entity; entity_id is then the automation's entity_id "
                            "(registry-resolved via its unique_id, else derived from its alias) and "
                            "detail is 'file:path-within-file (alias)'."
                        ),
                    },
                    "detail": {"type": "string"},
                },
            },
        },
        # Populated only when ?stale=true and the entity is no longer in the registry:
        # every place the literal id is still referenced across config files.
        "stale_refs": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["location", "path", "matched_value"],
                "properties": {
                    "location": {"type": "string"},
                    "path": {"type": "string"},
                    "matched_value": {"type": "string"},
                },
            },
        },
    },
}

# Every route that walks the config file graph carries this, and only when the
# walk could not read the whole graph: a 200 with a complete-looking result is
# what let a caller certify "no dangling references" over a config half it never
# opened. Optional and absent when nothing was skipped — a complete scan's
# response is byte-identical to the one sent before the field existed.
# The descriptions are shared, the field dict is not: ruamel emits an
# anchor/alias pair for a dict that appears twice, which would rewrite the
# schemas already in the committed YAML — noise in a change that adds a field.
# Hence a factory rather than a constant.
_SKIPPED_DESC = (
    "Config files this walk did not read, so the result covers less than the config does: a renamed "
    "or deleted `!include` target, a file the path guard refuses (`secrets.yaml`, anything under "
    "`.storage`), an `!include_dir_*` naming a directory that is not there, an include that leaves the "
    "config directory. Present only "
    "when at least one file was skipped; absent — not empty, not null — otherwise. A client that "
    "certifies something about the whole config (no dangling references, a completed rename) must "
    'treat any entry here as "cannot certify": what is missing from the result may only be missing '
    "because it was never opened. Note a YAML syntax error is not in this list — it fails the request "
    "outright rather than being skipped."
)
_SKIP_REASON_DESC = (
    "Why the file was not read: `missing` (not there), `unreadable` (refused by the path guard, by "
    "the OS, or for lying outside the config directory), `unparseable` (could not be turned into a "
    "tree), `circular` (include cycle)."
)
_SKIP_MENTIONS_DESC = (
    "Present only when the request sent `ids`, and then only when this file's bytes could be read. "
    "`true`: its raw text contains one of the `ids`, as a substring and ignoring case, so references to it may "
    "be in what was not parsed. `false`: none of the `ids` is in the raw text in any reading tried "
    "(UTF-8, UTF-16/32, YAML double-quote escapes decoded), so this file cannot hold a literal reference to "
    "them. Absent: unknown. The file is missing, a directory, unreadable, outside the config directory or "
    "refused by the path guard (`secrets.yaml` and `.storage` are never read to answer this), or it is a "
    "config file that names an `!include` the walk never followed. A caller treats absent like `true`. "
    "An id assembled at run time (`'sensor.' ~ name` in a template, an ESPHome `${substitution}`) is not "
    "in any file's text, parsed or not."
)


def _skipped_schema(*, mentions: bool = False) -> dict[str, Any]:
    """A fresh `skipped` array schema per call (see the anchor/alias note above).

    ``mentions``: the route takes ``ids`` and so can answer ``skipped[].mentions`` (D-16).
    """
    schema: dict[str, Any] = {
        "type": "array",
        "description": _SKIPPED_DESC,
        "items": {
            "type": "object",
            "required": ["location", "reason"],
            "properties": {
                "location": {
                    "type": "string",
                    "description": (
                        "Config-relative path of the file or directory, e.g. `packages/energy.yaml` — "
                        "the same form as `location` elsewhere in this API, never an absolute path."
                    ),
                },
                "reason": {"type": "string", "description": _SKIP_REASON_DESC},
            },
        },
    }
    if mentions:
        schema["items"]["properties"]["mentions"] = {"type": "boolean", "description": _SKIP_MENTIONS_DESC}
    return schema


# hactl #247 (D-16): with `ids`, each skipped file says whether its raw text could name one of them, so a
# caller can stop counting a file that cannot hide a reference to what it asked about. Opt-in on every route
# that takes it, also where `target` or `old` is an id already, so a request without it is answered byte for
# byte as before.
_IDS_PARAM_DESC = (
    "Comma-separated ids the caller is asking about (entity ids, typically). When sent, each `skipped` entry "
    "carries `mentions`, saying whether that file's raw text contains one of them. Changes nothing else in the "
    "answer. An empty value or an empty item is a 400."
)


def _ids_param() -> dict[str, Any]:
    return {
        "name": "ids",
        "in": "query",
        "required": False,
        "schema": {"type": "string"},
        "description": _IDS_PARAM_DESC,
    }


# hactl #199: `sources` lets a ref request search two places the `!include`
# graph never reaches. Opt-in, because hactl's policy enforcement asks `ref grep`
# whether an edit reaches an automation (hactl D-186) and a default that grew
# would shift its verdicts (decided 2026-11-26). Neither extra source is ever
# written (C-19); `ref replace` reports their hits as `unwritable`. Factories,
# not constants, for the anchor/alias reason above.
_SOURCES_PARAM_DESC = (
    "Comma-separated search sources. `config` (the default, and the whole answer when this is omitted): "
    "`configuration.yaml` and every file it `!include`s. `esphome`: every `*.yaml` under `esphome/`, "
    "recursively, skipping dot-directories (`.esphome/`) and `secrets.yaml`; parsed with merge keys "
    "(`<<: !include ...`) as ordinary keys and tagged values (`!lambda`, `!secret`, `!extend`, "
    "`!include {file, vars}`) as their text, so a file is unparseable only on a real syntax error, and then "
    "named in `skipped`. An id built from a `${substitution}` cannot be found. `entries`: the `options` of "
    "Home Assistant's config entries (`.storage/core.config_entries`), where every UI-created helper keeps its "
    "source entities; an entry's `data` and its subentries hold credentials and are never read. "
    "Entry hits are located as `config_entry:<entry_id>` with a path under `options`. "
    "An unknown name, an empty value or an empty item is a 400."
)
_SOURCE_ENUM = ["config", "esphome", "entries"]
_HIT_SOURCE_DESC = (
    "The search source this hit came from: `config`, `esphome` or `entries`. Present whenever the request names "
    "`sources` (even `sources=config`), absent otherwise, so a request without it is answered byte for byte as "
    "before the parameter existed."
)
_ENTRY_ID_DESC = "`entries` hits only: the config entry's id (the part after `config_entry:` in `location`)."
_ENTRY_DOMAIN_DESC = "`entries` hits only: the entry's integration domain, e.g. `group`, `template`."
_ENTRY_TITLE_DESC = "`entries` hits only: the entry's title, as HA shows it."


def _sources_param(extra: str = "") -> dict[str, Any]:
    return {
        "name": "sources",
        "in": "query",
        "required": False,
        "schema": {"type": "string", "default": "config"},
        "description": _SOURCES_PARAM_DESC + extra,
    }


def _entry_hit_properties() -> dict[str, Any]:
    return {
        "source": {"type": "string", "enum": list(_SOURCE_ENUM), "description": _HIT_SOURCE_DESC},
        "entry_id": {"type": "string", "description": _ENTRY_ID_DESC},
        "domain": {"type": "string", "description": _ENTRY_DOMAIN_DESC},
        "title": {"type": "string", "description": _ENTRY_TITLE_DESC},
    }


def _searched_schema() -> dict[str, Any]:
    return {
        "type": "array",
        "description": (
            "One row per source this request covered, in the order `config`, `esphome`, `entries`. A miss is a "
            "statement about these sources only. Present whenever the request names `sources` (even "
            "`sources=config`), absent otherwise."
        ),
        "items": {
            "type": "object",
            "required": ["source", "present"],
            "properties": {
                "source": {"type": "string", "enum": list(_SOURCE_ENUM)},
                "files": {
                    "type": "integer",
                    "description": "`config` and `esphome`: files read (files named in `skipped` are not counted).",
                },
                "entries": {"type": "integer", "description": "`entries`: config entries whose options were read."},
                "present": {
                    "type": "boolean",
                    "description": (
                        "False when the source does not exist on this instance (no `esphome/` directory, no "
                        "`.storage/core.config_entries`); its count is then 0 and that is not an error."
                    ),
                },
                "scope": {
                    "type": "string",
                    "enum": ["all", "helpers"],
                    "description": (
                        "`entries` only. `all`: every config entry. `helpers`: only the helper domains `ref grep` "
                        "searches (see its `sources` parameter)."
                    ),
                },
            },
        },
    }


# `ref grep` is the substring/regex sibling of `ref scan` (hactl #115, D-48..D-50
# in hactl's docs/decisions.md). Its own route rather than a mode on `ref scan`,
# so no substring matcher is ever one parameter away from `ref replace`'s write.
# The hit cap and `truncated`/`total` come from the oracle measurements in the
# workspace's SPEC-global-grep.md (resolution 1): 1,000 rows never truncates a
# word search on the measured house (heaviest config half 773 rows) while it
# stops a 2-letter flood (`on`: 3,681). `sources` is counted before the cap, so
# a truncated answer still says exactly how much there was and where.
_REF_GREP_HIT_CAP_DESC = (
    "At most 1000 hits, ordered by `location`, then `path`, then `kind` (`key` before `value`). "
    "When there are more, `truncated` is true and the rest are not sent; `total` and `sources` "
    "still count every hit."
)
_REF_GREP_SCHEMA = {
    "type": "object",
    "required": ["term", "regex", "case_sensitive", "hits", "total", "truncated", "sources"],
    "properties": {
        "term": {"type": "string", "description": "The term exactly as received."},
        "regex": {"type": "boolean", "description": "Whether `term` was matched as a regular expression."},
        "case_sensitive": {"type": "boolean", "description": "Whether matching was case-sensitive."},
        "hits": {
            "type": "array",
            "description": _REF_GREP_HIT_CAP_DESC,
            "items": {
                "type": "object",
                "required": ["location", "path", "key", "kind", "matched_value"],
                "properties": {
                    "location": {"type": "string", "description": "Config-relative file, e.g. `automations.yaml`."},
                    "path": {
                        "type": "string",
                        "description": (
                            "Path within that file in the `ref scan` form, e.g. `[3].action[0].data.message`. "
                            "For a `key` hit it ends at the matching key."
                        ),
                    },
                    "key": {
                        "type": "string",
                        "description": (
                            "The last mapping key on `path` (`alias`, `value_template`, `entity_id`, ...), so a "
                            "caller can tell prose from ids from template bodies. Empty for a value that sits "
                            "only under list indices."
                        ),
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["key", "value"],
                        "description": (
                            "`value`: a string leaf contains the term. `key`: a mapping key contains it. Keys "
                            "are where scripts and YAML helpers are defined (`licht_an:` under `script:`), "
                            "which no leaf holds."
                        ),
                    },
                    "matched_value": {
                        "type": "string",
                        "description": "The whole string that matched: the leaf's value, or the key.",
                    },
                    **_entry_hit_properties(),
                },
            },
        },
        "total": {"type": "integer", "description": "Every hit, including any beyond the cap."},
        "truncated": {"type": "boolean", "description": "True when `hits` holds fewer than `total`."},
        "sources": {
            "type": "array",
            "description": (
                "One row per file (or config entry) with at least one hit, counted before the cap, ordered by "
                "`location`. Not the `sources` request parameter: that names search sources, these rows count hits."
            ),
            "items": {
                "type": "object",
                "required": ["location", "key_hits", "value_hits"],
                "properties": {
                    "location": {"type": "string"},
                    "source": {"type": "string", "enum": list(_SOURCE_ENUM), "description": _HIT_SOURCE_DESC},
                    "key_hits": {"type": "integer"},
                    "value_hits": {"type": "integer"},
                },
            },
        },
        "searched": _searched_schema(),
        "skipped": _skipped_schema(mentions=True),
    },
}
_REF_GREP_DESC = (
    "Read-only search for a term across the config file graph: `configuration.yaml` and every file it "
    "`!include`s, the same walk as `/v1/ref/scan`; with `sources`, also ESPHome node configs and helper "
    "config-entry options. Unlike `ref scan` this is substring, not whole token, "
    "and it searches mapping keys as well as string leaves. There is no write counterpart; a rename is "
    "`/v1/ref/replace`, on an exact id. "
    "Default: `term` is a literal substring, compared after lowercasing both sides one code point at a "
    "time by the simple Unicode mapping, the one Go's `strings.ToLower` applies (not case folding: "
    "`Küche` matches `KÜCHE`, `straße` does not match `STRASSE`; not full `str.lower()`: `istanbul` "
    "matches `İstanbul` and `οδοσ` matches `ΟΔΟΣ`). "
    "`case_sensitive=true` compares as written. `regex=true` reads `term` as a Python `re` pattern searched "
    "anywhere in the string, case-insensitive (`re.IGNORECASE`) unless `case_sensitive=true`. The leaf is "
    "matched as parsed, so a block scalar keeps its trailing newline and a bare `$` also matches before it. "
    "Refused with 400: a missing, empty or whitespace-only `term`; a literal `term` shorter than 2 "
    "characters (counted in code points: a 1-character term matches most of any real config); a pattern "
    "that does not compile, or that Python warns will change meaning (`[[:alpha:]]`), with the parser's "
    "message; a pattern that does not finish within the evaluation deadline (catastrophic backtracking). "
    "Non-string scalars (numbers, booleans) and tagged values (`!secret`, `!input`) are not searched."
)
_REF_SCAN_SCHEMA = {
    "type": "object",
    "required": ["target", "hits"],
    "properties": {
        "target": {"type": "string"},
        "hits": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["location", "path", "matched_value"],
                "properties": {
                    "location": {"type": "string"},
                    "path": {"type": "string"},
                    "matched_value": {"type": "string"},
                    **_entry_hit_properties(),
                },
            },
        },
        "searched": _searched_schema(),
        "skipped": _skipped_schema(mentions=True),
    },
}
_REF_ENTITIES_SCHEMA = {
    "type": "object",
    "required": ["entities"],
    "properties": {
        "entities": {
            "type": "array",
            "description": "Ordered by `location`, then `path`; several tokens in one leaf keep their order.",
            "items": {
                "type": "object",
                "required": ["location", "path", "key", "matched_value"],
                "properties": {
                    "location": {"type": "string"},
                    "path": {"type": "string"},
                    "key": {"type": "string"},
                    "matched_value": {"type": "string"},
                    **_entry_hit_properties(),
                },
            },
        },
        "searched": _searched_schema(),
        "skipped": _skipped_schema(),
    },
}
# `ref entities` learns `sources` like `ref scan` (C-19, D-10, hactl-companion #169), so `ref validate` can
# see the references a rename or delete leaves in ESPHome nodes and helper options. Over `entries` it reads the
# helper domains only, as `ref grep` does: it returns every entity-shaped token it finds.
_REF_ENTITIES_DESC = (
    "Every entity_id-shaped token (`domain.object_id`) in every string leaf, for a caller to diff against the "
    "live entity set. Unfiltered: a service name has the same shape, and `key` (the nearest mapping key) lets "
    "the caller tell them apart. A leaf that embeds several tokens (a Jinja template) yields one row per token. "
    "A file named in `skipped` contributes nothing, so a diff over a partial answer cannot certify the config."
)
# `ref replace` rewrites each matching scalar in place, inside the bytes the
# scalar already occupies. When a file holds something that splice cannot carry
# (the token split by an escaped line continuation, a replacement the scalar's
# quoting cannot hold, an anchor name that matches the token) that file is
# re-serialized whole instead. Per change rather than per response because the
# answer is per file and a rename touches several; every change in one file
# carries the same answer. Same "present only when it matters" shape as the
# single-entry write routes' `reformatted`.
_REF_REFORMATTED_DESC = (
    "True when the file this change lives in was re-serialized whole instead of having only the "
    "matching scalars rewritten in place, so formatting elsewhere in that file may have changed. "
    "In a dry run, says whether applying would do so. Absent otherwise."
)
_REF_INCLUDE_CHAINS = {
    "type": "array",
    "minItems": 1,
    "description": (
        "Every include chain from configuration.yaml to this change, in walk order. Each hop names "
        "a config-relative file and the path of its include. Where the include belongs to an entry "
        "(automation id, script key or template unique_id), entry_id names it and path is relative "
        "to that entry. The final hop names only the changed file: the change's own path locates "
        "the scalar there. A change in configuration.yaml has one chain of one hop."
    ),
    "items": {
        "type": "array",
        "minItems": 1,
        "items": {
            "type": "object",
            "required": ["file"],
            "properties": {
                "file": {"type": "string"},
                "entry_id": {"type": "string"},
                "path": {"type": "string"},
            },
        },
    },
}
_REF_REPLACE_SCHEMA = {
    "type": "object",
    "required": ["status", "changes"],
    "properties": {
        "status": {"type": "string"},
        "changes": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["location", "path", "before", "after", "include_chains"],
                "properties": {
                    "location": {"type": "string"},
                    "path": {"type": "string"},
                    "before": {"type": "string"},
                    "after": {"type": "string"},
                    "include_chains": _REF_INCLUDE_CHAINS,
                    "reformatted": {"type": "boolean", "description": _REF_REFORMATTED_DESC},
                },
            },
        },
        "searched": _searched_schema(),
        "unwritable": {
            "type": "array",
            "description": (
                "Occurrences of `old` this request searched and will never write (C-19): hits in `esphome` "
                "(the node has to be recompiled and flashed) and in `entries` (HA owns `.storage`; the only write "
                "path is the integration's options flow). Reported in a dry run and on apply alike, and never "
                "rewritten. A client that promises a complete rename must refuse while this is non-empty. "
                "Present only when non-empty."
            ),
            "items": {
                "type": "object",
                "required": ["source", "location", "path", "before", "after", "reason"],
                "properties": {
                    "source": {"type": "string", "enum": ["esphome", "entries"]},
                    "location": {"type": "string"},
                    "path": {"type": "string"},
                    "before": {"type": "string"},
                    "after": {"type": "string", "description": "What a complete rename would have written."},
                    "reason": {
                        "type": "string",
                        "description": (
                            "Why this was not written, for a human: `esphome (reflash needed)` or "
                            "`config entry <entry_id> (use the options flow)`."
                        ),
                    },
                    "entry_id": {"type": "string", "description": _ENTRY_ID_DESC},
                    "domain": {"type": "string", "description": _ENTRY_DOMAIN_DESC},
                    "title": {"type": "string", "description": _ENTRY_TITLE_DESC},
                },
            },
        },
        "skipped": _skipped_schema(mentions=True),
    },
}
_REF_REPLACE_BODY = {
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "required": ["old", "new"],
                "properties": {
                    "old": {"type": "string"},
                    "new": {"type": "string"},
                    "dry_run": {"type": "boolean", "default": True},
                    "sources": {
                        "type": "string",
                        "default": "config",
                        "description": (
                            _SOURCES_PARAM_DESC
                            + " Only `config` is ever written; `esphome` and `entries` hits are reported in "
                            "`unwritable`. Without `config` nothing is written at all."
                        ),
                    },
                    "ids": {"type": "string", "description": _IDS_PARAM_DESC},
                },
            },
        },
    },
    "required": True,
}

_TEMPLATE_LIST_SCHEMA = {
    "type": "object",
    "properties": {
        "templates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "unique_id": {"type": "string"},
                    "name": {"type": "string"},
                    "domain": {"type": "string"},
                    "state": {"type": "string"},
                    "unit_of_measurement": {"type": "string"},
                    "device_class": {"type": "string"},
                    "trigger": {
                        "type": "boolean",
                        "description": "true if the entity lives in a trigger-based block",
                    },
                },
            },
        }
    },
}
_TEMPLATE_SCHEMA = {
    "type": "object",
    "properties": {
        "unique_id": {"type": "string"},
        "content": {"type": "string"},
        "trigger": {"type": "boolean", "description": "true if the entry is trigger-based"},
    },
}
_SCRIPT_LIST_SCHEMA = {
    "type": "object",
    "properties": {
        "scripts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "alias": {"type": "string"},
                    "mode": {"type": "string"},
                    "fields": {"type": "array", "items": {"type": "object"}},
                },
            },
        }
    },
}
_SCRIPT_SCHEMA = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "content": {"type": "string"}},
}
_AUTOMATION_LIST_SCHEMA = {
    "type": "object",
    "properties": {
        "automations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "alias": {"type": "string"},
                    "mode": {"type": "string"},
                    "description": {"type": "string"},
                },
            },
        }
    },
}
_AUTOMATION_SCHEMA = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "content": {"type": "string"}},
}
# Every response that carries `reloaded` carries this alongside it, and only when
# the reload failed: a bare `reloaded: false` sent the operator hunting for a
# reason this service already had (HA's status and body excerpt, or the transport
# error class). Optional and absent on success — a successful response is
# byte-identical to the one sent before the field existed.
# The description is shared, the field dict is not: ruamel emits an anchor/alias
# pair for a dict that appears twice, which would renumber the anchors of the
# schemas already in the committed YAML — noise in a change that adds a field.
_RELOAD_ERROR_DESC = (
    "Why the reload failed: HA's HTTP status plus a bounded excerpt of its response body, or the "
    "transport error class. Present only when `reloaded` is false; absent otherwise."
)
# Every single-entry write rewrites only that entry's own lines. When the file
# uses something the splice cannot carry (CRLF endings, a flow-style top level,
# an anchor defined in the entry being replaced) it is re-serialized whole
# instead, and dozens of untouched entries can come back reformatted. Same
# "present only when it matters" shape as `reload_error`: absent on the normal
# path, so a surgical success is byte-identical to the response sent before the
# field existed.
_REFORMATTED_DESC = (
    "True when the whole file had to be re-serialized instead of only this entry's lines, so formatting "
    "elsewhere in the file may have changed. Absent otherwise."
)
# PUT template/script/automation: dry-run returns a diff; apply returns `reloaded`.
_WRITE_RESULT_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string"},
        "diff": {"type": "string"},
        "reloaded": {"type": "boolean"},
        "reload_error": {"type": "string", "description": _RELOAD_ERROR_DESC},
        "reformatted": {"type": "boolean", "description": _REFORMATTED_DESC},
    },
}
# DELETE (template/script/automation/helper) and PUT helper: {status, reloaded}.
_RELOAD_RESULT_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string"},
        "reloaded": {"type": "boolean"},
        "reload_error": {"type": "string", "description": _RELOAD_ERROR_DESC},
        "reformatted": {"type": "boolean", "description": _REFORMATTED_DESC},
    },
}
_RELOAD_SCHEMA = {
    "type": "object",
    "properties": {"status": {"type": "string"}, "domain": {"type": "string"}},
}
_CHECK_CONFIG_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string"},
        "valid": {"type": "boolean"},
        "errors": {"type": "string"},
    },
}
#: `script:` is a mapping keyed by the script's own id, so — unlike template —
#: the entity_id HA will assign is knowable in advance: `script.<id>`, always,
#: never derived from `name`/`alias` (verified live 2026-08-01 against a real
#: instance's entity registry: `platform` is `script`, `unique_id` equals the
#: script id, for all 42 script entities checked).
_ENTITY_CREATED_DESC = (
    "Whether the entity was observed live (`GET /api/states`) after the reload — polled for up to ~2s. "
    "`false` covers both a reload HA refused and a reload HA accepted but the entity never appeared "
    "(HA validates each YAML entry and silently drops one that fails schema validation without failing "
    "the reload; the write and the reload both then report success while the entity never exists)."
)
_CREATED_SCRIPT_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string"},
        "id": {"type": "string"},
        "entity_id": {"type": "string"},
        "reloaded": {"type": "boolean"},
        "reload_error": {"type": "string", "description": _RELOAD_ERROR_DESC},
        "reformatted": {"type": "boolean", "description": _REFORMATTED_DESC},
        "entity_created": {"type": "boolean", "description": _ENTITY_CREATED_DESC},
    },
}
_CREATED_AUTOMATION_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string"},
        "id": {"type": "string"},
        "entity_id": {"type": "string", "nullable": True},
        "reloaded": {"type": "boolean"},
        "reload_error": {"type": "string", "description": _RELOAD_ERROR_DESC},
        "reformatted": {"type": "boolean", "description": _REFORMATTED_DESC},
    },
}
#: Unlike `script`/`helper`, a template entity's entity_id is derived from
#: `name` (slugified), not from `unique_id` — confirmed by this file's own test
#: fixture (`unique_id: tpl_energie_zaehler` on a sensor named "Energie
#: Zählerstand Flur") and by a live instance (`sensor.posclock_jan`'s registry
#: entry: `platform: template`, `unique_id: posclock_jan` — matching only
#: because whoever authored it chose a unique_id equal to the name's slug, not
#: because HA derives one from the other). So entity_id cannot be predicted the
#: way `helper`/`script` predict it; it is found among live states instead,
#: matched by `(domain, attributes.friendly_name)` — NOT read from the entity
#: registry (`.storage/core.entity_registry`), whose on-disk write measured
#: live roughly ten seconds behind the entity's own live state, far outside a
#: request-scoped poll. See `companion.routes.templates._poll_template_entity`.
#:
#: A single POST can declare more than one entity — a full block may list
#: several `unique_id`s across several entity domains sharing one trigger — so
#: this reports per entity rather than collapsing to one boolean. C-13 found
#: Home Assistant drops a whole top-level block together when any one entry in
#: it fails validation, so today every entity from one POST is expected to
#: agree; the per-entity shape does not assume that stays true and would still
#: report the truth if it stopped being true. `unique_id` (the first entity's)
#: is kept for backward compatibility; `entities` is the complete answer.
_TEMPLATE_ENTITIES_DESC = (
    "Every entity this create declared (one for a bare item, one or more for a full block), each "
    "resolved and polled independently: `entity_id` is found among live states by matching "
    "`(domain, name)`, null if no single live state matched (not yet live, a name HA renders from a "
    "Jinja template rather than a literal string, or an ambiguous match — two live states sharing that "
    "name); `created` is whether that match was then found live via `GET /api/states`. Both are "
    "false/null together when HA refused the reload outright."
)
_CREATED_TEMPLATE_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string"},
        "unique_id": {"type": "string"},
        "entities": {
            "type": "array",
            "description": _TEMPLATE_ENTITIES_DESC,
            "items": {
                "type": "object",
                "required": ["unique_id", "domain", "entity_id", "created"],
                "properties": {
                    "unique_id": {"type": "string"},
                    "domain": {"type": "string"},
                    "entity_id": {"type": "string", "nullable": True},
                    "created": {"type": "boolean"},
                },
            },
        },
        "reloaded": {"type": "boolean"},
        "reload_error": {"type": "string", "description": _RELOAD_ERROR_DESC},
        "reformatted": {"type": "boolean", "description": _REFORMATTED_DESC},
    },
}
_CREATED_HELPER_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string"},
        "id": {"type": "string"},
        "entity_id": {"type": "string"},
        "reloaded": {"type": "boolean"},
        "reload_error": {"type": "string", "description": _RELOAD_ERROR_DESC},
        "reformatted": {"type": "boolean", "description": _REFORMATTED_DESC},
        "entity_created": {"type": "boolean"},
    },
}
_HELPER_LIST_SCHEMA = {
    "type": "object",
    "properties": {
        "helpers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "name": {"type": "string"},
                    "domain": _helper_answer_domain_schema(),
                    "icon": {"type": "string"},
                },
            },
        }
    },
}
_HELPER_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {
            "type": "string",
            "description": (
                "The identifier this helper is addressed by: the YAML key when `source` is `yaml` (also when "
                "it was asked for by entity_id), the live entity_id when `source` is `storage`."
            ),
        },
        "domain": _helper_answer_domain_schema(),
        "path": {
            "type": "string",
            "description": (
                "`source: yaml` only: the config-relative file that defines the helper — `configuration.yaml` "
                "for a domain written inline, the package file for one arriving through a package. Its "
                "presence also says this service previews a delete (`DELETE /v1/config/helper?preview=true`, "
                "D-14); a client must not send `preview` to a service whose answer lacks it, which would delete."
            ),
        },
        "entity_id": {
            "type": "string",
            "description": (
                "`source: yaml` only: the entity_id the entity registry holds for the helper (it can have been "
                "renamed), else `<domain>.<id>`."
            ),
        },
        "content": {
            "type": "string",
            "description": (
                "The definition as YAML. For `source: storage` it is rendered from HA's collection and carries "
                "a leading `# source: storage` comment, because this content is read-only."
            ),
        },
        "source": {
            "type": "string",
            "enum": ["yaml", "storage"],
            "description": (
                "`yaml` — defined in a YAML file Home Assistant loads; DELETE removes it wherever it is "
                "written, PUT only from a file whose root is the domain's mapping. "
                "`storage` — created in the Home Assistant UI and kept in its `.storage` collection; "
                "PUT/DELETE answer 409 for it (Home Assistant's own `<domain>/update` and `<domain>/delete` "
                "change it)."
            ),
        },
    },
}


def _typed_read_desc(domain: str, list_shaped: bool) -> str:
    """C-15's read half, as each typed family's read routes state it (D-25, D-27)."""
    dir_list = "each file of an `!include_dir_list` directory (one entry per file), " if list_shaped else ""
    unresolved = "`!include_dir_named`" if list_shaped else "`!include_dir_named` or `!include_dir_list`"
    return (
        f"Reads every file Home Assistant reads for `{domain}`: the `!include` target, the domain written out "
        f"inline in `configuration.yaml`, each `*.yaml` under an `!include_dir_merge_*` directory (walked "
        f"recursively), {dir_list}and every package under `homeassistant: packages:`, in each form Home "
        f"Assistant honours (C-15). 409 naming the key when `{domain}` is wired through {unresolved}, or through "
        f"an include outside the config directory or of a denied file, which this route does not follow — never a "
        f"partial answer or a fallback file (D-27). 422 naming the file when `configuration.yaml` or a file it "
        f"reaches cannot be read as config (D-23). The conventional file is read only when `configuration.yaml` "
        f"has no `{domain}` key."
    )


def _typed_write_desc(domain: str) -> str:
    """C-15's write half for a typed family's PUT and DELETE (D-25)."""
    return (
        f"Acts on the entry in the file the read found it in, when that file's root is the `{domain}` "
        f"collection (an `!include` target or a merge-directory member). 409 naming the file when the entry "
        f"sits under a key (inline in `configuration.yaml`, a package) or is a whole `!include_dir_list` file: "
        f"splicing a single entry is only safe at a document's root (C-15, D-25); `PUT /v1/config/file` writes "
        f"it. The refusal comes in a dry run too."
    )


_AUTOMATION_REF_DESC = (
    "The automation's config `id`, its live `entity_id`, or its `alias`, matched at once and resolved the same "
    "way by GET, PUT and DELETE (D-26). 409 listing the candidates when the reference names more than one "
    "automation; 503 when a reference shaped like an entity_id matches nothing else and Home Assistant's "
    "states could not be read."
)


def _automation_ref_param() -> dict[str, object]:
    """A fresh dict per route: ruamel would anchor a shared one (see `_RELOAD_ERROR_DESC`)."""
    return {
        "name": "id",
        "in": "query",
        "required": True,
        "schema": {"type": "string"},
        "description": _AUTOMATION_REF_DESC,
    }


_HELPER_DELETE_DESC = (
    "Removes one YAML helper wherever the read path found it (D-14). From a file whose root is the "
    "domain's mapping (`<domain>: !include <file>`, `!include_dir_merge_named`) the entry is spliced out "
    "as before, with a whole-file fallback flagged `reformatted`. From a file that keeps the helper under "
    "a key — the domain written inline in `configuration.yaml`, or a package — it goes through the block "
    "removal of `DELETE /v1/config/block` (D-11): the entry's own lines are cut and the cut proven, or the "
    "delete is refused (409, naming why) with nothing written; `check_config` runs before and after "
    "(D-9), the file is backed up first, and a change that adds an error or warning line is undone. The "
    "last helper under its domain key leaves that key empty (`timer:`), which Home Assistant loads as no "
    "helpers (verified against a live instance). The domain is reloaded after the write; Home Assistant "
    "then removes the entity and its registry entry. `preview=true` makes every check and writes nothing "
    "and answers `status: preview`; the delete answers `status: deleted`. "
    "409 for a storage-backed helper, which has no YAML definition (Home Assistant's own "
    "`<domain>/delete` removes it), and for an id ambiguous across domains without `domain`."
)
_HELPER_DELETE_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string"},
        "id": {"type": "string", "description": "The helper's YAML key, however it was addressed."},
        "domain": _helper_answer_domain_schema(),
        "path": {"type": "string", "description": "The config-relative file the helper is (or was) defined in."},
        "lines": {
            "type": "array",
            "items": {"type": "integer"},
            "description": (
                "First and last line (1-based) of the removed span, for a helper kept under a key. Absent "
                "for a helper at a file's root, which the entry splice removes."
            ),
        },
        "comments": {
            "type": "integer",
            "description": "Full-line comments directly above the entry that go with it (with `lines`).",
        },
        "validated": {
            "type": "boolean",
            "description": ("With `lines`, not on a dry run: true when `check_config` ran before and after the cut."),
        },
        "backup": {"type": "string", "description": "With `lines`, not on a preview: the backup's file name."},
        "reloaded": {"type": "boolean"},
        "reload_error": {"type": "string", "description": _RELOAD_ERROR_DESC},
        "reformatted": {"type": "boolean", "description": _REFORMATTED_DESC},
    },
}
_WIRING_SCHEMA = {
    "type": "object",
    "required": ["domain", "wired"],
    "properties": {
        "domain": {"type": "string"},
        "wired": {
            "type": "boolean",
            "description": "Whether a create for this domain can be written to a file Home Assistant reads.",
        },
        "file": {
            "type": "string",
            "description": "Config-relative path a new entry would be written to. Present only when `wired`.",
        },
        "reason": {
            "type": "string",
            "description": (
                "Why a create would be refused — byte-identical to the 400 message the create route answers "
                "with. Present only when `wired` is false."
            ),
        },
    },
}
_WG_CONFIG_RESPONSE = {
    "type": "object",
    "properties": {"status": {"type": "string"}, "tunnel": {"type": "string"}},
}
_WG_START_RESPONSE = {
    "type": "object",
    "properties": {
        "status": {"type": "string"},
        "tunnel": {"type": "string"},
    },
}
_WG_STOP_RESPONSE = {
    "type": "object",
    "properties": {"status": {"type": "string"}, "tunnel": {"type": "string"}},
}
_WG_STATUS_RESPONSE = {
    "type": "object",
    "properties": {
        "tunnel": {"type": "string"},
        "state": {"type": "string", "enum": ["active", "inactive"]},
        "interface": {
            "type": "object",
            "properties": {
                "public_key": {"type": "string"},
                "listening_port": {"type": "integer"},
            },
        },
        "peers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "public_key": {"type": "string"},
                    "endpoint": {"type": "string"},
                    "allowed_ips": {"type": "string"},
                    "latest_handshake": {"type": "string"},
                    "latest_handshake_secs": {"type": "integer", "nullable": True},
                    "transfer_rx": {"type": "string"},
                    "transfer_tx": {"type": "string"},
                    "transfer_rx_bytes": {"type": "integer"},
                    "transfer_tx_bytes": {"type": "integer"},
                },
            },
        },
        "monitor": {
            "type": "object",
            "description": "Live dyndns re-resolution monitor state.",
            "properties": {
                "running": {"type": "boolean"},
                "hostnames": {"type": "array", "items": {"type": "string"}},
                "healthy": {"type": "boolean"},
                "resolved": {"type": "object", "additionalProperties": {"type": "string"}},
                "last_check_secs_ago": {"type": "integer", "nullable": True},
                "last_reresolve_secs_ago": {"type": "integer", "nullable": True},
                "attempt": {"type": "integer"},
                "next_retry_secs": {"type": "integer", "nullable": True},
                "last_error": {"type": "string", "nullable": True},
            },
        },
        "ha_forward": {
            "type": "object",
            "description": (
                "Home Assistant's port carried into the tunnel: a tunnel peer reaches HA at an address in "
                '`listening`. `{"running": false}` alone when no forward was started (option `vpn.forward_ha` '
                "off, or the tunnel was not brought up by this add-on)."
            ),
            "properties": {
                "running": {"type": "boolean"},
                "listening": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "`<tunnel-address>:<HA port>` per tunnel address being listened on.",
                },
                "target": {"type": "string", "description": "Where connections go: HA core, `homeassistant:<port>`."},
                "connections_total": {"type": "integer"},
                "connections_active": {"type": "integer"},
                "last_error": {"type": "string", "nullable": True},
            },
        },
        "startup_retry": {
            "type": "object",
            "description": (
                "Only when `state` is `inactive`: whether the add-on is still trying to start this tunnel. With "
                "`vpn.enabled` on, a start that failed on DNS or in `wg-quick up` is repeated with backoff "
                '(5 s up to 5 min) until it works. `{"running": false}` alone when nothing is being retried.'
            ),
            "properties": {
                "running": {"type": "boolean"},
                "attempt": {
                    "type": "integer",
                    "description": "Attempts made so far, the one at add-on start included.",
                },
                "next_retry_secs": {
                    "type": "integer",
                    "nullable": True,
                    "description": "Seconds until the next attempt; null while one is running.",
                },
                "last_error": {"type": "string"},
            },
        },
    },
}
_LOGS_RESPONSE = {
    "type": "object",
    "properties": {
        "entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ts": {"type": "number"},
                    "level": {"type": "string"},
                    "name": {"type": "string"},
                    "message": {
                        "type": "string",
                        "description": "The formatted message; a record logged with an exception carries its "
                        "traceback after a newline.",
                    },
                },
            },
        },
    },
}
_WG_CONFIG_JSON_BODY = {
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {
                    "tunnel_name": {"type": "string", "default": "wg0"},
                    "interface": {
                        "type": "object",
                        "required": ["private_key", "address"],
                        "properties": {
                            "private_key": {"type": "string"},
                            "address": {"type": "string"},
                            "dns": {"type": "string"},
                        },
                    },
                    "peers": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["public_key", "allowed_ips"],
                            "properties": {
                                "public_key": {"type": "string"},
                                "endpoint": {"type": "string"},
                                "allowed_ips": {"type": "string"},
                                "persistent_keepalive": {"type": "integer"},
                            },
                        },
                    },
                },
            },
        },
        "text/plain": {"schema": {"type": "string"}},
    },
    "required": True,
}

# Map of (method, path) -> endpoint metadata
_STATUS_SCHEMA = {
    "type": "object",
    "required": ["version", "supervisor_reachable", "has_ha_cli", "config_writable", "ingress_active", "auth_mode"],
    "properties": {
        "version": {"type": "string"},
        "supervisor_reachable": {"type": "boolean"},
        "has_ha_cli": {"type": "boolean"},
        "config_writable": {"type": "boolean"},
        "ingress_active": {"type": "boolean"},
        "auth_mode": {"type": "string", "enum": ["ingress", "bearer"]},
    },
}

ENDPOINT_META: dict[tuple[str, str], dict[str, object]] = {
    # Health
    ("GET", "/v1/health"): {
        "summary": "Liveness check",
        "tags": ["health"],
        "response_schema": _HEALTH_SCHEMA,
    },
    ("GET", "/v1/status"): {
        "summary": "Companion capability report",
        "description": "Returns version and capability flags. Auth-exempt (same policy as /v1/health).",
        "tags": ["health"],
        "response_schema": _STATUS_SCHEMA,
    },
    # Config files
    ("GET", "/v1/config/files"): {
        "summary": "List YAML config files",
        "tags": ["config"],
        "response_schema": _CONFIG_FILES_SCHEMA,
    },
    ("GET", "/v1/config/file"): {
        "summary": "Read a config file (with optional !include resolution)",
        "description": _CONFIG_FILE_DESC,
        "tags": ["config"],
        "parameters": [
            {"name": "path", "in": "query", "required": True, "schema": {"type": "string"}},
            {"name": "resolve", "in": "query", "required": False, "schema": {"type": "boolean", "default": True}},
        ],
        "response_schema": _CONFIG_FILE_SCHEMA,
    },
    ("GET", "/v1/config/block"): {
        "summary": "Read a specific block from a config file",
        "tags": ["config"],
        "parameters": [
            {"name": "path", "in": "query", "required": True, "schema": {"type": "string"}},
            {
                "name": "id",
                "in": "query",
                "required": True,
                "schema": {"type": "string"},
                "description": (
                    "Block address: `id:` or `alias:` of a direct item in a "
                    "list-rooted file (automations.yaml), a top-level key in a "
                    "mapping-rooted file (scripts.yaml), or — for list-rooted "
                    "files — a zero-based list index, bare (`3`) or bracketed "
                    "(`[3]`) exactly as `ref scan` prints it in path prefixes. "
                    "An id/alias match wins over a bare numeric index (HA's UI "
                    "mints purely numeric automation ids; the bracketed form "
                    "never collides). An out-of-range index is a 404 naming "
                    "the valid range."
                ),
            },
        ],
        "response_schema": _CONFIG_BLOCK_SCHEMA,
    },
    ("PUT", "/v1/config/file"): {
        "summary": "Write a config file (dry-run or apply)",
        "description": _CONFIG_WRITE_DESC,
        "tags": ["config"],
        "parameters": [
            {"name": "path", "in": "query", "required": True, "schema": {"type": "string"}},
            {"name": "dry_run", "in": "query", "required": False, "schema": {"type": "boolean", "default": True}},
            {
                "name": "base_sha256",
                "in": "query",
                "required": False,
                "schema": {"type": "string"},
                "description": _BASE_SHA_PARAM_DESC,
            },
        ],
        "requestBody": {
            "content": {"text/plain": {"schema": {"type": "string"}}},
            "required": True,
        },
        "response_schema": _CONFIG_WRITE_SCHEMA,
    },
    ("DELETE", "/v1/config/file"): {
        "summary": "Move a file or directory into the trash (dry-run or apply)",
        "description": _CONFIG_RM_DESC,
        "tags": ["config"],
        "parameters": [
            {
                "name": "path",
                "in": "query",
                "required": True,
                "schema": {"type": "string"},
                "description": "Config-relative path of a file, directory or symlink. Never the config directory.",
            },
            {"name": "dry_run", "in": "query", "required": False, "schema": {"type": "boolean", "default": True}},
        ],
        "response_schema": _CONFIG_RM_SCHEMA,
    },
    ("GET", "/v1/config/tree"): {
        "summary": "Describe a file or directory subtree: entry count, bytes, the first 20 paths",
        "description": (
            "A read-only walk of one path, for the dry run of `DELETE /v1/config/file` and for reading a move "
            "back (the original path answers 404, the trash batch lists it). Symlinks are not followed. Every "
            "entry is listed, dot-names included, because a move takes them all; `.storage` is never entered "
            "(C-3) and is refused as a path."
        ),
        "tags": ["config"],
        "parameters": [
            {
                "name": "path",
                "in": "query",
                "required": True,
                "schema": {"type": "string"},
                "description": "Config-relative path of a file, directory or symlink. Never the config directory.",
            },
        ],
        "response_schema": _CONFIG_TREE_SCHEMA,
    },
    ("GET", "/v1/config/trash"): {
        "summary": "List the trash: what removals moved, newest first",
        "description": _CONFIG_TRASH_DESC,
        "tags": ["config"],
        "response_schema": _CONFIG_TRASH_SCHEMA,
    },
    ("POST", "/v1/config/trash/restore"): {
        "summary": "Move a trash batch back to its original path (dry-run or apply)",
        "description": _TRASH_RESTORE_DESC,
        "tags": ["config"],
        "requestBody": _TRASH_RESTORE_BODY,
        "response_schema": _TRASH_RESTORE_SCHEMA,
    },
    ("POST", "/v1/config/trash/empty"): {
        "summary": "Delete trash batches and records older than a threshold (dry-run or apply)",
        "description": _TRASH_EMPTY_DESC,
        "tags": ["config"],
        "requestBody": _TRASH_EMPTY_BODY,
        "response_schema": _TRASH_EMPTY_SCHEMA,
    },
    ("DELETE", "/v1/config/block"): {
        "summary": "Remove one YAML key or list item from a file (dry-run or apply)",
        "description": _CONFIG_BLOCK_RM_DESC,
        "tags": ["config"],
        "parameters": [
            {
                "name": "path",
                "in": "query",
                "required": True,
                "schema": {"type": "string"},
                "description": "Config-relative path of the YAML file.",
            },
            {
                "name": "key",
                "in": "query",
                "required": True,
                "schema": {"type": "string"},
                "description": (
                    "The node's address, as `ref scan` prints it: `shell_command.old`, `sensor[0]`, "
                    "`[3].sensor[0]` (a list-rooted file starts with an index)."
                ),
            },
            {"name": "dry_run", "in": "query", "required": False, "schema": {"type": "boolean", "default": True}},
        ],
        "response_schema": _CONFIG_BLOCK_RM_SCHEMA,
    },
    ("GET", "/v1/config/split"): {
        "summary": "List a file's top-level blocks and where each could go",
        "description": _CONFIG_SPLIT_LIST_DESC,
        "tags": ["config"],
        "parameters": [
            {
                "name": "path",
                "in": "query",
                "required": True,
                "schema": {"type": "string"},
                "description": "Config-relative path of the YAML file, usually `configuration.yaml`.",
            },
        ],
        "response_schema": _CONFIG_SPLIT_LIST_SCHEMA,
    },
    ("POST", "/v1/config/split"): {
        "summary": "Move one top-level block into a file of its own (dry-run or apply)",
        "description": _CONFIG_SPLIT_DESC,
        "tags": ["config"],
        "requestBody": _CONFIG_SPLIT_BODY,
        "response_schema": _CONFIG_SPLIT_SCHEMA,
    },
    ("GET", "/v1/config/backups"): {
        "summary": "List the backups of one config file, newest first",
        "description": (
            "The copies every write leaves in `.hactl_backups/` beside the file (C-5), newest first; the newest 10 "
            "are kept. Empty when there is none. The file itself need not exist. Refuses the paths "
            "`PUT /v1/config/file` refuses."
        ),
        "tags": ["config"],
        "parameters": [
            {
                "name": "path",
                "in": "query",
                "required": True,
                "schema": {"type": "string"},
                "description": "Config-relative path of the file the backups are of.",
            },
        ],
        "response_schema": _CONFIG_BACKUPS_SCHEMA,
    },
    ("POST", "/v1/config/backups/restore"): {
        "summary": "Write a backup back over its file (dry-run or apply)",
        "description": _BACKUP_RESTORE_DESC,
        "tags": ["config"],
        "requestBody": _BACKUP_RESTORE_BODY,
        "response_schema": _BACKUP_RESTORE_SCHEMA,
    },
    # Related graph
    ("GET", "/v1/related/entity"): {
        "summary": "Find entities related to an entity from HA config and storage metadata",
        "tags": ["related"],
        "parameters": [
            {"name": "entity_id", "in": "query", "required": True, "schema": {"type": "string"}},
            {"name": "stale", "in": "query", "required": False, "schema": {"type": "boolean", "default": False}},
        ],
        "response_schema": _RELATED_ENTITY_SCHEMA,
    },
    # Reference scan/replace
    ("GET", "/v1/ref/scan"): {
        "summary": "Find every literal reference to a value across the config file graph",
        "tags": ["ref"],
        "parameters": [
            {"name": "target", "in": "query", "required": True, "schema": {"type": "string"}},
            _sources_param(" `entries` covers every config entry: a hit reports only `target` back."),
            _ids_param(),
        ],
        "response_schema": _REF_SCAN_SCHEMA,
    },
    ("GET", "/v1/ref/grep"): {
        "summary": "Search every config file for a substring or pattern (read-only)",
        "description": _REF_GREP_DESC,
        "tags": ["ref"],
        "parameters": [
            {
                "name": "term",
                "in": "query",
                "required": True,
                "schema": {"type": "string"},
                "description": "Substring, or a pattern with `regex=true`. A literal needs at least 2 characters.",
            },
            {
                "name": "regex",
                "in": "query",
                "required": False,
                "schema": {"type": "boolean", "default": False},
                "description": "Read `term` as a Python `re` pattern.",
            },
            {
                "name": "case_sensitive",
                "in": "query",
                "required": False,
                "schema": {"type": "boolean", "default": False},
                "description": "Compare as written instead of after lowercasing.",
            },
            _sources_param(
                " Here `entries` covers the helper domains only (`searched[].scope: helpers`): "
                + ", ".join(sorted(GREP_ENTRY_DOMAINS))
                + ". Those flows keep the whole user input in `options` and ask for no credential; this route "
                "returns the matching text and accepts a regex, and other integrations keep API keys in options."
            ),
            _ids_param(),
        ],
        "response_schema": _REF_GREP_SCHEMA,
    },
    ("GET", "/v1/ref/entities"): {
        "summary": "Enumerate every entity_id-shaped reference across config files",
        "description": _REF_ENTITIES_DESC,
        "tags": ["ref"],
        "parameters": [
            _sources_param(
                " Here `entries` covers the helper domains only (`searched[].scope: helpers`), as on `ref grep`: "
                + ", ".join(sorted(GREP_ENTRY_DOMAINS))
                + ". This route returns every entity-shaped token it finds, and over other integrations' options "
                "that would include fragments of credentials that happen to have the shape."
            ),
        ],
        "response_schema": _REF_ENTITIES_SCHEMA,
    },
    ("POST", "/v1/ref/replace"): {
        "summary": "Rewrite a literal reference across config files (dry-run or apply)",
        "description": (
            "Every whole-token occurrence of `old` is rewritten to `new` in the file it lives in, across "
            "the `!include` graph. Only the bytes of each matching scalar change: its quotes, block style, "
            "escapes and every other line of the file stay exactly as they were. `include_chains` lists "
            "all paths to each changed file in both modes. A shared file is rewritten once. If the "
            "include graph exceeds 20,000 mounts, the request fails with 409 before any write. "
            "The rewritten file is "
            "re-parsed and compared against the intended result before it is written; where they disagree "
            "the file is re-serialized whole instead, and each of its changes carries `reformatted: true`. "
            "`sources` widens the search, never the write: `old` found in an ESPHome node or a config entry's "
            "options is listed in `unwritable` and left as it is (C-19)."
        ),
        "tags": ["ref"],
        "requestBody": _REF_REPLACE_BODY,
        "response_schema": _REF_REPLACE_SCHEMA,
    },
    # Templates
    ("GET", "/v1/config/templates"): {
        "summary": "List all template sensor definitions",
        "description": _typed_read_desc("template", list_shaped=True),
        "tags": ["templates"],
        "response_schema": _TEMPLATE_LIST_SCHEMA,
    },
    ("GET", "/v1/config/template"): {
        "summary": "Get single template definition",
        "description": (
            "For a trigger-based entry, `content` is the whole block (trigger + entity) so the "
            "trigger is visible; otherwise it is the entity item. "
            "The `unique_id` is searched in every file the listing reads (C-15); 409 if two declare it."
        ),
        "tags": ["templates"],
        "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "string"}}],
        "response_schema": _TEMPLATE_SCHEMA,
    },
    ("PUT", "/v1/config/template"): {
        "summary": "Update template definition",
        "description": _typed_write_desc("template"),
        "tags": ["templates"],
        "parameters": [
            {"name": "id", "in": "query", "required": True, "schema": {"type": "string"}},
            {"name": "dry_run", "in": "query", "required": False, "schema": {"type": "boolean", "default": True}},
        ],
        "requestBody": {
            "content": {"text/plain": {"schema": {"type": "string"}}},
            "required": True,
        },
        "response_schema": _WRITE_RESULT_SCHEMA,
    },
    ("POST", "/v1/config/template"): {
        "summary": "Create a new template entry",
        "description": (
            "Refuses with 400 unless `configuration.yaml` has a top-level `template:` key "
            "(or a labelled `template <label>:` key) that `!include`s a file — without it "
            "Home Assistant never reads `template.yaml` and the new entry would be written and "
            "ignored. The entry is written to the file the include names, not to `template.yaml` "
            "by convention. "
            "Body is either a bare entity item or a full block (declares any template entity "
            "domain — `sensor:`, `number:`, `select:`, `button:`, `weather:`, … — optionally with "
            "block-level `triggers:`/`actions:`/`conditions:`); a full block is how trigger-based "
            "and multi-domain entries are created. Either way the entry is appended as its own new "
            "top-level list item — a bare item gets a fresh state-based block for `domain` and is "
            "never merged into a pre-existing block, because Home Assistant drops a whole "
            "top-level item when any one entity in it fails validation, which would take the "
            "user's own entities in that block down with it. A bare item carrying a block-level "
            "trigger key is rejected (400)."
        ),
        "tags": ["templates"],
        "parameters": [
            {
                "name": "domain",
                "in": "query",
                "required": False,
                "description": (
                    "domain for a bare entity item (any template entity domain; "
                    "default sensor); ignored for a full block"
                ),
                "schema": {**_template_entity_domain_schema(), "default": "sensor"},
            },
        ],
        "requestBody": {
            "content": {"text/plain": {"schema": {"type": "string"}}},
            "required": True,
        },
        "response_schema": _CREATED_TEMPLATE_SCHEMA,
        "response_status": 201,
    },
    ("DELETE", "/v1/config/template"): {
        "summary": "Delete template sensor",
        "description": _typed_write_desc("template"),
        "tags": ["templates"],
        "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "string"}}],
        "response_schema": _RELOAD_RESULT_SCHEMA,
    },
    # Scripts
    ("GET", "/v1/config/scripts"): {
        "summary": "List all script definitions",
        "description": _typed_read_desc("script", list_shaped=False),
        "tags": ["scripts"],
        "response_schema": _SCRIPT_LIST_SCHEMA,
    },
    ("GET", "/v1/config/script"): {
        "summary": "Get single script definition",
        "description": (
            "The script key is searched in every file the listing reads (C-15); 409 if two files define it."
        ),
        "tags": ["scripts"],
        "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "string"}}],
        "response_schema": _SCRIPT_SCHEMA,
    },
    ("PUT", "/v1/config/script"): {
        "summary": "Update script definition",
        "description": _typed_write_desc("script"),
        "tags": ["scripts"],
        "parameters": [
            {"name": "id", "in": "query", "required": True, "schema": {"type": "string"}},
            {"name": "dry_run", "in": "query", "required": False, "schema": {"type": "boolean", "default": True}},
        ],
        "requestBody": {
            "content": {"text/plain": {"schema": {"type": "string"}}},
            "required": True,
        },
        "response_schema": _WRITE_RESULT_SCHEMA,
    },
    ("POST", "/v1/config/script"): {
        "summary": "Create new script",
        "description": (
            "Refuses with 400 unless `configuration.yaml` has a top-level `script:` key "
            "(or a labelled `script <label>:` key) that `!include`s a file — without it "
            "Home Assistant never reads `scripts.yaml` and the new entry would be written and "
            "ignored. The entry is written to the file the include names, not to `scripts.yaml` "
            "by convention. "
        ),
        "tags": ["scripts"],
        "requestBody": {
            "content": {"text/plain": {"schema": {"type": "string"}}},
            "required": True,
        },
        "response_schema": _CREATED_SCRIPT_SCHEMA,
        "response_status": 201,
    },
    ("DELETE", "/v1/config/script"): {
        "summary": "Delete script",
        "description": _typed_write_desc("script"),
        "tags": ["scripts"],
        "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "string"}}],
        "response_schema": _RELOAD_RESULT_SCHEMA,
    },
    # Automations
    ("GET", "/v1/config/automations"): {
        "summary": "List all automation definitions",
        "description": _typed_read_desc("automation", list_shaped=True),
        "tags": ["automations"],
        "response_schema": _AUTOMATION_LIST_SCHEMA,
    },
    ("GET", "/v1/config/automation"): {
        "summary": "Get single automation definition",
        "description": (
            "Searches every file the listing reads (C-15). `id` in the answer is the resolved automation's "
            'config id (`""` when it has none), not an echo of the reference: a client proves it holds a '
            "config id by the answer carrying that very id."
        ),
        "tags": ["automations"],
        "parameters": [_automation_ref_param()],
        "response_schema": _AUTOMATION_SCHEMA,
    },
    ("PUT", "/v1/config/automation"): {
        "summary": "Update automation definition",
        "description": _typed_write_desc("automation"),
        "tags": ["automations"],
        "parameters": [
            _automation_ref_param(),
            {"name": "dry_run", "in": "query", "required": False, "schema": {"type": "boolean", "default": True}},
        ],
        "requestBody": {
            "content": {"text/plain": {"schema": {"type": "string"}}},
            "required": True,
        },
        "response_schema": _WRITE_RESULT_SCHEMA,
    },
    ("POST", "/v1/config/automation"): {
        "summary": "Create new automation",
        "description": (
            "Refuses with 400 unless `configuration.yaml` has a top-level `automation:` key "
            "(or a labelled `automation <label>:` key) that `!include`s a file — without it "
            "Home Assistant never reads `automations.yaml` and the new entry would be written and "
            "ignored. The entry is written to the file the include names, not to `automations.yaml` "
            "by convention. "
        ),
        "tags": ["automations"],
        "requestBody": {
            "content": {"text/plain": {"schema": {"type": "string"}}},
            "required": True,
        },
        "response_schema": _CREATED_AUTOMATION_SCHEMA,
        "response_status": 201,
    },
    ("DELETE", "/v1/config/automation"): {
        "summary": "Delete automation",
        "description": _typed_write_desc("automation"),
        "tags": ["automations"],
        "parameters": [_automation_ref_param()],
        "response_schema": _RELOAD_RESULT_SCHEMA,
    },
    # Helpers
    ("GET", "/v1/config/helpers"): {
        "summary": "List all helpers",
        "tags": ["helpers"],
        "parameters": [
            {"name": "domain", "in": "query", "required": False, "schema": _helper_domain_schema()},
        ],
        "description": (
            "Reads every file Home Assistant reads for the domain, in its order: the `!include` target, the "
            "domain written out inline in `configuration.yaml`, each `*.yaml` under an "
            "`!include_dir_merge_named`/`!include_dir_merge_list` directory (walked recursively), and any "
            "package file reached through `homeassistant: packages:`. `!include_dir_named` and "
            "`!include_dir_list` are not resolved — there an entry's identity comes from the file rather "
            "than from the document — and the domain reads as unwired."
        ),
        "response_schema": _HELPER_LIST_SCHEMA,
    },
    ("GET", "/v1/config/helper"): {
        "summary": "Get single helper definition",
        "description": (
            "Resolves both sources by every form either prints (D-14): a YAML helper by its key, "
            "`<domain>.<key>`, or the entity_id the entity registry holds for it (a renamed one), and a "
            "storage-backed helper (created in the Home Assistant UI) by its entity_id, its collection id, "
            "or `<domain>.<collection id>`. "
            "`input_button` is readable here although it has no YAML form. 409 if a bare id is ambiguous "
            "across storage domains. The YAML search covers every wiring the listing covers, including a "
            "domain written out inline in `configuration.yaml` and one arriving through a package."
        ),
        "tags": ["helpers"],
        "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "string"}}],
        "response_schema": _HELPER_SCHEMA,
    },
    ("POST", "/v1/config/helper"): {
        "summary": "Create new helper",
        "description": (
            "Refuses with 400 unless `configuration.yaml` has a top-level `<domain>:` key "
            "(or a labelled `<domain> <label>:` key) that `!include`s a file — without it Home Assistant "
            "never reads `<domain>.yaml` and the new helper would be written and ignored. The helper is "
            "written to the file the include names, not to `<domain>.yaml` by convention."
        ),
        "tags": ["helpers"],
        "parameters": [
            {"name": "domain", "in": "query", "required": True, "schema": _helper_domain_schema()},
        ],
        "requestBody": {
            "content": {"application/json": {"schema": {"type": "object"}}},
            "required": True,
        },
        "response_schema": _CREATED_HELPER_SCHEMA,
        "response_status": 201,
    },
    ("PUT", "/v1/config/helper"): {
        "summary": "Update helper definition",
        "description": (
            "Edits the entry in place, wherever the read path found it. 409 if that file keeps the helper "
            "under a key rather than at its root — a domain written out inline in `configuration.yaml`, or "
            "one arriving through a package: the entry is real and readable, and splicing a single entry is "
            "only safe at a document's root. The refusal names the file; `PUT /v1/config/file` writes it. "
            "409 also for a storage-backed helper, which has no YAML definition to change."
        ),
        "tags": ["helpers"],
        "parameters": [
            {"name": "id", "in": "query", "required": True, "schema": {"type": "string"}},
            {"name": "domain", "in": "query", "required": False, "schema": _helper_domain_schema()},
        ],
        "requestBody": {
            "content": {"application/json": {"schema": {"type": "object"}}},
            "required": True,
        },
        "response_schema": _RELOAD_RESULT_SCHEMA,
    },
    ("DELETE", "/v1/config/helper"): {
        "summary": "Delete helper (dry-run or apply)",
        "description": _HELPER_DELETE_DESC,
        "tags": ["helpers"],
        "parameters": [
            {
                "name": "id",
                "in": "query",
                "required": True,
                "schema": {"type": "string"},
                "description": (
                    "The helper's key, `<domain>.<key>`, or the entity_id the entity registry holds for it."
                ),
            },
            {"name": "domain", "in": "query", "required": False, "schema": _helper_domain_schema()},
            {
                "name": "preview",
                "in": "query",
                "required": False,
                "schema": {"type": "boolean", "default": False},
                "description": (
                    "true: every check the delete makes, nothing written; the answer names the file and, for "
                    "a helper kept under a key, the lines. Not `dry_run`: this is an entry delete, which "
                    "applies when asked (C-4), and a client older than the parameter sends a plain DELETE "
                    "and means it. Only `true`/`1`/`yes`/`on` previews; any other value is a 400."
                ),
            },
        ],
        "response_schema": _HELPER_DELETE_SCHEMA,
    },
    # Config layout probe
    ("GET", "/v1/config/wiring"): {
        "summary": "Would a create for this domain reach a file Home Assistant reads?",
        "description": (
            "The C-10 include-wiring check, exposed read-only so a client can preview a create without "
            "attempting it. Answers 200 either way: `wired: true` with the `file` a new entry would go to, or "
            "`wired: false` with the `reason` — the exact text the create route refuses with, so a dry run can "
            "fail with the same explanation as the confirmed run. Accepts the domains that have a create "
            "route: automation, script, template and the YAML helper domains."
        ),
        "tags": ["config"],
        "parameters": [
            {"name": "domain", "in": "query", "required": True, "schema": {"type": "string"}},
        ],
        "response_schema": _WIRING_SCHEMA,
    },
    # HA core API
    ("POST", "/v1/ha/reload/{domain}"): {
        "summary": "Reload an HA integration domain",
        "tags": ["ha"],
        "parameters": [
            {"name": "domain", "in": "path", "required": True, "schema": {"type": "string"}},
        ],
        "response_schema": _RELOAD_SCHEMA,
    },
    ("POST", "/v1/ha/check-config"): {
        "summary": "Validate HA configuration via the core API",
        "tags": ["ha"],
        "response_schema": _CHECK_CONFIG_SCHEMA,
    },
    # WireGuard
    ("POST", "/v1/wireguard/config"): {
        "summary": "Push WireGuard tunnel configuration",
        "tags": ["wireguard"],
        "parameters": [
            {"name": "tunnel", "in": "query", "required": False, "schema": {"type": "string", "default": "wg0"}},
        ],
        "requestBody": _WG_CONFIG_JSON_BODY,
        "response_schema": _WG_CONFIG_RESPONSE,
    },
    ("POST", "/v1/wireguard/start"): {
        "summary": "Start a WireGuard tunnel",
        "tags": ["wireguard"],
        "parameters": [
            {"name": "tunnel", "in": "query", "required": False, "schema": {"type": "string", "default": "wg0"}},
        ],
        "response_schema": _WG_START_RESPONSE,
    },
    ("POST", "/v1/wireguard/stop"): {
        "summary": "Stop a WireGuard tunnel",
        "tags": ["wireguard"],
        "parameters": [
            {"name": "tunnel", "in": "query", "required": False, "schema": {"type": "string", "default": "wg0"}},
        ],
        "response_schema": _WG_STOP_RESPONSE,
    },
    ("GET", "/v1/wireguard/status"): {
        "summary": "Get WireGuard tunnel status",
        "tags": ["wireguard"],
        "parameters": [
            {"name": "tunnel", "in": "query", "required": False, "schema": {"type": "string", "default": "wg0"}},
        ],
        "response_schema": _WG_STATUS_RESPONSE,
    },
    # Logs
    ("GET", "/v1/logs"): {
        "summary": "Query recent companion log records from the in-memory ring buffer",
        "tags": ["logs"],
        "parameters": [
            {"name": "component", "in": "query", "required": False, "schema": {"type": "string"}},
            {"name": "level", "in": "query", "required": False, "schema": {"type": "string"}},
            {"name": "since", "in": "query", "required": False, "schema": {"type": "string"}},
            {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer"}},
        ],
        "response_schema": _LOGS_RESPONSE,
    },
}


def generate_spec() -> dict[str, object]:
    """Generate a full OpenAPI 3.0 spec dict from the ENDPOINT_META map."""
    paths: dict[str, dict[str, object]] = {}

    for (method, path), meta in ENDPOINT_META.items():
        openapi_path = path
        if openapi_path not in paths:
            paths[openapi_path] = {}

        status = str(meta.get("response_status", 200))
        operation: dict[str, object] = {
            "summary": meta.get("summary", ""),
            "tags": meta.get("tags", []),
            "responses": {
                status: {
                    "description": "Successful response",
                    "content": {"application/json": {"schema": meta.get("response_schema", {})}},
                },
                # Every operation can return the shared JSON error envelope.
                "4XX": {"$ref": "#/components/responses/Error"},
                "5XX": {"$ref": "#/components/responses/Error"},
            },
        }

        if "description" in meta:
            operation["description"] = meta["description"]
        if "parameters" in meta:
            operation["parameters"] = meta["parameters"]
        if "requestBody" in meta:
            operation["requestBody"] = meta["requestBody"]

        paths[openapi_path][method.lower()] = operation

    return {
        "openapi": "3.0.3",
        "info": {
            "title": "hactl-companion API",
            "version": __version__,
            "description": (
                "YAML file access API for Home Assistant. "
                "Provides structured CRUD for templates, scripts, and automations, "
                "plus raw config file read/write with !include resolution.\n\n"
                "The API is additive-only: a released route, query parameter or response field is never removed, "
                "renamed or retyped, and a parameter's default never changes meaning. A query parameter an operation "
                "does not declare is refused with 400, naming it and the parameters the operation accepts (D-19). "
                "Every error is the JSON envelope below; a config file that is not valid YAML, or whose top level is "
                "the wrong type, is 422 on every operation (D-23)."
            ),
        },
        "servers": [{"url": "/", "description": "HA Ingress"}],
        "paths": paths,
        "components": {
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                },
            },
            "schemas": {
                "Error": {
                    "type": "object",
                    "required": ["error"],
                    "properties": {
                        "error": {
                            "type": "object",
                            "required": ["code", "message"],
                            "properties": {
                                "code": {"type": "integer", "description": "HTTP status code"},
                                "message": {"type": "string"},
                            },
                        },
                    },
                },
            },
            "responses": {
                "Error": {
                    "description": "Error response (JSON envelope)",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
                },
            },
        },
        "security": [{"bearerAuth": []}],
    }


def write_spec(output_path: str = "openapi/companion-v1.yaml") -> None:
    """Generate and write the OpenAPI spec to a YAML file."""
    from pathlib import Path

    from ruamel.yaml import YAML

    spec = generate_spec()
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    y = YAML()
    y.default_flow_style = False
    with open(out, "w", encoding="utf-8") as f:
        y.dump(spec, f)


#: The README's API table sits between these two lines; ``make readme`` rewrites what is between them (D-30).
README_TABLE_START = "<!-- api-table:start (generated from ENDPOINT_META by `make readme`; do not edit) -->"
README_TABLE_END = "<!-- api-table:end -->"


def api_table_markdown() -> str:
    """The README's API table: every route in ``ENDPOINT_META``, its summary, and whether it writes config files.

    "Writes files" is the write lock's own answer (``writelock.writes_files``,
    C-22), so the table cannot call a route read-only that the lock treats as a
    write.
    """
    from companion.writelock import writes_files

    lines = ["| Method | Endpoint | Summary | Writes files |", "|--------|----------|---------|--------------|"]
    for (method, path), meta in ENDPOINT_META.items():
        summary = str(meta.get("summary", "")).replace("|", "\\|")
        writes = "yes" if writes_files(method, path) else ""
        lines.append(f"| {method} | `{path}` | {summary} | {writes} |")
    return "\n".join(lines) + "\n"


def readme_with_table(readme: str) -> str:
    """``readme`` with the text between the table markers replaced by :func:`api_table_markdown`."""
    start = readme.index(README_TABLE_START) + len(README_TABLE_START)
    end = readme.index(README_TABLE_END, start)
    return readme[:start] + "\n\n" + api_table_markdown() + "\n" + readme[end:]


def write_readme(path: str = "README.md") -> None:
    """Regenerate the README's API table in place (``make readme``)."""
    from pathlib import Path

    from companion.atomicio import atomic_write

    target = Path(path)
    atomic_write(target, readme_with_table(target.read_text(encoding="utf-8")))


if __name__ == "__main__":
    write_spec()
