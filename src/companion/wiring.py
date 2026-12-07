"""Prove Home Assistant actually reads a file before a route writes to it.

Every YAML-backed create route in this service picks its target file *by naming
convention* — ``template.yaml``, ``scripts.yaml``, ``automations.yaml``,
``<helper_domain>.yaml``. Convention is not wiring: HA only reads such a file if
``configuration.yaml`` carries a top-level key for the domain that ``!include``s
it. Without that key the write lands on disk, the route answers ``201 created``
and the entity never appears — the file HA never read (D46).

``routes/helpers.py`` has carried a private version of this check since the
helper domains shipped (HA's default onboarding config wires no helper domain,
so the failure was routine there). ``template``/``script``/``automation`` never
got it — the same rule, forgotten by routes #N. This module is that rule, once,
for everyone, and it is deliberately faithful to HA on two points:

* **Labelled domain keys.** HA's ``extract_domain_configs`` matches
  ``^<domain>(| .+)$``, so ``automation ui:`` and ``template legacy:`` are real,
  documented configurations. A guard that only looked for the bare ``domain:``
  key would refuse a wired instance — a guard that is wrong in the strict
  direction breaks working setups, which is how guards get deleted.
* **Follow the include, do not assume the name.** ``template: !include
  my_templates.yaml`` means HA reads *that* file; the conventional name is only
  the default. The whole route family resolves through here, so a create and the
  list/get/delete that follow it can never disagree about which file is real.

The check is intentionally answerable from ``configuration.yaml`` alone. Its
known blind spot is the ``homeassistant: packages:`` mechanism, where a domain
may be configured from inside a package file; such an instance is refused with
an explanatory message rather than written to on a guess. ``PUT /v1/config/file``
(path named by the caller, validated by HA's ``check_config`` — C-6) remains the
escape hatch for any layout this module cannot prove.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from aiohttp import web
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from companion.config_errors import ConfigShapeError, config_location, parse_config
from companion.includes import (
    CONFIGURATION_FILE,
    MAPPING_TAGS,
    TAG_RULES,
    dir_members,
    entry_kind,
    unresolved_reason,
)
from companion.pathguard import confine, is_denied_path, is_within
from companion.surgical import read_source
from companion.yaml_resolver import ConfigYamlError

yaml = YAML()
yaml.preserve_quotes = True

PACKAGES_KEY = "packages"


class NotWiredError(Exception):
    """Home Assistant does not read the file this domain would be written to.

    Carries a message naming what was found and what to do about it; routes
    surface ``reason`` in the C-8 error envelope.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _tag_of(node: Any) -> str | None:
    """Return the ruamel YAML tag (e.g. ``!include``) of a loaded node, or None."""
    tag = getattr(node, "tag", None)
    return getattr(tag, "value", None) if tag is not None else None


def _contained_path(base: str | Path, relative: str, context: str | None = None) -> Path:
    """Resolve ``relative`` under ``base``, refusing traversal and denied names.

    The include target comes from a user-authored ``configuration.yaml``, so it
    is untrusted input on the same footing as a query parameter (C-3).

    Every path this module hands out goes through here, the conventional-name
    fallbacks included. Those look like constants at the call sites that matter
    most (``automations.yaml``), but the helper routes build theirs from the
    ``?domain=`` query parameter — so "it is a literal" was true of some callers
    and not of the class, which is the shape of every C-3 hole this project has
    had.

    ``context`` is the directory of the file the include is written in, as the
    include chain names it: Home Assistant joins an include to it (D-28). None is
    the config directory itself.
    """
    base_path = Path(base).resolve()
    try:
        target = confine(base_path, os.path.join(context, relative) if context is not None else relative)
    except ValueError:
        msg = f"'{relative}' is included from outside the config directory; refusing to write there"
        raise NotWiredError(msg) from None
    if is_denied_path(target, base_path):
        msg = f"access to '{relative}' is denied"
        raise NotWiredError(msg)
    return target


