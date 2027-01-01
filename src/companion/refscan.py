"""Literal entity-reference scanning across Home Assistant config files.

Unlike ``related.py``'s co-occurrence graph, which only pairs strings already in
the live entity registry, this scans for a *literal* value regardless of whether
it is still a known entity. That is what makes it usable for stale/renamed
entities: it finds every place a now-deleted entity_id is still referenced —
including a mention embedded inside a larger string, such as an entity_id
wrapped in a Jinja template (``"{{ states('sensor.foo') }}"``). Matching is
boundary-aware (see :func:`_target_pattern`), not substring: ``sensor.foo``
matches inside that template but not inside ``sensor.foo_bar``.

Each file is parsed on its own (``resolve=False``) so a hit reports the concrete
file it lives in (e.g. ``automations.yaml``) rather than a fully-inlined blob.
The ``{location, path, matched_value}`` shape mirrors the Go ``jsonwalk`` output
so a caller can merge YAML and dashboard hits into one uniform result set.

The walk is deliberately tolerant — a file it cannot read is stepped over rather
than aborting the whole scan, because the commonest such file is ``secrets.yaml``
on a perfectly healthy instance. Tolerance without a record is the bug though:
the answer then covers less config than the caller thinks, and a caller
certifying something about the *whole* config (``ref validate``: "no dangling
references"; ``ref replace``: "renamed everywhere") certifies over a half it
never saw. So every walk takes an optional :class:`SkipLog` and every place a
file drops out of the graph writes to it; :func:`skipped_fields` turns that into
the wire field. The walk itself is unchanged — what is skipped is exactly what
was skipped before, only now it is sayable.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from ruamel.yaml.scalarstring import ScalarString

from companion.atomicio import os_reason
from companion.backups import make_backup
from companion.includes import UNREAD, Hop, Visit, WalkObserver, walk
from companion.loadgraph import check_mount_count
from companion.mentions import skip_mentions
from companion.surgical import splice_leaves, write_fields
from companion.yaml_resolver import (
    BadValueError,
    CircularIncludeError,
    ConfigYamlError,
    YamlResolver,
    round_trip_yaml,
)

# An entity_id is domain.object_id: a lowercase/underscore domain, a dot, then a
# lowercase/digit/underscore object id. Deliberately shape-only — a service name
# (e.g. light.turn_on) matches too; separating services from entities is the
# caller's job (it can key off the path terminal, e.g. `.service`).
#
# Deliberately de-anchored (no ^...$): a leaf doesn't have to *be* an entity_id,
# it only has to *contain* one as a whole token — e.g. a Jinja template string
# like "{{ states('sensor.foo') }}" embeds sensor.foo. The \b boundaries are
# what make this safe: since every entity_id starts and ends on a word
# character ([a-z_] / [a-z0-9_]), \b rejects a match that is merely a prefix of
# a longer token (sensor.foo inside sensor.foo_bar) or glued onto other text
# (asensor.foo), while still matching across non-word delimiters like quotes,
# parens and spaces.
_ENTITY_ID_RE = re.compile(r"\b[a-z_]+\.[a-z0-9_]+\b")

# A backslash immediately before a line break: inside a double-quoted scalar YAML
# joins those lines with no separator, so a token can span the break.
_ESCAPED_NEWLINE_RE = re.compile(r"\\\r?\n")


@dataclass(frozen=True)
class ScanHit:
    location: str  # config-relative file, e.g. "automations.yaml"; "config_entry:<id>" for an entry
    path: str  # dotted/bracketed path within that file, e.g. "[3].trigger[0].entity_id"
    matched_value: str
    # Which search source the hit came from (companion.refsources): "config"
    # unless a caller asked for more. The entry fields are set for "entries" only.
    source: str = "config"
    entry_id: str | None = None
    domain: str | None = None
    title: str | None = None

    def entry_fields(self) -> dict[str, str]:
        """``entry_id``/``domain``/``title`` for an entries hit; nothing for a file hit."""
        if self.entry_id is None:
            return {}
        return {"entry_id": self.entry_id, "domain": self.domain or "", "title": self.title or ""}

    def wire(self, *, with_source: bool) -> dict[str, str]:
        """The hit on the wire; ``source`` and the entry fields only when the request named ``sources``."""
        row = {"location": self.location, "path": self.path, "matched_value": self.matched_value}
        if with_source:
            row["source"] = self.source
            row.update(self.entry_fields())
        return row


@dataclass(frozen=True)
class EntityRef:
    location: str  # config-relative file, e.g. "automations.yaml"; "config_entry:<id>" for an entry
    path: str  # dotted/bracketed path within that file
    key: str  # nearest enclosing mapping key (e.g. "entity_id" vs "service") — lets the
    # caller tell a true entity position from a same-shaped service name
    matched_value: str  # the entity_id-shaped value found at this leaf
    # As on ScanHit: "config" unless a caller asked for more; the entry fields for "entries" only.
    source: str = "config"
    entry_id: str | None = None
    domain: str | None = None
    title: str | None = None

    def wire(self, *, with_source: bool) -> dict[str, str]:
        """The ref on the wire; ``source`` and the entry fields only when the request named ``sources``."""
        row = {"location": self.location, "path": self.path, "key": self.key, "matched_value": self.matched_value}
        if with_source:
            row["source"] = self.source
            if self.entry_id is not None:
                row.update(entry_id=self.entry_id, domain=self.domain or "", title=self.title or "")
        return row


# Why a file the config graph names was not read. A closed vocabulary, and
# deliberately no finer than the distinctions the walk already makes: each value
# below is one branch the code already had, given a name. A reason the walk
# cannot actually tell apart would be invented rather than observed.
SKIP_MISSING = "missing"  # the file or include directory is not there
SKIP_UNREADABLE = "unreadable"  # refused: path guard (secrets.yaml), OS permissions, outside the config dir
SKIP_UNPARSEABLE = "unparseable"  # the file could not be turned into a tree
SKIP_CIRCULAR = "circular"  # an include cycle


@dataclass(frozen=True)
class SkipOrigin:
    """Where a skip came from, kept off the wire: what ``mentions`` (D-16) needs to read the file again.

    ``path`` is the file the walk tried to open, absolute, or ``None`` where
    there is no single file to read (a directory, an include target outside the
    config directory, the config-entry store). It is the walk's own path, never
    one rebuilt from ``location``: ``location`` falls back to a bare file name
    for a path outside the config directory, and a same-named file inside it is
    a different file. ``follows_includes`` is true for the ``config`` walk, whose
    unread file's includes went unread with it.
    """

    path: Path | None
    follows_includes: bool = False


_NO_ORIGIN = SkipOrigin(None)


@dataclass(frozen=True)
class SkippedFile:
    location: str  # config-relative path of the file or directory, e.g. "packages/energy.yaml"
    reason: str  # one of SKIP_* above
    # Every place this record came from (D-16); not part of its identity.
    origins: frozenset[SkipOrigin] = field(default=frozenset(), compare=False)


class SkipLog:
    """What a config walk did not read, collected while it walks.

    One log passed into the walk rather than a second return value, because both
    walkers here are shaped differently — :func:`iter_config_trees` is a
    generator (whose ``return`` value only surfaces through ``StopIteration``)
    and :func:`replace_yaml_literal` already returns its change list. An
    accumulator both hand the same object to is the one mechanism that cannot
    drift into two half-agreeing ones, which is how ``ref scan`` and ``ent
    related`` once disagreed about the same config.

    Records are deduplicated and sorted: two files can ``!include`` the same
    missing target, and the walk does not mark a file it never read as seen, so
    the raw stream repeats. A caller reads a set of facts about the config, not
    a trace of the traversal.
    """

    __slots__ = ("_records",)

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], set[SkipOrigin]] = {}

    def record(self, location: str, reason: str, origin: SkipOrigin | None = None) -> None:
        self._records.setdefault((location, reason), set()).add(origin or _NO_ORIGIN)

    def files(self) -> list[SkippedFile]:
        return [
            SkippedFile(location, reason, frozenset(self._records[(location, reason)]))
            for location, reason in sorted(self._records)
        ]

    def __bool__(self) -> bool:
        return bool(self._records)

    def __len__(self) -> int:
        return len(self._records)


def skipped_fields(
    skipped: SkipLog | None, *, ids: tuple[str, ...] | None = None, base: str | Path | None = None
) -> dict[str, Any]:
    """The wire fields a config-walking route adds for what it could not read.

    ``skipped`` is **absent** — not empty, not null — when the walk read the
    whole graph, so a complete scan's response is byte-identical to the one this
    service sent before the field existed and no existing consumer can see a
    difference. Present, it means the answer covers less than the config does.

    One helper rather than one literal per route, for the same reason
    :func:`companion.core_api.reload_fields` is one: "absent unless abnormal" is
    the kind of rule that gets re-derived correctly n-1 times (#94).

    With ``ids`` (the request's own, D-16) each entry also says whether the
    file's raw text contains one of them (``mentions``), or leaves the field out
    when that cannot be known; :mod:`companion.mentions` decides which. Without
    ``ids`` the entries are exactly what they were.
    """
    if not skipped:
        return {}
    rows: list[dict[str, Any]] = []
    for f in skipped.files():
        row: dict[str, Any] = {"location": f.location, "reason": f.reason}
        if ids is not None and base is not None:
            mentions = skip_mentions(f.origins, ids, base)
            if mentions is not None:
                row["mentions"] = mentions
        rows.append(row)
    return {"skipped": rows}


def _record_skip(skipped: SkipLog | None, location: str, reason: str, origin: SkipOrigin | None = None) -> None:
    """Note one unread file, if the caller asked to be told. Never alters the walk."""
    if skipped is not None:
        skipped.record(location, reason, origin)


_UNREAD = UNREAD


def _load_or_skip(resolver: YamlResolver, rel: str, location: str, abs_path: Path, skipped: SkipLog | None) -> Any:
    """Parse one file, or return :data:`_UNREAD` having recorded why it was not read.

    The single classification site: both walkers call it, so the read path and
    the write path cannot label the same failure differently. The exception set
    is exactly the one both loops already caught — this only gives each branch a
    name.

    Reachability is uneven and worth stating rather than implying. ``missing``
    and ``unreadable`` are ordinary (a renamed ``!include`` target; ``!include
    secrets.yaml``, which the path guard refuses on a perfectly healthy
    instance). ``unparseable`` is a file holding a value its tag refuses
    (:class:`BadValueError`); a YAML *syntax* error is not caught, so a malformed
    file aborts the scan loudly today. ``circular`` is near-unreachable *here*:
    ``resolve=False`` follows no include, so no cycle can form. It is classified
    anyway because a branch that is caught but unnamed is how a reason goes
    missing later.
    """
    origin = SkipOrigin(abs_path, follows_includes=True)
    try:
        return resolver.load(rel, resolve=False)
    except FileNotFoundError:
        _record_skip(skipped, location, SKIP_MISSING, origin)
    except PermissionError:
        _record_skip(skipped, location, SKIP_UNREADABLE, origin)
    except CircularIncludeError:
        _record_skip(skipped, location, SKIP_CIRCULAR, origin)
    except ValueError:
        _record_skip(skipped, location, SKIP_UNPARSEABLE, origin)
    except ConfigYamlError as exc:
        if not isinstance(exc.__cause__, BadValueError):
            raise
        _record_skip(skipped, location, SKIP_UNPARSEABLE, origin)
    return _UNREAD


#: ``(includer, tag, include node path, target, directory members)`` for every include a walked file holds.
EdgeHook = Callable[[Visit, str, tuple[Any, ...], str, list[str]], None]


class _SkipObserver(WalkObserver):
    """What the walk could not follow, written to ``skipped`` (and edges passed on to ``on_edge``).

    Two kinds of include leave the graph shorter than the config says it is: an
    ``!include_dir_*`` naming a directory that is not there (an empty member
    list reads exactly like an empty directory — the confusion C-11 exists to
    stop, one level down from the tag), and an include target outside the config
    directory (refused by containment, C-3). Both are recorded where the walk
    meets them, as is a file the path guard refuses.
    """

    def __init__(self, base: Path, skipped: SkipLog | None, on_edge: EdgeHook | None) -> None:
        self._base = base
        self._skipped = skipped
        self._on_edge = on_edge

    def outside(self, target: str, *, directory: bool) -> None:
        # Named by where it really is: outside the config dir that is its bare name (``_rel_to``).
        _record_skip(self._skipped, _rel_to(Path(target).resolve(), self._base), SKIP_UNREADABLE)

    def missing(self, visit: Visit, *, directory: bool) -> None:
        _record_skip(self._skipped, _rel_to(Path(visit.real), self._base), SKIP_MISSING)

    def denied(self, visit: Visit) -> None:
        location = _rel_to(Path(visit.real), self._base)
        _record_skip(self._skipped, location, SKIP_UNREADABLE, SkipOrigin(Path(visit.real), follows_includes=True))

    def edge(self, includer: Visit, tag: str, path: tuple[Any, ...], target: str, members: list[str]) -> None:
        if self._on_edge is not None:
            self._on_edge(includer, tag, path, target, members)


def iter_config_trees(
    base: str | Path,
    entry_file: str = "configuration.yaml",
    *,
    contains: str | None = None,
    skipped: SkipLog | None = None,
    on_read: Callable[[str], None] | None = None,
    on_edge: EdgeHook | None = None,
    mounts: list[Visit] | None = None,
) -> Iterator[tuple[str, Path, Any]]:
    """Yield ``(location, absolute path, parsed tree)`` for every reachable config file.

    One breadth-first walk of the ``!include`` / ``!include_dir_*`` graph starting
    at ``entry_file``. Each file is parsed on its own (``resolve=False``) so a
    caller can attribute what it finds to the concrete file it lives in. A file
    the walk cannot read is stepped over rather than aborting the walk — and
    written to ``skipped`` when one is supplied, so the caller can tell a config
    that holds nothing from a config this walk only partly read.

    A YAML *syntax* error is the one failure that is not stepped over: ruamel
    raises ``YAMLError``, which is not among the exceptions caught here, so it
    propagates. That is deliberate for now — see :func:`_load_or_skip`.

    The walk is :func:`companion.includes.walk` (D-28, C-23): Home Assistant's
    rules, shared with the load graph and the resolver, so callers never
    disagree about which files are part of the config. An include is joined to
    the directory of the name the chain used, and a directory include's
    ``secrets.yaml`` is not part of it. ``on_edge`` is called for every include
    the walk follows, after its includer has been yielded, with the include's
    tag, its position in the includer and what it reached: a consumer that
    needs parent context ("``automation:`` pointed at this file") records it
    there.

    ``contains`` is a pure cost optimisation for callers hunting one literal:
    a file whose raw text cannot possibly yield a match and cannot extend the
    graph is skipped without paying for a YAML parse. Round-trip parsing a
    few-hundred-KiB config costs ~0.5s, and this endpoint runs it per request,
    so the pre-filter is what keeps the scan affordable. See :func:`_may_contain`
    for exactly when a file is deemed skippable — it is deliberately
    conservative: when in doubt, parse. Such a file is *not* recorded in
    ``skipped``: it was read, proven incapable of holding the target or of
    extending the graph, and dropped on the evidence — nothing about the answer
    is partial because of it. A file the path guard refuses is never
    prefiltered: it is not read at all, and is recorded ``unreadable`` whatever
    it holds (C-3).

    ``on_read`` is called with the location of every file the walk read, the
    prefiltered ones included, so a caller can say how many files its answer
    covers (``searched``).

    With ``mounts``, collect every way in, but still read and yield a physical
    file once. The walk caches parsed trees and cuts cycles in this mode.
    """
    base_path = Path(base).resolve()
    resolver = YamlResolver(base_path)

    def parse(visit: Visit) -> Any:
        abs_path = Path(visit.real)
        location = _rel_to(abs_path, base_path)
        # The path guard has run already: the walk refuses a denied file unread
        # (C-3, hactl-companion #188), so the prefilter never reads one to rule it out.
        if contains is not None and not _may_contain(abs_path, contains):
            if on_read is not None:
                on_read(location)
            return UNREAD
        data = _load_or_skip(resolver, location, location, abs_path, skipped)
        if data is not UNREAD and on_read is not None:
            on_read(location)
        return data

    def count(visit: Visit) -> None:
        if mounts is not None:
            mounts.append(visit)
            check_mount_count(len(mounts))

    observer = _SkipObserver(base_path, skipped, on_edge)
    seen: set[str] = set()
    for visit, data in walk(base_path, parse, entry=entry_file, observer=observer, once=mounts is None, on_visit=count):
        if mounts is not None:
            if visit.real in seen:
                continue
            seen.add(visit.real)
        abs_path = Path(visit.real)
        yield _rel_to(abs_path, base_path), abs_path, data


def _may_contain(path: Path, needle: str) -> bool:
    """Whether ``path`` is worth parsing when hunting for the literal ``needle``.

    True unless all three hold:

    * the raw text does not contain ``needle`` — a string leaf can only *hold*
      the token if the bytes are there;
    * the raw text has no ``!include`` — otherwise skipping it would prune part
      of the config graph, not just this file;
    * the raw text has no escaped line continuation (``\\`` at end of line inside
      a double-quoted scalar) — that is the one YAML construct that joins two
      lines with *no* separator, so it could rejoin a token the raw text splits.
      Folded/literal blocks always insert a space or newline, which no entity_id
      token can survive, so they need no special case.

    An unreadable file returns True so the parse attempt (and its existing
    error handling) still decides.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return True
    return needle in text or "!include" in text or _ESCAPED_NEWLINE_RE.search(text) is not None


def scan_tree_for_literal(tree: Any, target: str) -> list[str]:
    """Rendered paths of every string leaf in one parsed tree containing ``target``.

    The per-file half of :func:`scan_yaml_for_literal`, exposed so a caller that
    already holds a parsed tree (from :func:`iter_config_trees`) can match with
    *this* matcher instead of writing its own — two matchers that disagree is how
    ``ref scan`` and ``ent related`` came to give contradictory answers about the
    same entity.
    """
    pattern = _target_pattern(target)
    return [render_path(match_path) for match_path in _scan_tree(tree, pattern)]


def scan_yaml_for_literal(
    base: str | Path,
    target: str,
    entry_file: str = "configuration.yaml",
    *,
    skipped: SkipLog | None = None,
    on_read: Callable[[str], None] | None = None,
) -> list[ScanHit]:
    """Find every string leaf containing ``target`` as a whole token, across the config file graph.

    A leaf matches whether it *is* ``target`` (``entity_id: sensor.gone``) or
    merely *embeds* it as a boundary-delimited token, e.g. inside a Jinja
    template string (``"{{ states('sensor.gone') }}"``). See :data:`_ENTITY_ID_RE`
    for why ``\\b`` boundaries are the right notion of "whole token" here.

    Starts from ``entry_file`` and follows ``!include`` / ``!include_dir_*``
    directives, scanning each reachable file's own parsed tree. A file that
    cannot be read is skipped rather than aborting the whole scan, and named in
    ``skipped`` when a :class:`SkipLog` is supplied — an empty hit list over a
    config with an unreadable file means "not found *here*", not "not there".
    """
    hits = [
        ScanHit(location, path, target)
        for location, _abs_path, data in iter_config_trees(
            base, entry_file, contains=target, skipped=skipped, on_read=on_read
        )
        for path in scan_tree_for_literal(data, target)
    ]
    hits.sort(key=lambda h: (h.location, h.path))
    return hits


def scan_yaml_for_entities(
    base: str | Path,
    entry_file: str = "configuration.yaml",
    *,
    skipped: SkipLog | None = None,
    on_read: Callable[[str], None] | None = None,
) -> list[EntityRef]:
    """Find every entity_id-shaped string leaf across the config file graph.

    Same per-file ``!include`` walk as :func:`scan_yaml_for_literal`, but instead
    of an exact target it collects every leaf matching the entity_id *shape*
    (``domain.object_id``). Each ref carries its ``key`` (nearest enclosing
    mapping key) so a caller can tell a true entity position (``entity_id``,
    ``entity``) from a same-shaped service name (``service: light.turn_on``).

    This is the bulk-enumeration primitive a caller uses to validate references:
    diff the returned values against the live entity set to find dangling ones.
    It is intentionally unfiltered — the caller decides which keys are entities.

    That use is exactly why ``skipped`` matters most here: the diff is a claim
    about the whole config, and a file this walk never opened cannot contribute
    a reference to it. Supply a :class:`SkipLog` and the caller learns whether
    its "no dangling references" verdict covers everything.

    It walks the ``config`` source only; the other two are
    :func:`companion.refsources.scan_extra_sources_for_entities`, over the same
    leaves (:func:`entity_leaves`).
    """
    refs = [
        ref
        for location, _abs_path, data in iter_config_trees(base, entry_file, skipped=skipped, on_read=on_read)
        for ref in entity_refs(data, location)
    ]
    refs.sort(key=lambda r: (r.location, r.path))
    return refs


def entity_refs(tree: Any, location: str) -> list[EntityRef]:
    """Every entity_id-shaped token in one parsed tree, as config refs at ``location``."""
    return [
        EntityRef(location, render_path(match_path), _terminal_key(match_path), value)
        for match_path, value in entity_leaves(tree)
    ]


def _terminal_key(path: list[Any]) -> str:
    """The nearest enclosing mapping key: the last string segment of the path.

    For ``[0].trigger[0].entity_id`` this is ``entity_id``; for a list item like
    ``entity_id[0]`` it is still ``entity_id`` (trailing indices are skipped).
    """
    for seg in reversed(path):
        if isinstance(seg, str):
            return seg
    return ""


def entity_leaves(node: Any, path: tuple[Any, ...] = ()) -> list[tuple[list[Any], str]]:
    """Return (path, value) for every entity_id-shaped token found in a str leaf.

    A leaf that *is* an entity id (``entity_id: light.kitchen``) yields one
    ref; a leaf that only *embeds* one or more entity-id-shaped tokens (e.g. a
    Jinja template string like ``"{{ states('sensor.foo') }}"``) yields one ref
    per embedded token, all sharing the leaf's path. Mirrors :func:`_scan_tree`'s
    traversal; ``!include``-tagged scalars are not str/dict/list so they fall
    through untouched.
    """
    if isinstance(node, str):
        return [(list(path), m.group()) for m in _ENTITY_ID_RE.finditer(node)]
    leaves: list[tuple[list[Any], str]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            leaves.extend(entity_leaves(value, (*path, key)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            leaves.extend(entity_leaves(value, (*path, index)))
    return leaves


def _include_site(tree: Any, prefix: tuple[Any, ...], path: tuple[Any, ...]) -> dict[str, str]:
    """Name the entry containing an include, keeping a file-relative path if it has no id."""
    full = prefix + path
    # A package has the same domain keys as configuration.yaml. A key in
    # arbitrary user data (e.g. variables.script) does not identify an entry.
    start = 3 if full[:2] == ("homeassistant", "packages") else 0
    if len(full) <= start or not isinstance(full[start], str):
        return {"path": render_path(path)}
    domain = full[start].split(" ", 1)[0]
    item = start + 1
    # A named directory supplies the key in the mount prefix.
    if domain == "script" and len(full) > item and isinstance(full[item], str) and len(prefix) <= item + 1:
        return {"entry_id": full[item], "path": render_path(full[item + 1 :])}
    if len(full) > item and isinstance(full[item], int):
        item += 1
    node = tree
    for i, part in enumerate(path):
        if isinstance(node, dict):
            entry_id = node.get("unique_id") if domain == "template" else None
            if domain == "automation" and len(prefix) + i == item:
                entry_id = node.get("id")
            if isinstance(entry_id, str | int) and not isinstance(entry_id, bool) and str(entry_id):
                return {"entry_id": str(entry_id), "path": render_path(path[i:])}
        node = node[part]
    return {"path": render_path(path)}


def _include_chains(files: list[tuple[str, Path, Any]], mounts: list[Visit]) -> dict[str, list[list[dict[str, str]]]]:
    """Each parent precedes its children in the walk. Resolve ids before replacement can edit them."""
    by_real = {str(real): (location, data) for location, real, data in files}
    parents: dict[tuple[str, tuple[Hop, ...]], tuple[Visit, list[dict[str, str]]]] = {}
    chains: dict[str, list[list[dict[str, str]]]] = {}
    for visit in mounts:
        if visit.real not in by_real:  # unread, recorded in skipped
            continue
        location, _ = by_real[visit.real]
        steps: list[dict[str, str]] = []
        if visit.via:
            parent, path = visit.via[-1]
            source, previous = parents[parent, visit.via[:-1]]
            name, tree = by_real[parent]
            steps = [*previous, {"file": name, **_include_site(tree, source.prefix, path)}]
        parents[visit.real, visit.via] = visit, steps
        chains.setdefault(location, []).append([*steps, {"file": location}])
    return chains


class ReplaceWriteError(Exception):
    """An applied replace could not write a file; ``reason`` names it and the files already rewritten.

    Responses are built from ``reason``, never from ``str(exc)`` (CodeQL py/stack-trace-exposure).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def replace_yaml_literal(
    base: str | Path,
    target: str,
    replacement: str,
    entry_file: str = "configuration.yaml",
    *,
    dry_run: bool,
    skipped: SkipLog | None = None,
    on_read: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Rewrite every whole-token occurrence of ``target`` to ``replacement``, per file.

    Matches the same boundary-aware notion of "occurrence" as
    :func:`scan_yaml_for_literal`: a leaf that *is* ``target`` is replaced
    outright, and a leaf that only *embeds* ``target`` as a token (e.g. inside a
    Jinja template string) has just that token swapped, leaving the rest of the
    string — and the surrounding YAML — untouched.

    Walks the exact same ``!include`` graph as :func:`scan_yaml_for_literal` and
    rewrites the literal *in the file it actually lives in*, so a reference in
    ``automations.yaml`` is changed there and not in a resolved blob.

    Only the matching scalars' own bytes change (C-14). Each file is loaded
    round-trip (``resolve=False``) to find and rewrite the leaves. Then
    :func:`companion.surgical.splice_leaves` applies the same substitution to
    each leaf's raw source text and checks that the result parses back to the
    rewritten tree. A file it cannot verify is dumped whole through
    :meth:`YamlResolver.save`, which keeps comments and quote style but
    re-indents and re-folds the whole file. Each of that file's changes then
    carries ``reformatted: True``, so the caller is told.

    Returns ``[{location, path, before, after, include_chains}]`` for every rewritten leaf, plus
    ``reformatted`` on those whose file was re-serialized. When ``dry_run`` is
    true the report is identical, ``reformatted`` included, but no file is
    written. Each rewritten file is backed up (see :mod:`companion.backups`)
    before it is saved.

    A file this walk cannot read is never written — and, with a :class:`SkipLog`
    supplied, is named in it. This is the sharp end of the whole mechanism: a
    rename reported as done while an unread file quietly keeps the old id leaves
    a dangling pointer behind a success message. The change list says what *was*
    rewritten; ``skipped`` is the only thing that can say the rename was partial.

    It walks the ``config`` source only, whatever a caller searched. ESPHome
    nodes and config-entry options are never written here (C-19); the route
    reports their hits as ``unwritable`` beside this change list.
    """
    base_path = Path(base).resolve()
    resolver = YamlResolver(base_path)
    pattern = _target_pattern(target)
    splice_yaml = round_trip_yaml()
    splice_yaml.preserve_quotes = True
    changes: list[dict[str, Any]] = []
    writes: list[tuple[str, Path, Any, str | None]] = []
    mounts: list[Visit] = []
    files = list(iter_config_trees(base_path, entry_file, skipped=skipped, on_read=on_read, mounts=mounts))
    chains = _include_chains(files, mounts)
    for rel, abs_path, data in files:
        location = rel
        match_paths = _replace_tree(data, pattern, replacement)
        if match_paths:
            # Computed in a dry run too: it is deterministic over the file's
            # bytes, so the preview reports what the confirmed run will do.
            spliced = splice_leaves(
                resolver.read_source(rel),
                data,
                match_paths,
                lambda raw: pattern.subn(lambda _m: replacement, raw),
                splice_yaml,
            )
            for match_path in match_paths:
                changes.append(
                    {
                        "location": location,
                        "path": render_path(match_path),
                        "before": target,
                        "after": replacement,
                        "include_chains": chains[location],
                        **write_fields(spliced is not None),
                    }
                )
            writes.append((rel, abs_path, data, spliced))

    # Every file is read, rewritten and verified above before any is written
    # here, so a failure while working out one file's new content cannot leave
    # the files before it in the walk already renamed.
    if not dry_run:
        written: list[str] = []
        for rel, abs_path, data, spliced in writes:
            # Back up the prior content before overwriting (C-5: every applied
            # write gets a backup, same as the PUT/POST config routes). Each
            # write is whole or not at all (C-22); a failure names what the
            # files before it already hold.
            try:
                make_backup(abs_path, base=base_path)
                if spliced is None:
                    resolver.save(rel, data)
                else:
                    resolver.save_source(rel, spliced)
            except OSError as exc:
                done = f"already rewritten: {', '.join(written)}" if written else "no file was rewritten"
                msg = f"{rel} could not be written ({os_reason(exc)}); it is unchanged, {done}"
                raise ReplaceWriteError(msg) from exc
            written.append(rel)

    changes.sort(key=lambda c: (c["location"], c["path"]))
    return changes


def _replace_tree(node: Any, pattern: re.Pattern[str], replacement: str, path: tuple[Any, ...] = ()) -> list[list[Any]]:
    """Mutate ``node`` in place: rewrite every whole-token match of ``pattern`` to replacement.

    A leaf that is *only* the target is replaced outright; a leaf that merely
    *embeds* the target (e.g. ``"{{ states('sensor.foo') }}"``) has just the
    matched token(s) substituted, via :func:`re.Pattern.sub` on the whole leaf —
    the surrounding text is left exactly as it was. Mirrors :func:`_scan_tree`
    but assigns into the parent container, so it needs the parent+key/index to
    write. Quote style is preserved by reconstructing the original scalar's
    subclass (ruamel quoted scalars are ``str`` subclasses). ``!include``-tagged
    scalars are not str/dict/list, so they fall through untouched and are never
    rewritten. Returns the path of every rewritten leaf.
    """
    # A callable repl (rather than a plain string) makes re.sub treat
    # ``replacement`` as a literal — a string repl would otherwise interpret
    # backslash sequences (e.g. "\1") in an arbitrary entity_id as a group
    # reference and raise.
    matches: list[list[Any]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, str):
                new_value = pattern.sub(lambda _m: replacement, value)
                if new_value != value:
                    node[key] = _styled_like(value, new_value)
                    matches.append([*path, key])
            elif isinstance(value, (dict, list)):
                matches.extend(_replace_tree(value, pattern, replacement, (*path, key)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            if isinstance(value, str):
                new_value = pattern.sub(lambda _m: replacement, value)
                if new_value != value:
                    node[index] = _styled_like(value, new_value)
                    matches.append([*path, index])
            elif isinstance(value, (dict, list)):
                matches.extend(_replace_tree(value, pattern, replacement, (*path, index)))
    return matches


def _styled_like(original: str, replacement: str) -> str:
    """Return ``replacement`` wrapped in the original scalar's quote style, if any."""
    if isinstance(original, ScalarString):
        # ScalarString subclasses str; the constructor's inferred type is Any.
        return cast(str, type(original)(replacement))
    return replacement


def _target_pattern(target: str) -> re.Pattern[str]:
    """Boundary-aware pattern matching ``target`` as a whole token anywhere in a string.

    Entity ids are made only of ``[a-z_]``, ``[a-z0-9_]`` and a separating dot,
    so every entity_id-shaped ``target`` starts and ends on a word character —
    which makes a plain ``\\b`` at each end exactly the right notion of "whole
    token": it matches a bare leaf (``sensor.foo``) and an embedded mention
    inside a larger string (``"{{ states('sensor.foo') }}"``), while rejecting
    a match that is only a prefix of a longer token (``sensor.foo_bar``) or
    glued onto other text (``asensor.foo``).
    """
    return re.compile(r"\b" + re.escape(target) + r"\b")


def _scan_tree(node: Any, pattern: re.Pattern[str], path: tuple[Any, ...] = ()) -> list[list[Any]]:
    """Return the path of every str leaf containing a whole-token match of pattern.

    ``!include``-tagged scalars are neither str, dict nor list, so they fall
    through untouched — their contents are scanned when the target file is
    reached via the include graph.
    """
    if isinstance(node, str):
        return [list(path)] if pattern.search(node) else []
    matches: list[list[Any]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            matches.extend(_scan_tree(value, pattern, (*path, key)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            matches.extend(_scan_tree(value, pattern, (*path, index)))
    return matches


def render_path(path: list[Any] | tuple[Any, ...]) -> str:
    """Render a path like ``views[0].cards[2].entity`` (mirrors Go jsonwalk)."""
    parts: list[str] = []
    for i, seg in enumerate(path):
        if isinstance(seg, int):
            parts.append(f"[{seg}]")
        else:
            parts.append(str(seg) if i == 0 else f".{seg}")
    return "".join(parts)


def _rel_to(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base).as_posix()
    except ValueError:
        return path.name
