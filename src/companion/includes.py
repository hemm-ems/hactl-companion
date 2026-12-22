"""The include graph: one vocabulary, one member rule, one entry rule, one walk (C-23, D-28).

Seven walkers used to follow ``configuration.yaml``'s includes, each with its own
copy of the rules, and they had already drifted apart: one joined an include to
the including file's real directory and another to the name the include chain
used; one listed a ``secrets.yaml`` inside an include directory and the others
left it out; one called ``!include_dir_list`` supported and another unresolved.
Every rule now lives here, once, and every rule is Home Assistant's, asked of a
live instance (``tests/integration/test_include_dir_oracle.py``):

* **An include is joined to the directory of the name the chain used.** A
  symlinked ``link/list.yaml`` → ``real/list.yaml`` that says ``- !include
  leaf.yaml`` makes HA load ``link/leaf.yaml`` (``annotatedyaml`` joins to
  ``os.path.dirname(loader.get_name())``). So the walk carries every path twice:
  as written (``lexical``) and resolved (``real``).
* **A directory include's members** are the ``*.yaml`` files below it,
  recursively, top-down, dot-names (files and whole directories) skipped, and
  ``secrets.yaml`` skipped.
* **How an include holds a domain's entries** (:func:`entry_kind`) is D-27's
  rule, for every caller that asks.

The walk (:func:`walk`) is breadth-first from ``configuration.yaml``. A caller
differs from another only through its parameters — ``once`` (each file once, or
every mount with cycles cut), ``parse`` (its own parser) and an observer for what
the walk could not follow — never through a walker of its own.

This module imports nothing from the package but :mod:`companion.pathguard`.
"""

from __future__ import annotations

import fnmatch
import os
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from companion.pathguard import is_denied, is_denied_path

CONFIGURATION_FILE = "configuration.yaml"