def domain_keys(config: dict[str, Any], domain: str) -> list[str]:
    """Every key in ``config`` that HA treats as configuring ``domain``.

    Mirrors ``homeassistant.config.extract_domain_configs``: the bare key plus
    any ``<domain> <label>`` form. That HA really honours the labelled form is
    checked against a live instance by
    ``tests/integration/test_live.py::TestIncludeWiring::test_labelled_domain_key_is_live_config``,
    which wires an automation through ``automation <label>:``, reloads, and reads
    the resulting entity back out of HA.
    """
    pattern = re.compile(rf"^{re.escape(domain)}(| .+)$")
    return [key for key in config if isinstance(key, str) and pattern.match(key)]


def _has_packages(config: dict[str, Any]) -> bool:
    """True if ``homeassistant: packages:`` is present — this module's blind spot.

    A domain configured from inside a package file has no top-level key here, so
    the refusal below would otherwise tell the user to add an ``!include`` they
    may not want. Naming the mechanism turns a confusing refusal into an
    actionable one.
    """
    ha_section = config.get("homeassistant")
    return isinstance(ha_section, dict) and PACKAGES_KEY in ha_section


def _load_configuration(base: str | Path) -> dict[str, Any]:
    """Parse ``configuration.yaml``, or raise :class:`NotWiredError` saying why not.

    Every failure mode is folded into ``NotWiredError`` on purpose. This
    function sits under *read* routes too (via :func:`readable_domain_files`),
    and an unparseable ``configuration.yaml`` must not turn ``GET
    /v1/config/scripts`` — which never needed to read it before — into a 500.
    Unwired and unreadable are the same fact from the caller's side: nothing
    here can prove Home Assistant reads the target file.
    """
    config_path = _contained_path(base, CONFIGURATION_FILE)
    if not config_path.is_file():
        msg = f"{CONFIGURATION_FILE} not found; cannot prove Home Assistant reads anything"
        raise NotWiredError(msg)
    try:
        with open(config_path, encoding="utf-8") as f:
            data = yaml.load(f)
    except (YAMLError, OSError, UnicodeDecodeError) as exc:
        msg = (
            f"{CONFIGURATION_FILE} could not be read as YAML ({exc.__class__.__name__}), so nothing "
            f"about it can be proven: {exc}"
        )
        raise NotWiredError(msg) from exc
    if not isinstance(data, dict):
        msg = f"{CONFIGURATION_FILE} is not a top-level mapping"
        raise NotWiredError(msg)
    return data


def wired_target(base: str | Path, domain: str, conventional_file: str) -> Path:
    """Return the file HA reads for ``domain``, or raise :class:`NotWiredError`.

    ``conventional_file`` is only used to build the advice in the failure
    message and to disambiguate a config that wires the domain from several
    labelled keys; the returned path always follows the ``!include`` actually
    present.
    """
    config = _load_configuration(base)
    keys = domain_keys(config, domain)
    if not keys:
        msg = (
            f"{CONFIGURATION_FILE} has no top-level '{domain}:' key, so Home Assistant never reads "
            f"{conventional_file} — the entry would be written and ignored. "
            f"Add '{domain}: !include {conventional_file}' first."
        )
        if _has_packages(config):
            msg += (
                f" (This config also uses 'homeassistant: {PACKAGES_KEY}:'. If {domain} is configured from "
                f"inside a package, this route cannot tell which package file a new entry belongs in — "
                f"write that file directly with PUT /v1/config/file.)"
            )
        raise NotWiredError(msg)

    default_target = _contained_path(base, conventional_file)
    includes: list[tuple[str, Path]] = []
    rejected: list[str] = []

    for key in keys:
        value = config[key]
        tag = _tag_of(value)
        if tag == "!include":
            includes.append((key, _contained_path(base, str(value.value).strip())))
        elif tag is not None and tag in TAG_RULES and TAG_RULES[tag].directory:
            rejected.append(f"'{key}:' uses {tag}, which cannot be targeted for a single new entry")
        else:
            rejected.append(f"'{key}:' is defined inline, and appending to an inline mapping is not safe")

    if not includes:
        msg = (
            f"Home Assistant reads {domain} config, but not from a file this route can extend: "
            + "; ".join(rejected)
            + f". Write the file directly (PUT /v1/config/file) or add '{domain}: !include {conventional_file}'."
        )
        raise NotWiredError(msg)

    for _key, target in includes:
        if target == default_target:
            return target
    if len(includes) == 1:
        return includes[0][1]

    listed = ", ".join(f"{key} -> {target.name}" for key, target in includes)
    msg = (
        f"{CONFIGURATION_FILE} wires {domain} from several files ({listed}); "
        f"which one a new entry belongs in is ambiguous. Write the chosen file directly (PUT /v1/config/file)."
    )
    raise NotWiredError(msg)


