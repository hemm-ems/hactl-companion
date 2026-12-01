"""Search sources beyond the ``!include`` graph: ESPHome node configs and config-entry options (hactl #199).

The ``ref`` routes walk one source by default, ``config``: ``configuration.yaml``
and every file it ``!include``s (:func:`companion.refscan.iter_config_trees`).
Two other places on a real instance hold entity references that a rename or a
delete leaves dangling, and a caller can now ask for them **per request**:

``esphome``
    Every ``*.yaml`` under ``esphome/``, recursively. Home Assistant never reads
    these files, the ESPHome add-on compiles them into firmware, and a node with
    ``platform: homeassistant`` sensors or ``homeassistant.action`` calls names HA
    entity ids in them.
``entries``
    The ``options`` of Home Assistant's config entries, read from
    ``.storage/core.config_entries``. Every UI-created helper keeps its source
    entities there (``group`` members, ``min_max`` inputs, a template helper's
    Jinja), because :class:`homeassistant.helpers.schema_config_entry_flow.SchemaConfigFlowHandler`
    creates each entry with ``data={}`` and ``options=<user input>``.

Opt-in rather than widened by default, because the route default is part of a
verdict elsewhere: hactl's policy enforcement asks ``ref grep`` whether a registry
edit reaches an automation's targets (hactl D-186), and a default that silently
grew would shift those verdicts (decision of 2026-11-26).

Neither source is writable through this service, and ``ref replace`` never writes
either (C-19). An ESPHome edit changes nothing until the node is recompiled and
flashed; HA owns ``.storage`` in memory and overwrites the file, so the only
write path for an option is the integration's options flow. A replace that was
asked to cover them reports their hits as ``unwritable`` instead.

**What is never read** (C-3): the ``data`` of a config entry, which holds the
integration's credentials in cleartext, and its subentries, whose only payload is
also called ``data`` and can carry a credential of its own (HA 2026.11.2 source:
``teslemetry``'s energy-site subentry stores the local gateway password there).
No core helper declares a subentry type, so leaving them unread costs the helper
case nothing; the one known reference it misses is ``bayesian``'s observations
(entity ids in subentry ``data``, an integration of type ``service``).

The reader below is a fixed-key, in-service reader of one ``.storage`` file,
like ``routes/related.py``; it is outside the path guard because no caller
supplies the path, and it copies three identity fields and
``options`` out of each entry and nothing else.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from companion.pathguard import confine, is_denied, is_denied_path
from companion.refscan import (
    SKIP_MISSING,
    SKIP_UNPARSEABLE,
    SKIP_UNREADABLE,
    EntityRef,
    ScanHit,
    SkipLog,
    SkipOrigin,
    _record_skip,
    _scan_tree,
    _target_pattern,
    entity_refs,
    render_path,
)
from companion.yaml_resolver import ConfigYamlError, include_dir_files

logger = logging.getLogger(__name__)

SOURCE_CONFIG = "config"
SOURCE_ESPHOME = "esphome"
SOURCE_ENTRIES = "entries"

#: Every source a request may name, in the order answers list them.
ALL_SOURCES: tuple[str, ...] = (SOURCE_CONFIG, SOURCE_ESPHOME, SOURCE_ENTRIES)

#: The answer when a request names none: exactly what these routes searched
#: before ``sources`` existed. Changing it changes hactl policy verdicts.
DEFAULT_SOURCES: tuple[str, ...] = (SOURCE_CONFIG,)

#: Sources a search may cover and a write never touches (C-19).
SEARCH_ONLY_SOURCES: frozenset[str] = frozenset({SOURCE_ESPHOME, SOURCE_ENTRIES})

#: Where the ESPHome add-on keeps node configs, relative to the config dir.
ESPHOME_DIR = "esphome"

#: The one ``.storage`` file this module reads, by a key fixed here.
CONFIG_ENTRIES_LOCATION = ".storage/core.config_entries"

#: Config-entry domains whose options ``ref grep`` and ``ref entities`` search. Every core helper
#: whose config flow is a ``SchemaConfigFlowHandler`` (HA 2026.11.2: integration
#: manifest ``integration_type: helper`` and ``config_flow.py`` built on that
#: handler). That handler stores the whole user input in ``options`` and nothing
#: in ``data``, and none of these flows asks for a credential.
#:
#: An allowlist because ``grep`` returns the matching string itself
#: (``matched_value``) and accepts a regex: over *every* entry's options,
#: ``regex=true&term=.`` would return each option value on the instance, and
#: options do hold credentials outside the helpers (``forecast_solar`` keeps its
#: API key there, from its options flow). A domain missing here is not searched,
#: which fails closed. ``otp`` is a helper and absent on purpose: its flow is not
#: schema-based and its token lives in ``data``. ``ref scan`` and ``ref replace``
#: read every entry, because they report only the caller's own target back.
#: ``ref entities`` returns text it found too, every entity-shaped token, and a
#: credential can hold one (``my.secret_pw``, a fragment of a token), so it reads
#: these domains only (D-10).
GREP_ENTRY_DOMAINS: frozenset[str] = frozenset(
    {
        "derivative",
        "filter",
        "generic_hygrostat",
        "generic_thermostat",
        "group",
        "history_stats",
        "integration",
        "min_max",
        "mold_indicator",
        "random",
        "statistics",
        "switch_as_x",
        "template",
        "threshold",
        "tod",
        "trend",
        "utility_meter",
    }
)

#: ``searched[].scope`` for the ``entries`` source.
ENTRIES_SCOPE_ALL = "all"
ENTRIES_SCOPE_HELPERS = "helpers"

ESPHOME_UNWRITABLE_REASON = "esphome (reflash needed)"


def entry_unwritable_reason(entry_id: str) -> str:
    return f"config entry {entry_id} (use the options flow)"


def entry_location(entry_id: str) -> str:
    """How a config-entry hit is located: never a file path, so no file route can be handed it."""
    return f"config_entry:{entry_id}"


class SourcesError(ValueError):
    """A ``sources`` value this service does not know; the message is the 400 text."""


def check_sources(raw: str | None) -> tuple[tuple[str, ...], str | None]:
    """The sources a request names, in :data:`ALL_SOURCES` order, duplicates folded,
    or ``((), reason)`` when the value is refused.

    ``None`` (the parameter was not sent) is :data:`DEFAULT_SOURCES`. An empty
    value, an empty item, or a name outside :data:`ALL_SOURCES` is refused: a
    misspelt ``esphom`` answered as a config-only search would be read as
    "searched ESPHome, found nothing". The reason is returned, not raised, so a
    route answers its own text and never an exception's.
    """
    if raw is None:
        return DEFAULT_SOURCES, None
    names = [part.strip() for part in raw.split(",")]
    valid = ", ".join(ALL_SOURCES)
    if not any(names) or "" in names:
        return (), f"sources must be a comma-separated list of {valid}; got {raw!r}"
    unknown = sorted({name for name in names if name not in ALL_SOURCES})
    if unknown:
        return (), f"unknown source(s) {', '.join(unknown)}: valid sources are {valid}"
    return tuple(source for source in ALL_SOURCES if source in names), None


def parse_sources(raw: str | None) -> tuple[str, ...]:
    """:func:`check_sources`, raising :class:`SourcesError` on a refused value."""
    sources, problem = check_sources(raw)
    if problem is not None:
        raise SourcesError(problem)
    return sources


# ---------------------------------------------------------------------------
# What was searched
# ---------------------------------------------------------------------------


@dataclass
class SearchedSource:
    source: str
    unit: str  # "files" or "entries": what `count` counts
    present: bool  # False: the source does not exist on this instance (no esphome/ dir)
    count: int = 0
    scope: str | None = None  # entries only: ENTRIES_SCOPE_*

    def wire(self) -> dict[str, Any]:
        row: dict[str, Any] = {"source": self.source, self.unit: self.count, "present": self.present}
        if self.scope is not None:
            row["scope"] = self.scope
        return row


@dataclass
class SearchedLog:
    """One row per source a request covered, so an answer can name what it searched.

    A miss is only as strong as its scope. Without this a caller can say "no hit in
    any config file" while ``esphome/`` was never opened (hactl #199's report).
    """

    rows: list[SearchedSource] = field(default_factory=list)

    def open(self, source: str, unit: str, *, present: bool, scope: str | None = None) -> SearchedSource:
        row = SearchedSource(source, unit, present, scope=scope)
        self.rows.append(row)
        return row

    def fields(self, *, asked: bool) -> dict[str, Any]:
        """``searched``, only when the request named ``sources`` at all.

        A request that does not name them gets the response this service sent
        before the parameter existed, byte for byte: that is how "the route
        default stays exactly as today" is kept, and what the existing
        byte-identity tests go on proving. ``sources=config`` asks for today's
        search *with* the new fields.
        """
        return {"searched": [row.wire() for row in self.rows]} if asked else {}


def config_counter(base: str | Path, searched: SearchedLog, entry_file: str = "configuration.yaml") -> SearchedSource:
    """Open the ``config`` row; the config walk counts into it through ``on_read``."""
    return searched.open(SOURCE_CONFIG, "files", present=(Path(base) / entry_file).is_file())


# ---------------------------------------------------------------------------
# esphome
# ---------------------------------------------------------------------------

_STR_TAG = "tag:yaml.org,2002:str"


def _tag(node: Node) -> str:
    tag = node.tag
    return str(getattr(tag, "value", tag))


def _node_to_tree(node: Node, seen: set[int]) -> Any:
    """A searchable tree from a composed node graph, with no constructor involved.

    Composing builds nodes and resolves anchors; it never applies a merge key or
    asks for a tag's constructor. Those are the two places a Home Assistant or
    ruamel loader refuses an ESPHome file: ``<<: !include common.yaml`` is a merge
    whose value is still a tagged scalar (``ConstructorError: expected a mapping
    ... for merging``), and ``!lambda``, ``!extend``, ``!remove`` have no
    constructor at all. Here ``<<`` is an ordinary key, a tagged scalar is its
    text (a lambda's C++ body, an include's file name, a secret's *name*), and a
    tagged mapping (``!include {file: ..., vars: ...}``) is a mapping. ESPHome's
    ``${substitution}`` is ordinary text either way.

    An alias is not expanded: its content is reported once, where the anchor
    writes it, which is where it would have to be changed. That also bounds the
    walk on an alias-heavy document. Scalars that are not strings (numbers,
    booleans, null) become ``None`` and are not searched, the rule the config
    half applies.
    """
    if id(node) in seen:
        return None
    seen.add(id(node))
    if isinstance(node, ScalarNode):
        tag = _tag(node)
        return str(node.value) if tag == _STR_TAG or tag.startswith("!") else None
    if isinstance(node, SequenceNode):
        return [_node_to_tree(child, seen) for child in node.value]
    if isinstance(node, MappingNode):
        tree: dict[str, Any] = {}
        for key_node, value_node in node.value:
            key = str(key_node.value) if isinstance(key_node, ScalarNode) else "?"
            tree[key] = _node_to_tree(value_node, seen)
        return tree
    return None


def load_esphome_tree(text: str) -> Any:
    """Parse one ESPHome node file into a searchable tree. Raises ``YAMLError`` on a syntax error."""
    documents = [_node_to_tree(doc, set()) for doc in YAML(typ="rt").compose_all(text) if doc is not None]
    if not documents:
        return None
    return documents[0] if len(documents) == 1 else documents


def iter_esphome_trees(
    base: str | Path,
    *,
    skipped: SkipLog | None,
    searched: SearchedLog | None,
) -> Iterator[tuple[str, Any]]:
    """Yield ``(location, tree)`` for every ESPHome node file.

    The files are the ones :func:`companion.yaml_resolver.include_dir_files`
    lists for ``esphome/``: recursive, ``*.yaml`` only, every dot-prefixed file
    and directory skipped (so ``.esphome/``, the add-on's build cache, is never
    entered). ``secrets.yaml`` is not a node config and is never opened (C-3);
    it is not counted and not recorded as skipped either, because it exists on
    nearly every instance and would otherwise mark every answer partial.

    A file that does not parse is recorded ``unparseable`` and the walk goes on.
    That is never a 500, unlike the config half, where a syntax error in a file
    HA reads is a broken instance; an ESPHome node HA cannot read is normal.
    No ``esphome/`` directory is ``present: false``, not an error.
    """
    base_path = Path(base).resolve()
    directory = base_path / ESPHOME_DIR
    row = searched.open(SOURCE_ESPHOME, "files", present=directory.is_dir()) if searched is not None else None
    if not directory.is_dir():
        return
    try:
        files = include_dir_files(directory, base_path)
    except ValueError:
        # `esphome` is a symlink out of the config directory (C-3).
        _record_skip(skipped, ESPHOME_DIR, SKIP_UNREADABLE)
        return
    seen: set[str] = set()
    for abs_path in files:
        if str(abs_path) in seen:
            continue
        seen.add(str(abs_path))
        location = _location(abs_path, base_path)
        if is_denied(abs_path.name):
            continue
        # A node stands alone: this walk lists every node file itself and follows no include,
        # so an unread node hides nothing but its own text (D-16).
        origin = SkipOrigin(abs_path)
        try:
            confined = confine(base_path, abs_path)
            if is_denied_path(confined, base_path):
                raise PermissionError(location)
            text = confined.read_text(encoding="utf-8")
        except UnicodeDecodeError:  # before ValueError, which it subclasses
            _record_skip(skipped, location, SKIP_UNPARSEABLE, origin)
            continue
        except FileNotFoundError:
            _record_skip(skipped, location, SKIP_MISSING, origin)
            continue
        except (ValueError, OSError):  # outside the config dir; refused; permissions
            _record_skip(skipped, location, SKIP_UNREADABLE, origin)
            continue
        try:
            tree = load_esphome_tree(text)
        except YAMLError as exc:
            # The skip says only `unparseable`; the log says why and where, so the next one is not a
            # mystery (hactl-companion #166). Built from ruamel's problem and mark, never its str(),
            # which quotes the source line.
            logger.warning("esphome source skipped: %s", ConfigYamlError.from_error(location, exc))
            _record_skip(skipped, location, SKIP_UNPARSEABLE, origin)
            continue
        except RecursionError:
            logger.warning("esphome source skipped: %s: nested too deeply to read", location)
            _record_skip(skipped, location, SKIP_UNPARSEABLE, origin)
            continue
        if row is not None:
            row.count += 1
        yield location, tree


def _location(path: Path, base: Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.name


# ---------------------------------------------------------------------------
# entries
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EntryOptions:
    """The only part of a config entry this service reads. There is no ``data`` field to fill."""

    entry_id: str
    domain: str
    title: str
    options: dict[str, Any]

    @property
    def location(self) -> str:
        return entry_location(self.entry_id)


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def iter_entry_options(
    base: str | Path,
    *,
    skipped: SkipLog | None,
    searched: SearchedLog | None,
    domains: frozenset[str] | None = None,
) -> Iterator[EntryOptions]:
    """Yield the options of every config entry (``domains=None``) or of the named domains.

    Reads ``.storage/core.config_entries`` by its fixed key and copies
    ``entry_id``, ``domain``, ``title`` and ``options`` out of each entry; the
    parsed document is dropped when this returns. ``data`` and ``subentries`` are
    never copied. The file trails HA's memory by about a second (``SAVE_DELAY = 1``
    in ``homeassistant/config_entries.py``), so an entry created a moment ago may
    not be here yet.
    """
    base_path = Path(base).resolve()
    scope = ENTRIES_SCOPE_ALL if domains is None else ENTRIES_SCOPE_HELPERS
    try:
        # A fixed key, never a caller's path: `confine` only proves the file did
        # not get symlinked out of the config directory.
        store = confine(base_path, CONFIG_ENTRIES_LOCATION)
    except ValueError:
        if searched is not None:
            searched.open(SOURCE_ENTRIES, "entries", present=True, scope=scope)
        _record_skip(skipped, CONFIG_ENTRIES_LOCATION, SKIP_UNREADABLE)
        return
    present = os.path.isfile(store)
    row = searched.open(SOURCE_ENTRIES, "entries", present=present, scope=scope) if searched is not None else None
    if not present:
        return
    try:
        raw = json.loads(store.read_text(encoding="utf-8"))
    except OSError:
        _record_skip(skipped, CONFIG_ENTRIES_LOCATION, SKIP_UNREADABLE)
        return
    except ValueError:  # JSONDecodeError, UnicodeDecodeError
        _record_skip(skipped, CONFIG_ENTRIES_LOCATION, SKIP_UNPARSEABLE)
        return
    data = raw.get("data") if isinstance(raw, dict) else None
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        _record_skip(skipped, CONFIG_ENTRIES_LOCATION, SKIP_UNPARSEABLE)
        return
    picked: list[EntryOptions] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("entry_id"), str) or not entry["entry_id"]:
            continue
        domain = _string(entry.get("domain"))
        if domains is not None and domain not in domains:
            continue
        options = entry.get("options")
        picked.append(
            EntryOptions(
                entry_id=entry["entry_id"],
                domain=domain,
                title=_string(entry.get("title")),
                options=options if isinstance(options, dict) else {},
            )
        )
    del raw, data, entries
    for item in picked:
        if row is not None:
            row.count += 1
        yield item


# ---------------------------------------------------------------------------
# Whole-token scan over the search-only sources
# ---------------------------------------------------------------------------


def scan_extra_sources(
    base: str | Path,
    target: str,
    sources: tuple[str, ...],
    *,
    skipped: SkipLog | None,
    searched: SearchedLog | None,
) -> list[ScanHit]:
    """``ref scan``'s whole-token match over ``esphome`` and ``entries``, when asked for.

    The ``config`` half is :func:`companion.refscan.scan_yaml_for_literal`; this
    is the same matcher (:func:`companion.refscan._target_pattern`) over the other
    two. Entries are read in full here (every domain), because a hit reports
    only ``target`` back, never the option's text.
    """
    pattern = _target_pattern(target)
    hits: list[ScanHit] = []
    if SOURCE_ESPHOME in sources:
        for location, tree in iter_esphome_trees(base, skipped=skipped, searched=searched):
            hits.extend(
                ScanHit(location, render_path(path), target, source=SOURCE_ESPHOME)
                for path in _scan_tree(tree, pattern)
            )
    if SOURCE_ENTRIES in sources:
        for entry in iter_entry_options(base, skipped=skipped, searched=searched):
            hits.extend(
                ScanHit(
                    entry.location,
                    render_path(path),
                    target,
                    source=SOURCE_ENTRIES,
                    entry_id=entry.entry_id,
                    domain=entry.domain,
                    title=entry.title,
                )
                for path in _scan_tree({"options": entry.options}, pattern)
            )
    hits.sort(key=lambda h: (h.location, h.path))
    return hits


def scan_extra_sources_for_entities(
    base: str | Path,
    sources: tuple[str, ...],
    *,
    skipped: SkipLog | None,
    searched: SearchedLog | None,
) -> list[EntityRef]:
    """``ref entities``' enumeration over ``esphome`` and ``entries``, when asked for (hactl-companion #169).

    The config half is :func:`companion.refscan.scan_yaml_for_entities`; this is
    the same leaf walk (:func:`companion.refscan.entity_refs`) over the readers
    ``ref scan`` uses. Over entries it reads :data:`GREP_ENTRY_DOMAINS` only, as
    ``ref grep`` does: every token found is sent back, so over every entry a
    credential with an entity-shaped fragment would be too (D-10).
    """
    refs: list[EntityRef] = []
    if SOURCE_ESPHOME in sources:
        for location, tree in iter_esphome_trees(base, skipped=skipped, searched=searched):
            refs.extend(dataclasses.replace(ref, source=SOURCE_ESPHOME) for ref in entity_refs(tree, location))
    if SOURCE_ENTRIES in sources:
        for entry in iter_entry_options(base, skipped=skipped, searched=searched, domains=GREP_ENTRY_DOMAINS):
            refs.extend(
                dataclasses.replace(
                    ref, source=SOURCE_ENTRIES, entry_id=entry.entry_id, domain=entry.domain, title=entry.title
                )
                for ref in entity_refs({"options": entry.options}, entry.location)
            )
    refs.sort(key=lambda r: (r.location, r.path))
    return refs


def unwritable_records(hits: list[ScanHit], replacement: str) -> list[dict[str, Any]]:
    """``ref replace``'s report for hits it found and will not write (C-19)."""
    records: list[dict[str, Any]] = []
    for hit in hits:
        record: dict[str, Any] = {
            "source": hit.source,
            "location": hit.location,
            "path": hit.path,
            "before": hit.matched_value,
            "after": replacement,
        }
        if hit.source == SOURCE_ENTRIES and hit.entry_id is not None:
            record["reason"] = entry_unwritable_reason(hit.entry_id)
            record.update(hit.entry_fields())
        else:
            record["reason"] = ESPHOME_UNWRITABLE_REASON
        records.append(record)
    return records


def unwritable_fields(records: list[dict[str, Any]]) -> dict[str, Any]:
    """``unwritable`` is absent unless there is something in it, like ``skipped``."""
    return {"unwritable": records} if records else {}
