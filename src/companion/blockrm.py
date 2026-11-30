"""``DELETE /v1/config/block``: remove one YAML key or list item from a file, and nothing else (D-11).

The route's three questions, each answered here before a byte is written:

* **Which node.** The address is the one ``ref scan`` prints
  (:func:`companion.refscan.render_path`: ``shell_command.old``,
  ``[3].sensor[0]``). That grammar does not escape a key, so ``a.b`` is either
  key ``a.b`` or key ``b`` under ``a``. It is therefore parsed *against the
  file's own keys* (:func:`resolve`): every reading that names a real node is
  collected, one is the node, two are a 400 naming both, none a 404.
* **Whose node.** Home Assistant builds one config from configuration.yaml and
  everything it includes; :func:`companion.loadgraph.load_mounts` says where
  each file's content lands in it. Through that table a node is placed where
  Home Assistant sees it, so an automation in ``automations.yaml``, in a
  package or behind ``!include_dir_merge_list`` is recognized alike, and so is
  an ``!include`` pointer whose target holds one. Typed config (automation,
  script, template, the helper domains) is refused, naming its own delete.
* **Which bytes.** :func:`companion.surgical.splice_out` draws the span and
  proves the cut, or refuses: there is no whole-file fallback.

Validation (C-6) and the backup (C-5) belong to the route, which shares them
with ``PUT``/``DELETE /v1/config/file``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from companion import surgical
from companion.backups import BACKUP_DIRNAME
from companion.loadgraph import Mount, load_mounts
from companion.paths import hactl_dir
from companion.refscan import include_tag, render_path
from companion.routes.helpers import ALLOWED_DOMAINS as HELPER_DOMAINS
from companion.yaml_resolver import round_trip_yaml

#: The config files this route edits. Anything else is not YAML Home Assistant could load.
YAML_SUFFIXES = (".yaml", ".yml")

#: Typed config, the route that removes one entry of it as one body, and what one entry is called.
TYPED: dict[str, tuple[str, str]] = {
    "automation": ("hactl auto delete <id>", "automation"),
    "script": ("hactl script delete <id>", "script"),
    "template": ("hactl tpl delete <unique_id>", "template block"),
    **{domain: ("hactl helper delete <id>", "helper") for domain in sorted(HELPER_DOMAINS)},
}

_HOMEASSISTANT = "homeassistant"
_PACKAGES = "packages"
_INDEX = re.compile(r"\[(\d+)\]")


class BlockRefusedError(Exception):
    """The removal may not happen; nothing was written. ``status`` is the HTTP answer."""

    def __init__(self, reason: str, status: int = 409) -> None:
        super().__init__(reason)
        self.status = status
        # The answer reads this, never ``str(exc)``: a message this module wrote, not a traceback.
        self.reason = reason


# ---------------------------------------------------------------------------
# the address
# ---------------------------------------------------------------------------


@dataclass
class Found:
    """One reading of an address: the composed steps to the node and its keys/indices in the loaded tree."""

    steps: list[surgical.Step] = field(default_factory=list)
    path: list[Any] = field(default_factory=list)


def _loaded_key(node: Any) -> Any:
    """A composed key node as the loaded tree holds it: an int for an int-tagged key, its text otherwise."""
    if str(node.tag).endswith(":int"):
        try:
            return int(node.value)
        except ValueError:
            return node.value
    return node.value


def resolve(root: Any, address: str) -> tuple[list[Found], str | None]:
    """Every node ``address`` can name in the composed tree ``root``, and an include it ran into, if any.

    A mapping key matches as its text (``.text`` after the first segment), an
    int key and a list index as ``[n]``: exactly what ``render_path`` prints, so
    every printed address resolves back. The second value describes the first
    ``!include`` scalar the address tried to step into, for the 404 that names
    the file to address instead.
    """
    found: list[Found] = []
    hit_include: list[str] = []

    def walk(node: Any, rest: str, first: bool, trail: Found) -> None:
        if not rest:
            found.append(Found(list(trail.steps), list(trail.path)))
            return
        if node.id == "sequence":
            match = _INDEX.match(rest)
            if match and int(match.group(1)) < len(node.value):
                index = int(match.group(1))
                walk(node.value[index], rest[match.end() :], False, _step(trail, node, index, index))
            return
        if node.id == "mapping":
            for position, (key, value) in enumerate(node.value):
                if key.id != "scalar" or not str(key.tag).endswith((":str", ":int")):
                    continue
                loaded = _loaded_key(key)
                token = f"[{loaded}]" if isinstance(loaded, int) else (key.value if first else f".{key.value}")
                if rest.startswith(token) and (len(rest) == len(token) or rest[len(token)] in ".["):
                    walk(value, rest[len(token) :], False, _step(trail, node, position, loaded))
            return
        tagged = include_tag(node)
        if tagged is not None and not hit_include:
            hit_include.append(f"{render_path(trail.path)} is `{tagged[0]} {tagged[1]}`")

    if root is not None:
        walk(root, address, True, Found())
    return found, (hit_include[0] if hit_include else None)


def _step(trail: Found, node: Any, position: int, key: Any) -> Found:
    return Found([*trail.steps, (node, position)], [*trail.path, key])


# ---------------------------------------------------------------------------
# whose node: the mount table
# ---------------------------------------------------------------------------


def _domain_name(key: Any) -> Any:
    """``sensor old`` → ``sensor``: Home Assistant reads a labelled key as its domain (wiring.domain_keys)."""
    return key.split(" ", 1)[0] if isinstance(key, str) else key


def _domain_level(at: tuple[Any, ...]) -> int | None:
    """Index of the domain key in the config position ``at``, or None while ``at`` is above every domain.

    Above means the config root, ``homeassistant`` itself and the ``packages``
    levels below it, which hold domains rather than being one.
    """
    if not at:
        return None
    if _domain_name(at[0]) != _HOMEASSISTANT:
        return 0
    if len(at) == 1:
        return None
    if at[1] != _PACKAGES:
        return 0
    return 3 if len(at) >= 4 else None


def domain_at(at: tuple[Any, ...]) -> str | None:
    """The integration owning config position ``at``: its top-level key, or the key inside a package."""
    if not at:
        return None
    level = _domain_level(at)
    name = _domain_name(at[level if level is not None else 0])
    return name if isinstance(name, str) else str(name)


def _holds_entries(value: Any) -> bool:
    """True when a domain key's value configures something: a non-empty mapping or list, or another scalar.

    An include scalar holds nothing by itself; what it includes is a mount of
    its own and is judged there. Null and empty collections hold nothing.
    """
    if value is None or include_tag(value) is not None:
        return False
    if isinstance(value, dict | list):
        return len(value) > 0
    return str(value).strip() != ""


def _typed_hit(at: tuple[Any, ...], value: Any) -> tuple[str, tuple[Any, ...]] | None:
    """The typed domain and position ``value`` (placed at ``at``) is, lies inside, or holds an entry of."""
    level = _domain_level(at)
    if level is None:
        children = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
        for key, child in children:
            hit = _typed_hit((*at, key), child)
            if hit is not None:
                return hit
        return None
    domain = _domain_name(at[level])
    if domain not in TYPED:
        return None
    if len(at) - level - 1 >= 1 or _holds_entries(value):
        return str(domain), at
    return None


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------


@dataclass
class BlockPlan:
    """A removal every check has passed: what goes, from which file, and what Home Assistant then sees."""

    root: Path  # the config directory, resolved
    target: Path  # the file, resolved
    rel: str  # config-relative
    key: str  # the address, as rendered
    source: str  # the file's text when planned
    cut: surgical.Cut
    loaded: bool
    domain: str | None
    orphaned: list[str]

    @property
    def takes_effect(self) -> str:
        if not self.loaded:
            return "never by itself: Home Assistant does not load this file"
        who = f"a reload of {self.domain}" if self.domain else "the reload of its domain"
        return f"after a restart of Home Assistant or {who}"


def refusal_reason(rel: str) -> str | None:
    """Why the config-relative file ``rel`` is never edited here, beyond the path guard (C-3), or None."""
    parts = [part.lower() for part in Path(rel).parts]
    if BACKUP_DIRNAME in parts:
        return f"{rel} is in a {BACKUP_DIRNAME} directory (hactl's backups and trash)"
    if parts and parts[0] == hactl_dir(Path()).name:
        return f"{rel} is in {Path(rel).parts[0]}/, hactl's own state, which is never edited (E-8)"
    return None


def _yaml() -> YAML:
    yaml = round_trip_yaml()
    yaml.preserve_quotes = True
    return yaml


def _read(root: Path, target: Path) -> tuple[str, str, Any, Any, YAML]:
    """``(rel, source, composed, loaded, yaml)`` for a file a removal may edit; :class:`BlockRefusedError` if none."""
    rel = os.path.relpath(target, root)
    if reason := refusal_reason(rel):
        raise BlockRefusedError(reason)
    if not target.name.lower().endswith(YAML_SUFFIXES):
        raise BlockRefusedError(f"{rel} is not a YAML file (*.yaml, *.yml)", status=400)
    if not target.is_file():
        raise BlockRefusedError(f"File not found: {rel}", status=404)

    source = surgical.read_source(root, target)
    yaml = _yaml()
    try:
        composed = yaml.compose(StringIO(source))
        data = yaml.load(StringIO(source))
    except YAMLError as exc:
        raise BlockRefusedError(f"{rel} does not parse as YAML ({exc.__class__.__name__}); nothing is removed") from exc
    return rel, source, composed, data, yaml


def plan(root: Path, target: Path, address: str) -> BlockPlan:
    """Every check a removal makes, in the dry run and the apply alike; :class:`BlockRefusedError` if one fails.

    ``target`` is the file as :func:`routes.config._resolve_config_path`
    returned it (confined, the path guard applied).
    """
    rel, source, composed, data, yaml = _read(root, target)

    readings, include = resolve(composed, address)
    if not readings:
        hint = f"; {include}, so address the entry in that file" if include else ""
        raise BlockRefusedError(f"{address} is not in {rel}{hint}", status=404)
    if len(readings) > 1:
        shown = " and ".join(_spelled(found.path) for found in readings[:2])
        raise BlockRefusedError(f"{address} names more than one node in {rel}: {shown}", status=400)
    found = readings[0]

    mounts, trees = load_mounts(root)
    here = [mount for mount in mounts if mount.file == str(target)]
    node_value = _value_at(data, found.path)
    for mount in here:
        hit = _typed_hit((*mount.prefix, *found.path), node_value)
        if hit is not None:
            raise BlockRefusedError(_typed_reason(address, rel, hit))

    local = tuple(found.path)
    dropped = [m for m in mounts if any(f == str(target) and p[: len(local)] == local for f, p in m.via)]
    for mount in dropped:
        hit = _typed_hit(mount.prefix, trees.get(mount.file))
        if hit is not None:
            raise BlockRefusedError(_typed_reason(address, rel, hit, through=os.path.relpath(mount.file, root)))

    # The bytes last: a typed owner is refused naming its own delete, whatever its layout.
    return _cut(root, target, rel, source, data, found, yaml, address, mounts, here, dropped)


def plan_entry(root: Path, target: Path, path: list[str], *, empty_parent: bool = False) -> BlockPlan:
    """The removal of one typed entry at exactly ``path`` in ``target``, for the delete that owns it (D-14).

    :func:`plan` refuses typed config and names its own delete; this is how
    that delete reaches the same cut when the entry sits under a key — a helper
    written inline in ``configuration.yaml`` (``input_boolean: {<id>: ...}``) or
    in a package. ``path`` is a list of literal keys, never parsed as an
    address: the caller already knows which key holds the domain (a labelled
    ``input_boolean extra:`` included). ``empty_parent`` lets the last entry
    under its parent go, leaving the parent key empty (null), which Home
    Assistant loads as a domain with no entries (D-14, verified live for a
    top-level key and for a package). Every other check, the proof of the cut
    included, is :func:`plan`'s.
    """
    rel, source, composed, data, yaml = _read(root, target)
    found = _exact(composed, path)
    address = render_path(list(path))
    if found is None:
        raise BlockRefusedError(f"{address} is not in {rel}", status=404)
    mounts, _trees = load_mounts(root)
    here = [mount for mount in mounts if mount.file == str(target)]
    local = tuple(found.path)
    dropped = [m for m in mounts if any(f == str(target) and p[: len(local)] == local for f, p in m.via)]
    return _cut(root, target, rel, source, data, found, yaml, address, mounts, here, dropped, empty_parent)


def _exact(root: Any, path: list[str]) -> Found | None:
    """The node at the literal mapping keys ``path`` in the composed tree, or None."""
    trail = Found()
    node = root
    for segment in path:
        if node is None or node.id != "mapping":
            return None
        for position, (key, value) in enumerate(node.value):
            if key.id == "scalar" and key.value == segment:
                trail = _step(trail, node, position, _loaded_key(key))
                node = value
                break
        else:
            return None
    return trail if trail.steps else None


def _cut(
    root: Path,
    target: Path,
    rel: str,
    source: str,
    data: Any,
    found: Found,
    yaml: YAML,
    address: str,
    mounts: list[Mount],
    here: list[Mount],
    dropped: list[Mount],
    empty_parent: bool = False,
) -> BlockPlan:
    still = {m.file for m in mounts if m not in dropped}
    orphaned = sorted({os.path.relpath(m.file, root) for m in dropped if m.file not in still})
    try:
        cut = surgical.splice_out(source, found.steps, data, found.path, yaml, empty_parent=empty_parent)
    except surgical.SpliceRefusedError as exc:
        raise BlockRefusedError(f"{address} in {rel} cannot be removed: {exc.reason}") from exc

    return BlockPlan(
        root=root,
        target=target,
        rel=rel,
        key=render_path(found.path),
        source=source,
        cut=cut,
        loaded=bool(here),
        domain=domain_at((*here[0].prefix, *found.path)) if here else None,
        orphaned=orphaned,
    )


def _spelled(path: list[Any]) -> str:
    """A reading of an ambiguous address, each key quoted so the two can be told apart."""
    return "".join(f"[{seg}]" if isinstance(seg, int) else f"[{seg!r}]" for seg in path)


def _value_at(data: Any, path: list[Any]) -> Any:
    node = data
    for segment in path:
        node = node[segment]
    return node


def _typed_reason(address: str, rel: str, hit: tuple[str, tuple[Any, ...]], *, through: str | None = None) -> str:
    domain, at = hit
    command, kind = TYPED[domain]
    where = f", through {through}" if through else ""
    return (
        f"{address} in {rel} is, holds or lies inside {kind} config Home Assistant loads ({render_path(list(at))}"
        f"{where}). Typed config has its own delete, which removes one {kind} as one body: {command}"
    )


def unchanged(plan_: BlockPlan) -> bool:
    """True if the file still holds exactly the text the plan was made from (the apply asks before writing)."""
    try:
        return surgical.read_source(plan_.root, plan_.target) == plan_.source
    except OSError:
        return False


def write(plan_: BlockPlan) -> None:
    """Write the cut file, keeping its line endings (the cut never re-emits a byte)."""
    with open(plan_.target, "w", encoding="utf-8", newline="") as stream:
        stream.write(plan_.cut.result)


__all__ = ["TYPED", "BlockPlan", "BlockRefusedError", "Mount", "plan", "plan_entry", "resolve", "unchanged", "write"]