# ---------------------------------------------------------------------------
# Reading: where a domain's entries actually ARE
# ---------------------------------------------------------------------------
#
# Live-fire #105. The read routes resolved through the CREATE path's question —
# "which single file may I safely append to?" — and inherited its refusals. For
# an inline domain, a directory include, or a package, that question has no
# answer, so the read fell back to the conventional `<domain>.yaml`, which on
# such an instance does not exist. `GET /v1/config/helpers` returned nothing for
# a domain holding three helpers and `GET /v1/config/helper` 404'd under a
# message listing files the helper is not in.
#
# The read question is a different one and has a different shape: not "which
# file may I write" but "which files hold entries". Answering it needs HA's own
# rules, read from `annotatedyaml.loader` rather than assumed:
#
#   * every `!include_dir_*` walks its directory RECURSIVELY (`os.walk`),
#     matching `*.yaml`, skipping dot-prefixed names and `secrets.yaml`;
#   * `!include_dir_merge_named` and `!include_dir_merge_list` merge each file's
#     own top-level structure — so a member file's root IS the domain's config;
#   * `!include_dir_named` and `!include_dir_list` do NOT. There the entry's
#     identity comes from the FILE (its name, or its position), not from
#     anything written in the document. That is a third entry model and it is
#     declared debt below rather than guessed at.
#
# Those rules live in `companion.includes` (D-28): `dir_members` is the member
# rule and `entry_kind` the per-domain one, shared with `ent related`.

#: How a file holds a domain's entries — which decides whether one can be spliced.
#:
#: ``root``    the file's root IS the domain's collection (an ``!include`` target,
#:             or the conventional file of an unwired domain)
#: ``member``  the same, as one member of a merging directory include
#: ``keyed``   the collection sits under ``key_path`` (inline, or a package)
#: ``single``  the file is ONE entry (a ``!include_dir_list`` member of a list domain)
KINDS = ("root", "member", "keyed", "single")


