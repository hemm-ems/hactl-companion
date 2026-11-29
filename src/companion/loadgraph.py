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
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from companion.pathguard import is_denied, is_denied_path
from companion.refscan import include_tag
from companion.wiring import CONFIGURATION_FILE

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
        ``secrets.yaml`` (:func:`_dir_members`'s selection).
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


def _inside(root: str, path: str) -> str | None:
    """``path`` resolved, if it lies inside ``root``; else None.

    Include targets come from user-authored YAML, so they are untrusted input
    (C-3). The check is the ``realpath`` + ``startswith`` shape CodeQL models.
    """
    real = os.path.realpath(path)
    if not real.startswith(root):
        return None
    if real != root and not real.startswith(root + os.sep):
        return None
    return real


def _record(table: dict[str, str], root: str, lexical: str, includer: str) -> str | None:
    """Record ``lexical`` and its resolved form; return the resolved one if inside ``root``."""
    real = _inside(root, lexical)
    if real is None:
        return None
    table.setdefault(lexical, includer)
    table.setdefault(real, includer)
    return real


def _dir_members(root: str, directory: str) -> list[str]:
    """What an ``!include_dir_*`` loads from ``directory``, as Home Assistant names them.

    The same selection as :func:`companion.yaml_resolver.include_dir_files`
    (recursive, dot-names skipped, ``*.yaml`` only, ``secrets.yaml`` skipped),
    proven against a live instance by ``tests/integration/test_include_dir_oracle.py``,
    but joined from the directory *as written*, as Home Assistant joins them.
    """
    real = _inside(root, directory)
    if real is None or not os.path.isdir(real):
        return []
    found: list[str] = []
    for walk_root, dirs, files in os.walk(directory):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        found.extend(
            os.path.join(walk_root, name)
            for name in sorted(files)
            if not name.startswith(".") and fnmatch.fnmatchcase(name, "*.yaml") and not is_denied(name)
        )
    return found


def _include_nodes(node: Any) -> list[tuple[str, str]]:
    """Every ``(tag, raw target)`` in an unresolved tree, in document order."""
    found: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for child in node.values():
            found.extend(_include_nodes(child))
    elif isinstance(node, list):
        for child in node:
            found.extend(_include_nodes(child))
    else:
        tagged = include_tag(node)
        if tagged is not None:
            found.append(tagged)
    return found


def load_graph(base: str | Path) -> LoadGraph:
    """Walk ``configuration.yaml``'s include graph, recording how each file is reached.

    An include tag this build does not implement raises
    :class:`~companion.yaml_resolver.UnknownIncludeTagError` (via
    :func:`companion.refscan.include_tag`), which every route answers as 400
    (C-11): a graph with a hole in it would make a loaded file look unloaded.
    """
    root = os.path.realpath(base)
    graph = LoadGraph()
    entry = os.path.join(root, CONFIGURATION_FILE)
    graph.plain[entry] = _ROOT_INCLUDER
    yaml = YAML()
    seen: set[str] = set()
    queue: deque[str] = deque([entry])

    while queue:
        lexical = queue.popleft()
        real = _inside(root, lexical)
        if real is None or real in seen or not os.path.isfile(real):
            continue
        seen.add(real)
        if is_denied_path(Path(real), Path(root)):
            continue
        location = os.path.relpath(lexical, root)
        try:
            with open(real, encoding="utf-8") as stream:
                data = yaml.load(stream)
        except (YAMLError, UnicodeDecodeError, OSError) as exc:
            if lexical == entry:
                msg = (
                    f"{CONFIGURATION_FILE} cannot be read ({exc.__class__.__name__}), so which files Home "
                    f"Assistant loads cannot be known; nothing is removed until it can"
                )
                raise GraphUnreadableError(msg) from exc
            continue
        context = os.path.dirname(lexical)
        for tag, raw in _include_nodes(data):
            target = os.path.normpath(os.path.join(context, raw))
            if tag == "!include":
                if _record(graph.plain, root, target, location) is not None:
                    queue.append(target)
                continue
            if _record(graph.dir_roots, root, target, location) is None:
                continue
            for member in _dir_members(root, target):
                if _record(graph.members, root, member, location) is not None:
                    queue.append(member)
    return graph


# ---------------------------------------------------------------------------
# Mounts: where each loaded file's content sits in the config Home Assistant builds (D-11)
# ---------------------------------------------------------------------------

#: A config with more mounts than this is refused rather than walked: an include graph that
#: large is a loop the cycle check missed or a tree nobody hand-maintains.
MAX_MOUNTS = 20_000

#: One step of an include chain: the including file (resolved) and the include node's path in it.
Hop = tuple[str, tuple[Any, ...]]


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


def _include_paths(node: Any, path: tuple[Any, ...] = ()) -> list[tuple[tuple[Any, ...], str, str]]:
    """Every ``(path, tag, raw target)`` in an unresolved tree, in document order."""
    found: list[tuple[tuple[Any, ...], str, str]] = []
    if isinstance(node, dict):
        for key, child in node.items():
            found.extend(_include_paths(child, (*path, str(key) if isinstance(key, str) else key)))
    elif isinstance(node, list):
        for index, child in enumerate(node):
            found.extend(_include_paths(child, (*path, index)))
    else:
        tagged = include_tag(node)
        if tagged is not None:
            found.append((path, *tagged))
    return found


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
    yaml = YAML()
    trees: dict[str, Any] = {}
    mounts: list[Mount] = []
    queue: deque[tuple[str, tuple[Any, ...], tuple[Hop, ...]]] = deque([(entry, (), ())])

    while queue:
        lexical, prefix, via = queue.popleft()
        real = _inside(root, lexical)
        if real is None or not os.path.isfile(real) or is_denied_path(Path(real), Path(root)):
            continue
        if any(hop_file == real for hop_file, _path in via):
            continue
        mounts.append(Mount(real, prefix, via))
        if len(mounts) > MAX_MOUNTS:
            raise GraphUnreadableError(
                f"the include graph mounts more than {MAX_MOUNTS:,} files; it is not walked, so nothing is changed"
            )
        if real not in trees:
            try:
                with open(real, encoding="utf-8") as stream:
                    trees[real] = yaml.load(stream)
            except (YAMLError, UnicodeDecodeError, OSError) as exc:
                if lexical == entry:
                    msg = (
                        f"{CONFIGURATION_FILE} cannot be read ({exc.__class__.__name__}), so what Home Assistant "
                        f"loads cannot be known; nothing is changed until it can"
                    )
                    raise GraphUnreadableError(msg) from exc
                trees[real] = None
        context = os.path.dirname(lexical)
        for path, tag, raw in _include_paths(trees[real]):
            target = os.path.normpath(os.path.join(context, raw))
            at = (*prefix, *path)
            hop = (*via, (real, path))
            if tag == "!include":
                queue.append((target, at, hop))
                continue
            for index, member in enumerate(_dir_members(root, target)):
                if tag == "!include_dir_named":
                    place: tuple[Any, ...] = (*at, os.path.splitext(os.path.basename(member))[0])
                elif tag == "!include_dir_list":
                    place = (*at, index)
                else:
                    place = at
                queue.append((member, place, hop))
    return mounts, trees
