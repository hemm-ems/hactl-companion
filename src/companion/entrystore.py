"""One entry store per config domain: read, locate the create target, refuse, diff, save, reload (D-29).

The automation, script, template and helper routes each wrote the same
pipeline out: read the domain everywhere Home Assistant reads it (C-15), parse
the one file a create may append to (C-10), refuse a splice the file cannot
take (D-25), render the dry-run diff, splice the entry back
(:func:`companion.surgical.save_entry`: a backup, then ``atomic_write``, C-5,
C-14, C-22) and reload the domain. That pipeline lives here; what differs per
family — how an id is resolved, the template block rules, storage helpers —
stays in the route.

A store does not take the write lock. Every route that writes a file already
holds it for its whole handler (``writelock``, D-18), and a store is only used
inside those handlers.
"""

from __future__ import annotations

import difflib
import os
from io import StringIO
from pathlib import Path
from typing import Any

from aiohttp import web
from ruamel.yaml import YAML

from companion import core_api
from companion.config_errors import ConfigShapeError, config_location, parse_config
from companion.surgical import Edit, read_source, save_entry
from companion.wiring import DomainFile, LoadedFile, load_domain, readable_domain_files, require_wired_target
from companion.wiring import refuse_unwritable as _refuse_unwritable


class EntryStore:
    """A domain's entries on disk.

    ``shape`` is the collection type (``list`` for automations and templates,
    ``dict`` for scripts and helpers). ``lenient`` is the helper routes' read
    (D-27): an include the read does not follow is skipped rather than refused,
    a keyed node that is not a mapping reads as empty, and a create target that
    does not exist yet is an empty collection rather than a 404.
    """

    def __init__(self, domain: str, conventional_file: str, shape: type, yaml_: YAML, *, lenient: bool = False) -> None:
        self.domain = domain
        self.conventional_file = conventional_file
        self.shape = shape
        self.yaml = yaml_
        self.lenient = lenient

    def _shape_name(self) -> str:
        return "list" if self.shape is list else "mapping"

    def load(self, base: str) -> list[LoadedFile]:
        """Every file holding the domain's entries, parsed, wherever Home Assistant reads them (C-15)."""
        if not self.lenient:
            return load_domain(base, self.domain, self.conventional_file, self.shape, self.yaml)
        loaded: list[LoadedFile] = []
        for entry in readable_domain_files(base, self.domain, self.conventional_file):
            document, entries, source = self._read_lenient(base, entry)
            loaded.append(LoadedFile(entry, document, entries, source))
        return loaded

    def _read_lenient(self, base: str, entry: DomainFile) -> tuple[Any, Any, str]:
        """One file the lenient read lists: an absent file is empty; a keyed node that is not ``shape`` too."""
        if not entry.path.is_file():
            return self.shape(), self.shape(), ""
        source = read_source(base, entry.path)
        location = config_location(base, entry.path)
        document = parse_config(self.yaml, source, location)  # a YAML error is a 422 naming the file (D-23)
        if document is None:
            document = self.shape()
        if entry.key_path:
            node: Any = document
            for key in entry.key_path:
                node = node.get(key) if isinstance(node, dict) else None
            return document, node if isinstance(node, self.shape) else self.shape(), source
        if not isinstance(document, self.shape):
            raise ConfigShapeError(location, self._shape_name())
        return document, document, source

    def create_target(self, base: str, target: Path | None = None) -> tuple[Any, Path, str]:
        """The one file a create appends to, parsed: ``(document, path, source)`` (C-10).

        Wired (or the conventional file, if nothing wires the domain), or 400
        explaining why not; ``target`` is that answer when the route asked for
        it already (the helper create refuses an unwired domain before it reads
        the body). The source text travels with the parsed document: a
        write rewrites only the entry it was asked to change
        (:mod:`companion.surgical`), which needs the exact bytes the tree was
        parsed from, not a second, later read of the file.
        """
        if target is None:
            target = require_wired_target(base, self.domain, self.conventional_file)
        if not target.is_file():
            if self.lenient:
                return self.shape(), target, ""
            raise web.HTTPNotFound(text=f"File not found: {target.name}")
        source = read_source(base, target)
        location = config_location(base, target)
        document = parse_config(self.yaml, source, location)  # a YAML error is a 422 naming the file (D-23)
        if document is None:
            document = self.shape()
        if not isinstance(document, self.shape):
            raise ConfigShapeError(location, self._shape_name())
        return document, target, source

    def refuse_unwritable(self, base: str, entry: DomainFile, what: str) -> None:
        """409 naming the file when ``entry`` cannot take a single-entry splice (C-15, D-25)."""
        _refuse_unwritable(entry, base, what, self.domain, self.conventional_file)

    def diff(self, old: Any, new: Any, label: str) -> str:
        """The dry-run answer's diff: ``old`` and ``new`` dumped, ``a/<label>`` against ``b/<label>``."""
        old_stream = StringIO()
        self.yaml.dump(old, old_stream)
        new_stream = StringIO()
        self.yaml.dump(new, new_stream)
        return "".join(
            difflib.unified_diff(
                old_stream.getvalue().splitlines(keepends=True),
                new_stream.getvalue().splitlines(keepends=True),
                fromfile=f"a/{label}",
                tofile=f"b/{label}",
            )
        )

    def save(self, base: str, path: Path, document: Any, source: str, edit: Edit) -> bool:
        """Splice the one edited entry back (C-14): a backup, then ``atomic_write`` (C-5, C-22); True if surgical."""
        return save_entry(base, path, document, source, edit, self.yaml)

    async def reload(self, domain: str | None = None) -> core_api.ServiceResult:
        """Ask Home Assistant to reload the domain."""
        return await core_api.reload_domain(domain or self.domain)


def rel(base: str, path: Path) -> str:
    """``path`` relative to the config directory, resolved, as an answer names a file."""
    return os.path.relpath(path.resolve(), Path(base).resolve())