class UnresolvedWiringError(Exception):
    """A domain is wired through an include this module does not resolve (D-27).

    Raised only by a strict read. The message names the key, the tag and the
    reason; a route answers it with 409 rather than reading a fallback file Home
    Assistant does not load, or a partial view that silently leaves entries out.
    The answer is built from ``reason``, never ``str(exc)`` (CodeQL
    py/stack-trace-exposure).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class DomainFile:
    """One file holding config for a domain, and how to reach it inside that file.

    ``key_path`` is empty when the file's root IS the domain's config — an
    ``!include`` target, or a member of a merging directory include. It is
    non-empty when the config sits under keys, which is what an inline domain
    (``configuration.yaml``) and a package file look like. ``kind`` (one of
    :data:`KINDS`) says which.

    That distinction is the whole reason this type exists rather than a bare
    ``Path``. Reading is the same either way; WRITING is not. ``surgical`` splices
    an entry into a document whose root is the domain's collection, so a
    ``keyed`` or ``single`` file can be read and must not be spliced — and the
    write routes share their loader with the read routes, so without this a
    widened read would have quietly pointed ``DELETE`` at ``configuration.yaml``.
    """

    __slots__ = ("key_path", "kind", "path")

    def __init__(self, path: Path, key_path: tuple[str, ...] = (), kind: str | None = None) -> None:
        self.path = path
        self.key_path = key_path
        self.kind = kind or ("keyed" if key_path else "root")
        if self.kind not in KINDS:
            msg = f"unknown DomainFile kind {self.kind!r}"
            raise ValueError(msg)

    @property
    def writable(self) -> bool:
        """Whether a single entry can be spliced into this file (C-15, D-25)."""
        return self.kind in ("root", "member")

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DomainFile):
            return NotImplemented
        return self.path == other.path and self.key_path == other.key_path

    def __hash__(self) -> int:
        return hash((self.path, self.key_path))

    def __repr__(self) -> str:
        return f"DomainFile({self.path.name!r}, {self.key_path!r}, {self.kind!r})"


def _dir_members(base: str | Path, root: str) -> list[str]:
    """Every file a directory include of ``root`` reads, by HA's rules, as the chain names it.

    :func:`companion.includes.dir_members` — the one place that rule lives
    (recursive, dot-names and ``secrets.yaml`` skipped) — less any file the path
    guard refuses. ``root`` has been through :func:`_follow` already, so it is
    inside the config directory.
    """
    members = dir_members(root, str(Path(base).resolve()))
    return [path for path in members if _is_readable(base, Path(os.path.realpath(path)))]


def _follow(base: str | Path, where: str, tag: str, target: str, context: str, *, strict: bool) -> str | None:
    """The path an include names, joined to ``context`` (D-28), or what a read does when it may not go there.

    An include outside the config directory, or of a denied file
    (``secrets.yaml``), is one the path guard will not read (C-3). A strict read
    refuses (D-27: leaving the entries out would report a partial view as the
    whole; a 5xx would be retried for a config that does not change), naming
    the include; the lenient read skips it, as it skips every include it cannot
    follow. The answer is the path as the chain names it, which is what the
    included file's own includes are joined to.
    """
    try:
        _contained_path(base, target, context)
    except NotWiredError as exc:
        if not strict:
            return None
        msg = (
            f"{where} through '{tag} {target}', which this route does not follow: {exc.reason}. Reading the rest and "
            f"leaving those entries out would report a partial view as the whole."
        )
        raise UnresolvedWiringError(msg) from exc
    # As written, not normalized: `link/..` is resolved through the link (D-28).
    return os.path.join(context, target)


def _real(path: str) -> Path:
    return Path(os.path.realpath(path))


def _is_readable(base: str | Path, path: Path) -> bool:
    """Whether the path guard permits reading this file at all."""
    base_path = Path(base).resolve()
    return is_within(path, base_path) and not is_denied_path(path, base_path)


def _package_files(base: str | Path, config: dict[str, Any], domain: str, *, strict: bool) -> list[DomainFile]:
    """Files reached through ``homeassistant: packages:`` that configure ``domain``.

    The fourth way a domain gets into Home Assistant, and the one with no
    top-level key in ``configuration.yaml`` at all — so nothing that reads only
    that file can find it. ``packages:`` is a mapping of PACKAGE NAME to the
    package's config (a mapping of domains), however it is written:

    ================================  ===========================================
    inline mapping                    ``configuration.yaml``, ``<name>: <domain>:``
    ``<name>: !include f.yaml``       ``f.yaml``'s root is that package's config
    ``packages: !include f.yaml``     ``f.yaml`` is the name-to-package mapping
    ``!include_dir_merge_named d``    each member is a name-to-package mapping
    ``!include_dir_named d``          each member IS one package (named by file)
    ================================  ===========================================

    Only the last one has domains at the top of the file. Reading every form as
    if it were that one listed nothing from the other four (#194 review) — and
    a create's duplicate check that read nothing let a second entry with an
    existing id through.
    """
    ha_section = config.get("homeassistant")
    if not isinstance(ha_section, dict) or PACKAGES_KEY not in ha_section:
        return []

    value = ha_section[PACKAGES_KEY]
    tag = _tag_of(value)
    where = f"{CONFIGURATION_FILE} wires packages ('homeassistant: {PACKAGES_KEY}:')"
    if tag is None:
        if not isinstance(value, dict):
            return []
        holder = str(_contained_path(base, CONFIGURATION_FILE))
        return _packages_in(base, holder, ("homeassistant", PACKAGES_KEY), value, domain, strict=strict)

    if tag not in MAPPING_TAGS:
        if strict:
            msg = (
                f"{where} through '{tag} {getattr(value, 'value', '')}', which does not name packages by name; "
                f"read the files directly (GET /v1/config/file)."
            )
            raise UnresolvedWiringError(msg)
        return []

    root = _follow(base, where, tag, str(value.value).strip(), _config_dir(base), strict=strict)
    if root is None:
        return []
    found: list[DomainFile] = []
    if TAG_RULES[tag].placement == "named":  # each member IS one package
        for path in _dir_members(base, root):
            found.extend(DomainFile(_real(path), (key,)) for key in domain_keys(_read_package(base, path), domain))
        return found
    for path in [root] if tag == "!include" else _dir_members(base, root):
        found.extend(_packages_in(base, path, (), _read_package(base, path), domain, strict=strict))
    return found


def _config_dir(base: str | Path) -> str:
    """The config directory: what ``configuration.yaml``'s own includes are joined to."""
    return str(Path(base).resolve())


def _packages_in(
    base: str | Path, holder: str, prefix: tuple[str, ...], packages: dict[str, Any], domain: str, *, strict: bool
) -> list[DomainFile]:
    """The ``domain`` keys of every package in a name-to-package mapping that sits in ``holder`` under ``prefix``.

    ``holder`` is the path as the include chain names it; a package's own
    ``!include`` is joined to its directory (D-28).
    """
    found: list[DomainFile] = []
    for name, package in packages.items():
        tag = _tag_of(package)
        if tag is None:
            if isinstance(package, dict):
                found.extend(
                    DomainFile(_real(holder), (*prefix, str(name), key)) for key in domain_keys(package, domain)
                )
            continue
        where = f"{_rel(base, _real(holder))} wires package '{name}'"
        if tag == "!include":
            path = _follow(base, where, tag, str(package.value).strip(), os.path.dirname(holder), strict=strict)
            if path is not None:
                found.extend(DomainFile(_real(path), (key,)) for key in domain_keys(_read_package(base, path), domain))
        elif strict:
            msg = f"{where} through '{tag} {getattr(package, 'value', '')}', which this route does not resolve; " + (
                "read the files directly (GET /v1/config/file)."
            )
            raise UnresolvedWiringError(msg)
    return found


def _read_package(base: str | Path, lexical: str) -> dict[str, Any]:
    """A package file's mapping; a file that is not YAML is a 422 naming it (D-23).

    It used to be swallowed as "unreadable, contributes nothing", which made a
    broken package read as an EMPTY one: the listing answered 200 without its
    entries, and a create's duplicate check passed for an id the package holds.
    A missing file or a document that is not a mapping contributes nothing.
    """
    path = _real(lexical)
    if not path.is_file():
        return {}
    data = parse_config(yaml, read_source(base, path), config_location(base, path))
    return data if isinstance(data, dict) else {}


def _read_configuration(base: str | Path) -> dict[str, Any] | None:
    """``configuration.yaml`` as the read sees it: None when there is none.

    No file is an unwired instance, and the conventional file answers. A file
    that cannot be read as config is NOT: it used to fold into "unwired" too,
    so a ``configuration.yaml`` with a duplicate top-level key (which Home
    Assistant loads, last key winning, and ruamel refuses) had every read list
    the leftover conventional file and every DELETE edit it. Now it is a 422
    naming ``configuration.yaml`` (D-23, D-27), on every route that reads.
    """
    config_path = _contained_path(base, CONFIGURATION_FILE)
    if not config_path.is_file():
        return None
    try:
        source = read_source(base, config_path)
    except UnicodeDecodeError as exc:
        # Not text this service can parse; a 500 would be retried by hactl for a
        # file that does not decode differently the second time (D-23).
        raise ConfigYamlError(
            CONFIGURATION_FILE, f"not UTF-8 text (byte {exc.start} cannot be decoded)", None, None
        ) from exc
    data = parse_config(yaml, source, CONFIGURATION_FILE)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigShapeError(CONFIGURATION_FILE, "mapping")
    return data


def readable_domain_files(
    base: str | Path,
    domain: str,
    conventional_file: str,
    *,
    strict: bool = False,
    list_entries: bool = False,
) -> list[DomainFile]:
    """Every file that can hold an entry for ``domain``, in the order HA reads them.

    All four wirings, because a read that knows one of them is a read that
    reports an empty instance as empty (live-fire #105):

    ===========================  ==========================================
    ``domain: !include f.yaml``  the file's root is the domain's config
    ``domain:`` written inline   ``configuration.yaml``, under that key
    ``!include_dir_merge_*``     every ``*.yaml`` under it, roots as above
    ``homeassistant: packages:`` each package file, under its domain key
    ===========================  ==========================================

    ``list_entries`` says the domain's config is a LIST (automation, template):
    then ``!include_dir_list`` resolves too, each member being one entry that
    carries its own identity (D-27).

    ``strict`` is the read the automation, script and template routes make
    (D-27): a domain key wired through an include this module does not resolve
    raises :class:`UnresolvedWiringError` instead of being skipped, and the
    conventional file answers only for an unwired domain (no key at all, or no
    ``configuration.yaml``) — a wired domain whose directories are
    empty reads as empty, never as a leftover ``scripts.yaml`` HA does not load.
    The lenient default is the helper routes' (D-27 records why they keep it):
    an unresolved include is skipped, and when nothing resolves the conventional
    file is the answer.
    """
    config = _read_configuration(base)
    if config is None:
        return [DomainFile(_contained_path(base, conventional_file))]

    keys = domain_keys(config, domain)
    found: list[DomainFile] = []
    for key in keys:
        value = config[key]
        tag = _tag_of(value)
        kind = entry_kind(tag, list_shaped=list_entries)
        if kind == "keyed":
            found.append(DomainFile(_contained_path(base, CONFIGURATION_FILE), (key,)))
        elif kind is not None and tag is not None:
            where = f"{CONFIGURATION_FILE} wires {domain} ('{key}:')"
            target = _follow(base, where, tag, str(value.value).strip(), _config_dir(base), strict=strict)
            if target is None:
                continue
            if kind == "root":
                found.append(DomainFile(_real(target)))
            else:
                found.extend(DomainFile(_real(path), kind=kind) for path in _dir_members(base, target))
        elif strict and tag is not None:
            reason = unresolved_reason(tag)
            msg = (
                f"{CONFIGURATION_FILE} wires {domain} through '{key}: {tag} {value.value}', which this route does "
                f"not resolve ({reason}). Reading the rest and leaving those entries out would report a partial "
                f"view as the whole; read the files directly (GET /v1/config/file)."
            )
            raise UnresolvedWiringError(msg)

    found.extend(_package_files(base, config, domain, strict=strict))

    if not found and (not strict or not keys):
        found.append(DomainFile(_contained_path(base, conventional_file)))
    # A file wired twice (a labelled key and the bare one naming the same
    # include) must not have its entries counted twice.
    seen: set[DomainFile] = set()
    unique: list[DomainFile] = []
    for entry in found:
        if entry not in seen:
            seen.add(entry)
            unique.append(entry)
    return unique


class LoadedFile:
    """One readable file of a domain, parsed: what the typed routes read and splice.

    ``document`` is the whole parsed file (what :func:`surgical.save_entry`
    writes back), ``entries`` the domain's collection inside it — the document
    itself for a ``root``/``member`` file, the node under ``key_path`` for a
    ``keyed`` one, and a one-item list for a ``single`` file.
    """

    __slots__ = ("document", "entries", "entry", "source")

    def __init__(self, entry: DomainFile, document: Any, entries: Any, source: str) -> None:
        self.entry = entry
        self.document = document
        self.entries = entries
        self.source = source


def load_domain(base: str | Path, domain: str, conventional_file: str, shape: type, yaml_: YAML) -> list[LoadedFile]:
    """Every file holding ``domain``'s entries, parsed with the caller's ``yaml_`` (C-15).

    ``shape`` is the domain's collection type (``list`` or ``dict``). The strict
    read (D-27): an unresolved include is answered 409; a file that does not
    exist contributes nothing, unless no candidate exists at all, which is 404
    naming them — the answer the single-file read gave. A merge-directory member
    whose document is not ``shape`` contributes nothing, as Home Assistant's
    loader drops it (tests/integration/test_include_dir_oracle.py); any other
    file of the wrong shape, or any file that is not YAML, is a 422 naming it
    (D-23, answered by ``server.config_error_middleware``).
    """
    try:
        files = readable_domain_files(base, domain, conventional_file, strict=True, list_entries=shape is list)
    except UnresolvedWiringError as exc:
        raise web.HTTPConflict(text=exc.reason) from exc

    loaded: list[LoadedFile] = []
    for entry in files:
        if not entry.path.is_file():
            continue
        source = read_source(base, entry.path)
        location = config_location(base, entry.path)
        document = parse_config(yaml_, source, location)  # a YAML error is a 422 naming the file (D-23)
        if entry.kind == "single":
            entries: Any = [document] if isinstance(document, dict) else []
        elif entry.kind == "keyed":
            node: Any = document
            for key in entry.key_path:
                node = node.get(key) if isinstance(node, dict) else None
            if _tag_of(node) is not None and str(_tag_of(node)).startswith("!include"):
                msg = (
                    f"{_rel(base, entry.path)} wires {domain} through '{'.'.join(entry.key_path)}: "
                    f"{_tag_of(node)}', which this route does not follow; read the files directly "
                    f"(GET /v1/config/file)."
                )
                raise web.HTTPConflict(text=msg)
            entries = node if isinstance(node, shape) else shape()
        else:
            if document is None:
                document = shape()
            if not isinstance(document, shape):
                if entry.kind == "member":
                    continue
                raise ConfigShapeError(location, "list" if shape is list else "mapping")  # 422 (D-23)
            entries = document
        loaded.append(LoadedFile(entry, document, entries, source))

    if files and not any(entry.path.is_file() for entry in files):
        raise web.HTTPNotFound(text="File not found: " + ", ".join(sorted({e.path.name for e in files})))
    return loaded


def _rel(base: str | Path, path: Path) -> str:
    """``path`` relative to the config directory, as a refusal names a file."""
    try:
        return str(path.resolve().relative_to(Path(base).resolve()))
    except ValueError:
        return path.name


def refuse_unwritable(entry: DomainFile, base: str | Path, what: str, domain: str, conventional_file: str) -> None:
    """409 naming the file when ``entry`` cannot take a single-entry splice (C-15, D-25).

    ``what`` names the entry for the message (``Automation 'x'``). 409 rather
    than 404: the entry exists, this route cannot be the one to change it, and
    the caller's next move is to open the file it names.
    """
    if entry.writable:
        return
    rel = _rel(base, entry.path)
    if entry.kind == "single":
        where = f"is the whole of {rel} (a !include_dir_list member: the file is one entry, not the {domain} list)"
    else:
        where = (
            f"is defined in {rel} under '{'.'.join(entry.key_path)}:', "
            f"not in a file whose top level is the {domain} collection"
        )
    raise web.HTTPConflict(
        text=(
            f"{what} {where} — this route edits a single entry by splicing it, which is only safe at the root of "
            f"the domain's own file. Edit {rel} directly with PUT /v1/config/file, or move the domain to "
            f"'{domain}: !include {conventional_file}'."
        )
    )


def require_wired_target(base: str | Path, domain: str, conventional_file: str) -> Path:
    """:func:`wired_target`, raising HTTP 400 with the explanation (C-8 envelope).

    400 rather than a 201-with-a-warning-flag: a flag only prevents a false
    success for callers that decode it, and this project has already shipped the
    counter-example — hactl's Go structs silently dropped the ``reloaded`` field
    the companion sent and the spec documented (D45), turning an unconfirmed
    write back into a confident "created". A refusal cannot be dropped by a
    consumer that does not know about it, and it leaves no half-written file to
    clean up. Callers that genuinely want the bytes on disk have
    ``PUT /v1/config/file``, which says what it does.
    """
    try:
        return wired_target(base, domain, conventional_file)
    except NotWiredError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
