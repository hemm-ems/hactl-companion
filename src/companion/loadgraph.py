"""Which files Home Assistant loads, and how: the question a removal has to answer first.

``refscan.iter_config_trees`` walks the same ``!include`` graph, but answers a
different question ("which files hold config?") and answers it with resolved
paths only. A removal needs two things that walk throws away:

* **How a file was reached.** A file named by a plain ``!include`` is a hard
  dependency: Home Assistant fails to load the config when it is missing, so
  ``DELETE /v1/config/file`` refuses it outright (C-15, the write half refuses
  rather than following the read). A member of an ``!include_dir_*`` tree is a
  soft one: Home Assistant silently stops loading it, which may or may not
  leave a valid config, so the removal is validated with ``check_config`` and
  undone on failure.
* **The path as written.** Home Assistant resolves an include relative to the
  including file's *name* (``os.path.dirname(loader.get_name())``), never its
  real path. With ``sensor: !include link.yaml`` and ``link.yaml`` a symlink to
  ``sensors.yaml``, the resolved walk records ``sensors.yaml`` alone, and
  moving ``link.yaml`` (which ``DELETE`` does, as the link) would break the
  include unnoticed. So every path is recorded twice, as written and resolved.

A file the walk cannot parse contributes no edges: Home Assistant cannot parse
it either, so nothing it names is loaded today. The one exception is
``configuration.yaml`` itself — unparseable, it names nothing, every other file
would look unloaded and be moved unvalidated, so the walk refuses instead.
"""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from companion.includes import CONFIGURATION_FILE, Hop, Visit, WalkObserver, inside, walk
from companion.pathguard import is_denied

_ROOT_INCLUDER = "Home Assistant"