class UnknownIncludeTagError(Exception):
    """Raised for an include-family tag this build does not implement (C-11).

    An include tag exists to pull file content into the document. If we do not
    implement one, the content it names is simply absent from every answer built
    on the resolved tree — and absence reads as "there is nothing there". That is
    how ``!include_dir_merge_list`` made a whole split automation directory
    invisible to ``ent related``, ``ref scan`` and ``config file`` (one of the
    five root causes of hactl#81) while every test stayed green. Degrading was
    the bug; failing loudly is the fix.

    ``reason`` is the caller-facing sentence; responses are built from it, never
    from ``str(exc)`` (CodeQL py/stack-trace-exposure).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class TagRule:
    """What one include tag does.

    ``directory``: it names a directory whose members are files (else one file).
    ``merges``: each member's own top level is merged in place, so a member's
    root IS the collection (else the member is one item of it).
    ``placement``: where a member's content lands in the config HA builds —
    ``at`` the include node itself, ``named`` one level down under the member's
    file stem, ``indexed`` one level down at its position.
    ``collection``: what the include node becomes — ``list``, ``mapping``, or
    ``any`` (an ``!include`` is whatever its file holds).
    """

    directory: bool
    merges: bool
    placement: str
    collection: str


#: Every include-family tag Home Assistant defines. Enumerated rather than
#: prefix-matched so that a *new* HA include tag is an unknown tag (a loud
#: error, C-11) instead of quietly matching nothing.
TAG_RULES: dict[str, TagRule] = {
    "!include": TagRule(directory=False, merges=True, placement="at", collection="any"),
    "!include_dir_list": TagRule(directory=True, merges=False, placement="indexed", collection="list"),
    "!include_dir_merge_list": TagRule(directory=True, merges=True, placement="at", collection="list"),
    "!include_dir_named": TagRule(directory=True, merges=False, placement="named", collection="mapping"),
    "!include_dir_merge_named": TagRule(directory=True, merges=True, placement="at", collection="mapping"),
}

INCLUDE_TAGS: frozenset[str] = frozenset(TAG_RULES)

#: The includes whose node can be a mapping (``packages:`` maps package names, so only these can wire it).
MAPPING_TAGS: frozenset[str] = frozenset(tag for tag, rule in TAG_RULES.items() if rule.collection != "list")

#: The directory includes whose member files carry the domain's own structure.
MERGE_DIR_TAGS: frozenset[str] = frozenset(tag for tag, rule in TAG_RULES.items() if rule.directory and rule.merges)


def claims_to_include(tag: str) -> bool:
    """True if ``tag`` advertises that it pulls in content from elsewhere.

    Drawn on the name because the name is all an unimplemented tag gives us, and
    HA names this family by prefix (``!include``, ``!include_dir_*``). The line
    is deliberately narrow: a tag has to say "include" to be treated as
    content-bearing. Wrong in the permissive direction re-creates the bug that
    hid a whole automation directory behind a tag nobody implemented.

    The realistic case this exists for is *forward* compatibility, not exotic
    user configs: today's HA refuses to load any tag outside its vocabulary
    (``yaml_resolver.PRESERVED_TAGS``), so an unknown tag can only reach us from
    an HA newer than this build. That is exactly when silently resolving it to
    nothing would be most convincing and most wrong.
    """
    return tag.lstrip("!").lower().startswith("include")


def include_tag(node: Any) -> tuple[str, str] | None:
    """``(tag, raw target)`` if ``node`` is an ``!include``-family tagged scalar, else None.

    Only meaningful on an *unresolved* tree, where ruamel leaves an unknown tag as
    a tagged scalar. Which include tag was used is semantic, not cosmetic: under
    an ``automation:`` key ``!include_dir_merge_list`` means "each file holds a
    *list* of automations" while ``!include_dir_list`` means "each file *is* one
    automation".

    An include-family tag this module does not know raises
    :class:`UnknownIncludeTagError` rather than returning None. Returning None
    would drop the files it names out of the walked graph, and everything built
    on that walk — ``ref scan``'s hit list, ``ref validate``'s dangling-reference
    verdict, ``ref replace``'s rewrite set — would answer confidently about a
    config it had only partly read.
    """
    if hasattr(node, "tag") and hasattr(node, "value"):
        tag = node.tag.value if hasattr(node.tag, "value") else str(node.tag)
        raw = str(node.value).strip()
        if raw and tag in INCLUDE_TAGS:
            return tag, raw
        if raw and claims_to_include(tag):
            msg = (
                f"Unsupported include directive {tag!r} (at {raw!r}): this scan knows "
                f"{', '.join(sorted(INCLUDE_TAGS))}. The files {tag} names would be missing from the "
                f"config graph, so no answer is given rather than a partial one. Please report the tag."
            )
            raise UnknownIncludeTagError(msg)
    return None


def include_nodes(node: Any, path: tuple[Any, ...] = ()) -> list[tuple[tuple[Any, ...], str, str]]:
    """Every ``(path, tag, raw target)`` in an unresolved tree, in document order."""
    found: list[tuple[tuple[Any, ...], str, str]] = []
    if isinstance(node, dict):
        for key, child in node.items():
            found.extend(include_nodes(child, (*path, str(key) if isinstance(key, str) else key)))
    elif isinstance(node, list):
        for index, child in enumerate(node):
            found.extend(include_nodes(child, (*path, index)))
    else:
        tagged = include_tag(node)
        if tagged is not None:
            found.append((path, *tagged))
    return found


# ---------------------------------------------------------------------------
# Which files a directory include reads
# ---------------------------------------------------------------------------


def inside(root: str, path: str) -> str | None:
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


def _yaml_files(directory: str) -> list[str]:
    """``*.yaml`` below ``directory``, recursively, dot-names skipped, joined as written.

    Order: a directory's own files first (sorted), then its subdirectories, each
    the same way — ``os.walk`` top-down, which is what HA uses. HA leaves the
    sibling order to the filesystem; it is sorted here so the one thing it can
    decide (which of two same-named keys wins a merge) is at least stable.
    """
    found: list[str] = []
    for root, dirs, files in os.walk(directory):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        found.extend(
            os.path.join(root, name)
            for name in sorted(files)
            if not name.startswith(".") and fnmatch.fnmatchcase(name, "*.yaml")
        )
    return found


def dir_members(directory: str, root: str) -> list[str]:
    """The files a directory include of ``directory`` loads, as Home Assistant names them.

    :func:`_yaml_files` without ``secrets.yaml``, which HA's loader skips in a
    directory include (observed, ``tests/integration/test_include_dir_oracle.py``).
    The directory is confined to ``root`` first (none outside it, C-3) and
    listed by its real path; each member is then joined back onto ``directory``
    as written, because a member's own includes are relative to that name
    (D-28). A member symlinked out of ``root`` is listed: the walk refuses it
    when it gets there.
    """
    top = inside(root, directory)
    if top is None or not os.path.isdir(top):
        return []
    return [
        os.path.join(directory, os.path.relpath(path, top))
        for path in _yaml_files(top)
        if not is_denied(os.path.basename(path))
    ]


def include_dir_files(directory: Path, base: Path) -> list[Path]:
    """Every ``*.yaml`` an ``!include_dir_*``-style listing of ``directory`` holds, resolved.

    For a caller that lists a directory rather than following an include (the
    ESPHome source, the resolver's own deny filter). ``secrets.yaml`` is listed;
    each caller filters it in its own way.

    Confined to ``base``: a directory outside it is refused (``ValueError``)
    rather than walked. ``realpath`` + ``startswith(base + os.sep)`` is the shape
    CodeQL recognises as a path sanitizer; ``Path.resolve`` + ``is_relative_to``
    is not. A *file* that is a symlink out of ``base`` is still listed — each
    caller refuses it loudly on read, and dropping it here would make it look
    like it was never there.
    """
    root_base = os.path.realpath(base)
    top = os.path.realpath(directory)
    # Two checks. The first calls startswith on `top` itself — the form CodeQL's
    # sanitizer model matches, and it has to be that variable, alone in its
    # condition. It would let a `/config2` sibling pass for `/config`, so the
    # second is the actual rule: base itself, or below base + separator.
    msg = f"Path traversal not allowed: {directory}"
    if not top.startswith(root_base):
        raise ValueError(msg)
    if top != root_base and not top.startswith(root_base + os.sep):
        raise ValueError(msg)
    if not os.path.isdir(top):
        return []
    return [Path(os.path.realpath(path)) for path in _yaml_files(top)]


# ---------------------------------------------------------------------------
# How an include holds a domain's entries (D-27)
# ---------------------------------------------------------------------------

#: The directory includes that do not resolve to a domain's entries, and why.
#: ``!include_dir_list`` does resolve for a LIST-shaped domain (automation,
#: template): there each file is one list item carrying its own ``id:`` /
#: ``unique_id:``, so nothing is invented from the file.
UNRESOLVED_DIR_TAGS: dict[str, str] = {
    "!include_dir_named": "entry ids would come from the file NAMES, not from the documents",
    "!include_dir_list": "each file is one entry with no id of its own",
}


def entry_kind(tag: str | None, *, list_shaped: bool) -> str | None:
    """How a domain key's value holds the domain's entries, or None when it is not resolved.

    ``None`` tag (the value is written inline) is ``keyed``; ``!include`` is
    ``root`` (the file's root IS the collection); either merge tag is ``member``
    (each member's root is); ``!include_dir_list`` of a list-shaped domain is
    ``single`` (each file is one entry). Anything else is unresolved:
    :data:`UNRESOLVED_DIR_TAGS` says why.
    """
    if tag is None:
        return "keyed"
    if tag == "!include":
        return "root"
    if tag in MERGE_DIR_TAGS:
        return "member"
    rule = TAG_RULES.get(tag)
    if rule is not None and rule.placement == "indexed" and list_shaped:
        return "single"
    return None


def unresolved_reason(tag: str) -> str:
    """Why :func:`entry_kind` does not resolve ``tag``."""
    return UNRESOLVED_DIR_TAGS.get(tag, "this service does not resolve it")


# ---------------------------------------------------------------------------
# The walk
# ---------------------------------------------------------------------------

#: One step of an include chain: the including file (resolved) and the include node's path in it.
Hop = tuple[str, tuple[Any, ...]]


class _Unread:
    """Sentinel a ``parse`` returns for a file it did not read: nothing yielded, nothing followed."""


UNREAD: Any = _Unread()


@dataclass(frozen=True)
class Visit:
    """One file the walk reached, and how.

    ``lexical`` is the absolute path as the include chain names it (what HA
    joins the file's own includes to), ``real`` the same with symlinks resolved.
    ``prefix`` is where the file's content sits in the config HA builds, and
    ``via`` the include nodes that put it there, outermost first.
    """

    lexical: str
    real: str
    prefix: tuple[Any, ...]
    via: tuple[Hop, ...]


class WalkObserver:
    """What a caller hears about the walk besides the files it reads. Every hook is optional.

    ``outside``: an include target that is not inside the config directory.
    ``missing``: a target that is not there (``directory`` for a directory include).
    ``denied``: a file the path guard refuses, never read.
    ``edge``: one include node of a visited file, with its target (lexical,
    inside the config directory) and, for a directory include, its members inside.
    """

    def outside(self, target: str, *, directory: bool) -> None:
        """A target outside the config directory."""

    def missing(self, visit: Visit, *, directory: bool) -> None:
        """A target that is not there."""

    def denied(self, visit: Visit) -> None:
        """A file the path guard refuses."""

    def edge(self, includer: Visit, tag: str, path: tuple[Any, ...], target: str, members: list[str]) -> None:
        """One include node, followed."""


def walk(
    base: str | Path,
    parse: Callable[[Visit], Any],
    *,
    entry: str = CONFIGURATION_FILE,
    once: bool = True,
    observer: WalkObserver | None = None,
    on_visit: Callable[[Visit], None] | None = None,
) -> Iterator[tuple[Visit, Any]]:
    """Walk the include graph from ``entry``, breadth-first: yield ``(visit, tree)`` per file read.

    ``parse(visit)`` reads one file and returns its unresolved tree, or
    :data:`UNREAD` (nothing yielded and nothing followed). With ``once`` each
    real file is read once — the graph. Without, every place a file is mounted
    is a visit (``parse`` is still called once per real file, its tree reused),
    and a cycle is cut where a file would include itself again.

    A file's includes are followed after the consumer resumes the generator, so
    a consumer may change the tree it was handed before the walk reads its
    includes from it (``ref replace`` does), and may record parent context
    (``ent related`` does) before the children arrive. ``on_visit`` is called
    for every file mounted, before it is parsed (``load_mounts`` counts them).
    """
    root = os.path.realpath(base)
    log = observer or WalkObserver()
    seen: set[str] = set()
    trees: dict[str, Any] = {}
    queue: deque[Visit] = deque([Visit(os.path.join(root, entry), "", (), ())])

    while queue:
        visit = queue.popleft()
        real = inside(root, visit.lexical)
        if real is None:
            continue
        visit = Visit(visit.lexical, real, visit.prefix, visit.via)
        if once and real in seen:
            continue
        if not os.path.isfile(real):
            log.missing(visit, directory=False)
            continue
        if once:
            seen.add(real)
        elif any(hop_file == real for hop_file, _path in visit.via):
            continue
        if is_denied_path(Path(real), Path(root)):
            log.denied(visit)
            continue
        if on_visit is not None:
            on_visit(visit)
        if real in trees:
            tree = trees[real]
        else:
            tree = parse(visit)
            if not once:
                trees[real] = tree
        if tree is UNREAD:
            continue

        yield visit, tree

        context = os.path.dirname(visit.lexical)
        for path, tag, raw in include_nodes(tree):
            # Joined as written, never normalized: `link/..` is the parent of where the
            # link points, which the kernel resolves and a string rewrite would not (D-28).
            target = os.path.join(context, raw)
            if inside(root, target) is None:
                log.outside(target, directory=TAG_RULES[tag].directory)
                continue
            at = (*visit.prefix, *path)
            hop = (*visit.via, (real, path))
            rule = TAG_RULES[tag]
            if not rule.directory:
                log.edge(visit, tag, path, target, [])
                queue.append(Visit(target, "", at, hop))
                continue
            if not os.path.isdir(target):
                log.missing(Visit(target, os.path.realpath(target), at, hop), directory=True)
            members = dir_members(target, root)
            followed: list[str] = []
            for index, member in enumerate(members):
                if inside(root, member) is None:
                    log.outside(member, directory=False)
                    continue
                followed.append(member)
                if rule.placement == "named":
                    place: tuple[Any, ...] = (*at, os.path.splitext(os.path.basename(member))[0])
                elif rule.placement == "indexed":
                    place = (*at, index)
                else:
                    place = at
                queue.append(Visit(member, "", place, hop))
            log.edge(visit, tag, path, target, followed)