class GraphUnreadableError(Exception):
    """``configuration.yaml`` cannot be read, so which files it loads is unknown."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        # The answer reads this, never ``str(exc)``: a message this module wrote, not a traceback.
        self.reason = message


@dataclass
class LoadGraph:
    """Absolute paths (as written and resolved) → the config-relative file that names them."""

    plain: dict[str, str] = field(default_factory=dict)
    members: dict[str, str] = field(default_factory=dict)
    dir_roots: dict[str, str] = field(default_factory=dict)

    def plain_under(self, path: str) -> tuple[str, str] | None:
        """A plain-include target at or below ``path``, with its includer, or None."""
        return _first_under(self.plain, path)

    def loads_under(self, path: str) -> bool:
        """True if an ``!include_dir_*`` member or directory is at or below ``path``."""
        return _first_under(self.members, path) is not None or _first_under(self.dir_roots, path) is not None

    def would_load(self, path: str, entries: list[str]) -> bool:
        """True if Home Assistant would load ``path`` or one of its ``entries`` were they there (a restore).

        :meth:`loads_under` sees only what exists: a member in the trash is no
        member. Here a plain ``!include`` names it (recorded whether or not the
        target exists), or it is a file an ``!include_dir_*`` directory above it
        would select: ``*.yaml``, no dot-name on the way down, not
        ``secrets.yaml`` (:func:`companion.includes.dir_members`'s selection).
        """
        if self.plain_under(path) is not None or self.loads_under(path):
            return True
        for entry in entries:
            for directory in self.dir_roots:
                prefix = directory + os.sep
                if not entry.startswith(prefix):
                    continue
                parts = entry[len(prefix) :].split(os.sep)
                if any(part.startswith(".") for part in parts):
                    continue
                if fnmatch.fnmatchcase(parts[-1], "*.yaml") and not is_denied(parts[-1]):
                    return True
        return False


def _first_under(table: dict[str, str], path: str) -> tuple[str, str] | None:
    prefix = path + os.sep
    for candidate in sorted(table):
        if candidate == path or candidate.startswith(prefix):
            return candidate, table[candidate]
    return None


def _record(table: dict[str, str], root: str, lexical: str, includer: str) -> None:
    """Record ``lexical`` and its resolved form (both inside ``root``: the walk only reports those)."""
    real = inside(root, lexical)
    if real is None:
        return
    table.setdefault(lexical, includer)
    table.setdefault(real, includer)


class _GraphObserver(WalkObserver):
    """Fills the three tables from the walk's edges: plain targets, directory roots, members."""

    def __init__(self, root: str, graph: LoadGraph) -> None:
        self._root = root
        self._graph = graph

    def edge(self, includer: Visit, tag: str, path: tuple[Any, ...], target: str, members: list[str]) -> None:
        location = os.path.relpath(includer.lexical, self._root)
        if tag == "!include":
            _record(self._graph.plain, self._root, target, location)
            return
        _record(self._graph.dir_roots, self._root, target, location)
        for member in members:
            _record(self._graph.members, self._root, member, location)


def _parser(entry: str, what: str, outcome: str) -> Any:
    """Parse with the plain loader (HA refuses a tagged merge key); only ``configuration.yaml`` may not fail.

    A file the walk cannot parse contributes no edges: Home Assistant cannot
    parse it either, so nothing it names is loaded today. ``configuration.yaml``
    unparseable names nothing, every other file would look unloaded and be moved
    unvalidated, so the walk refuses instead.
    """
    yaml = YAML()

    def parse(visit: Visit) -> Any:
        try:
            with open(visit.real, encoding="utf-8") as stream:
                return yaml.load(stream)
        except (YAMLError, UnicodeDecodeError, OSError) as exc:
            if visit.lexical == entry:
                msg = (
                    f"{CONFIGURATION_FILE} cannot be read ({exc.__class__.__name__}), so {what} cannot be known; "
                    f"nothing is {outcome} until it can"
                )
                raise GraphUnreadableError(msg) from exc
            return None

    return parse


def load_graph(base: str | Path) -> LoadGraph:
    """Walk ``configuration.yaml``'s include graph, recording how each file is reached.

    :func:`companion.includes.walk`, each file once. An include tag this build
    does not implement raises
    :class:`~companion.includes.UnknownIncludeTagError`, which every route
    answers as 400 (C-11): a graph with a hole in it would make a loaded file
    look unloaded.
    """
    root = os.path.realpath(base)
    graph = LoadGraph()
    entry = os.path.join(root, CONFIGURATION_FILE)
    graph.plain[entry] = _ROOT_INCLUDER
    parse = _parser(entry, "which files Home Assistant loads", "removed")
    for _visit, _tree in walk(root, parse, observer=_GraphObserver(root, graph)):
        pass
    return graph


# ---------------------------------------------------------------------------
# Mounts: where each loaded file's content sits in the config Home Assistant builds (D-11)
# ---------------------------------------------------------------------------

#: A config with more mounts than this is refused rather than walked: an include graph that
#: large is a loop the cycle check missed or a tree nobody hand-maintains.
MAX_MOUNTS = 20_000


def check_mount_count(count: int) -> None:
    """Bound walks that visit shared files once per include chain."""
    if count > MAX_MOUNTS:
        raise GraphUnreadableError(
            f"the include graph mounts more than {MAX_MOUNTS:,} files; it is not walked, so nothing is changed"
        )


@dataclass(frozen=True)
class Mount:
    """One place Home Assistant loads a file: its content sits at ``prefix`` in the merged config.

    ``prefix`` holds the keys and indices from the root of the config Home
    Assistant builds to where the file's content lands; ``via`` the include
    nodes that put it there, outermost first. A file included twice has two
    mounts. ``!include`` and the ``*_merge_*`` tags put the content at the
    include node's own position, ``!include_dir_named`` one level down under the
    member's file stem, ``!include_dir_list`` one level down at its index.
    """

    file: str
    prefix: tuple[Any, ...]
    via: tuple[Hop, ...]


def load_mounts(base: str | Path) -> tuple[list[Mount], dict[str, Any]]:
    """Every mount, in load order, and each mounted file's unresolved tree (None when it does not parse).

    The walk :func:`load_graph` makes, keeping what that one drops: the position
    each file's content takes. A file that does not parse is mounted (Home
    Assistant reads it, and fails there) but names nothing; an unparseable
    ``configuration.yaml`` raises :class:`GraphUnreadableError`, as there. A
    cycle is cut where a file would include itself again.
    """
    root = os.path.realpath(base)
    entry = os.path.join(root, CONFIGURATION_FILE)
    trees: dict[str, Any] = {}
    mounts: list[Mount] = []
    read = _parser(entry, "what Home Assistant loads", "changed")

    def parse(visit: Visit) -> Any:
        trees[visit.real] = read(visit)
        return trees[visit.real]

    def count(visit: Visit) -> None:
        mounts.append(Mount(visit.real, visit.prefix, visit.via))
        check_mount_count(len(mounts))

    for _visit, _tree in walk(root, parse, once=False, on_visit=count):
        pass
    return mounts, trees
