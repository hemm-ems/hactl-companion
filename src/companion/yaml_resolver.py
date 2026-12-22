"""YAML !include resolver for Home Assistant configuration files."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.constructor import ConstructorError, RoundTripConstructor
from ruamel.yaml.error import MarkedYAMLError, YAMLError
from ruamel.yaml.nodes import MappingNode, Node
from ruamel.yaml.representer import RoundTripRepresenter

from companion import atomicio
from companion.includes import INCLUDE_TAGS as INCLUDE_TAGS
from companion.includes import TAG_RULES, dir_members
from companion.includes import UnknownIncludeTagError as UnknownIncludeTagError
from companion.includes import claims_to_include as claims_to_include
from companion.includes import include_dir_files as include_dir_files
from companion.pathguard import confine, is_denied_path


class CircularIncludeError(Exception):
    """Raised when a circular !include is detected.

    Carries the config-relative ``location`` of the file included again, so a
    route can answer from that field rather than from ``str()`` of the
    exception (CodeQL py/stack-trace-exposure).
    """

    def __init__(self, location: str) -> None:
        self.location = location
        super().__init__(self.describe())

    def describe(self) -> str:
        return f"Circular include detected: {self.location} is included again through its own includes"


class ConfigYamlError(YAMLError):
    """A file this resolver read is not YAML it can construct (D-13).

    Raised in place of ruamel's own error, which it carries as ``__cause__``,
    because ruamel's error does not know which file it is about: every file is
    parsed from its text, so its mark names ``<unicode string>``, and through an
    ``!include`` the file at fault is not the one the caller asked for.

    The text is built from ruamel's ``problem`` and the line and column of its
    mark, never from ``str()`` of ruamel's error, which prints the offending
    source line (a password written inline is one such line). Still a
    :class:`YAMLError`, so a caller that catches those keeps catching this.
    """

    def __init__(self, location: str, problem: str, line: int | None, column: int | None) -> None:
        self.location = location
        self.problem = problem
        self.line = line
        self.column = column
        super().__init__(self.describe())

    @classmethod
    def from_error(cls, location: str, exc: YAMLError) -> ConfigYamlError:
        problem, mark = "", None
        if isinstance(exc, MarkedYAMLError):
            problem = exc.problem or exc.context or ""
            mark = exc.problem_mark or exc.context_mark
        if not problem:
            problem = f"not valid YAML ({exc.__class__.__name__})"
        line = getattr(mark, "line", None)
        column = getattr(mark, "column", None)
        return cls(
            location,
            problem,
            line + 1 if isinstance(line, int) else None,
            column + 1 if isinstance(column, int) else None,
        )

    def describe(self) -> str:
        where = f" (line {self.line}, column {self.column})" if self.line is not None else ""
        return f"{self.location}: {self.problem}{where}"

    def __str__(self) -> str:
        return self.describe()


@contextlib.contextmanager
def config_text(location: str) -> Iterator[None]:
    """Around the read of a config file: text that is not UTF-8 is a :class:`ConfigYamlError` naming ``location``."""
    try:
        yield
    except UnicodeDecodeError as exc:
        raise ConfigYamlError(location, f"not UTF-8 text (byte {exc.start} cannot be decoded)", None, None) from exc


class ResolveRefusedError(Exception):
    """A file the resolver will not or cannot read; the subclasses say which.

    ``reason`` is the caller-facing sentence, naming the file relative to the
    config directory; responses are built from it, never from ``str(exc)``
    (CodeQL py/stack-trace-exposure): an ``OSError`` of the system's own quotes
    the absolute path.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OutsideConfigError(ResolveRefusedError, ValueError):
    """The path leads out of the config directory (C-3)."""


class DeniedFileError(ResolveRefusedError, PermissionError):
    """The path guard refuses the file (C-3), or the system does."""


class MissingFileError(ResolveRefusedError, FileNotFoundError):
    """The file is not there."""


# ---------------------------------------------------------------------------
# A value its own tag refuses (D-32)
# ---------------------------------------------------------------------------


class BadValueError(ConstructorError):
    """``!!int abc``, or a date like ``2026-13-45``: YAML that parses, with a value that cannot be built."""


def _checked(construct: Callable[[Any, Node], Any], kind: str) -> Callable[[Any, Node], Any]:
    """``construct``, with the error of a value it cannot convert turned into a :class:`BadValueError`.

    ruamel lets Python's own ``ValueError``, ``KeyError`` or ``IndexError`` out,
    which no ``except YAMLError`` catches and whose text quotes the value.
    """

    def checked(constructor: Any, node: Node) -> Any:
        try:
            return construct(constructor, node)
        except (ValueError, LookupError) as exc:
            raise BadValueError(None, None, f"not a valid {kind}", node.start_mark) from exc

    return checked


# On the round-trip constructor itself, at import, once: every loader here is a
# round-trip one, each module with its own YAML().
for _kind in ("int", "float", "bool", "timestamp"):
    _tag = f"tag:yaml.org,2002:{_kind}"
    RoundTripConstructor.add_constructor(_tag, _checked(RoundTripConstructor.yaml_constructors[_tag], _kind))


# ---------------------------------------------------------------------------
# A merge key whose value is a tag (D-13, hactl-companion #166)
# ---------------------------------------------------------------------------

MERGE_TAG = "tag:yaml.org,2002:merge"

# The tag a `<<` key is given when it is read as an ordinary key. Private to
# this module: no document can carry it, because it is assigned after parsing.
_MERGE_KEY_AS_KEY_TAG = "tag:hactl-companion,2026:merge-key-as-key"


def _node_tag(node: Node) -> str:
    tag = node.tag
    return str(getattr(tag, "value", tag))


class MergeKey(str):
    """The key ``<<`` read as an ordinary key, because its value is a tag.

    ``<<: !include common.yaml`` is how ESPHome merges a file into a list item.
    To YAML it is a merge key whose value is a tagged scalar, which no YAML
    loader can merge, so ruamel refused the whole file (``expected a mapping or
    list of mappings for merging, but found scalar``) and every route reading
    it answered 500. Read as a key, its value is the ``!include`` it is, and
    the resolver inlines it like any other.

    A ``str`` subclass so it is ``"<<"`` to every caller. It exists for the
    dump: a plain string ``"<<"`` would be quoted (``'<<':``) because ``<<``
    unquoted means "merge", and the quoted key reads back as a literal key
    named ``<<``. Dumped through the representer below it comes out as ``<<``,
    so a round-trip write keeps ``<<: !include common.yaml`` and the resolved
    text, the included mapping under ``<<:``, reads back as exactly the merge
    ESPHome makes.
    """

    def __new__(cls) -> MergeKey:
        return super().__new__(cls, "<<")


def _represent_merge_key(representer: RoundTripRepresenter, data: MergeKey) -> Any:
    return representer.represent_scalar(MERGE_TAG, "<<")


RoundTripRepresenter.add_representer(MergeKey, _represent_merge_key)


class TaggedMergeTolerantConstructor(RoundTripConstructor):
    """ruamel's round-trip constructor, except that ``<<`` with a tagged value is a key.

    The test is the value's tag: a local tag (``!include``, ``!secret``, any
    ``!…``), on a scalar, a mapping or a sequence, makes ``<<`` an ordinary key.
    A tagged mapping is included on purpose: ESPHome's
    ``<<: !include {file: x.yaml, vars: {...}}`` names the include's arguments,
    and merging ``file`` and ``vars`` into the item as its own keys would be a
    false reading too. Everything else is untouched: an untagged mapping, an
    alias, or a list of them is a YAML merge exactly as before (Home Assistant
    supports those), and an untagged scalar is still an error.
    """

    def flatten_mapping(self, node: MappingNode) -> Any:
        for key_node, value_node in node.value:
            if _node_tag(key_node) == MERGE_TAG and _node_tag(value_node).startswith("!"):
                key_node.tag = _MERGE_KEY_AS_KEY_TAG
        return super().flatten_mapping(node)


def _construct_merge_key(constructor: RoundTripConstructor, node: Node) -> MergeKey:
    return MergeKey()


TaggedMergeTolerantConstructor.add_constructor(_MERGE_KEY_AS_KEY_TAG, _construct_merge_key)


def round_trip_yaml() -> YAML:
    """A fresh round-trip ``YAML()`` that reads ``<<: !include x`` as a key (D-13).

    Every loader here that reads a file by a caller's path, or walks the config
    graph for the ``ref`` routes, is built with this, so the read and the write
    of one file agree. Loaders that model what Home Assistant itself loads keep
    a plain ``YAML()``: Home Assistant refuses the shape. The split is listed in
    ``tests/test_merge_key.py::RAW_YAML_ALLOWED``.
    """
    yaml = YAML()
    yaml.Constructor = TaggedMergeTolerantConstructor
    return yaml


# The include vocabulary (INCLUDE_TAGS, claims_to_include, UnknownIncludeTagError)
# and the directory-member rule live in companion.includes (C-23, D-28); this
# module resolves them, and re-exports them for the callers that name them here.

# HA tags that are known, carry no file content, and are deliberately left
# unresolved — each for a reason recorded here rather than by omission:
#   !secret   — the value lives in secrets.yaml, which this service must never
#               read (C-3). The directive text names the KEY, which is the whole
#               truth we are allowed to tell.
#   !env_var  — resolving it would substitute the *companion container's*
#               environment, not Home Assistant's, and invent a value that
#               differs from the running config.
#   !input    — a blueprint placeholder; it only has a value once HA
#               instantiates the blueprint, which happens nowhere near here.
# Preserving the directive is truthful for all three: nothing is hidden, and the
# rendered text says exactly what the config says.
#
# INCLUDE_TAGS | PRESERVED_TAGS is HA's *entire* YAML tag vocabulary. Asked of a
# live instance rather than assumed, by
# tests/integration/test_live.py::TestIncludeWiring::
# test_home_assistant_refuses_any_tag_outside_its_vocabulary: writing
# `probe_key: !my_custom_thing x` into configuration.yaml makes HA's own
# check_config answer
#     invalid | Error loading /config/configuration.yaml: could not determine a
#               constructor for the tag '!my_custom_thing'
# and the same for a plausible-but-nonexistent include tag
# (`!include_dir_merge_flat`). HA's loader has a closed constructor set; there is
# no such thing as a working HA config carrying a tag outside these eight.
PRESERVED_TAGS: frozenset[str] = frozenset({"!secret", "!env_var", "!input"})


class PreservedTag(str):
    """A tag left unresolved, carried through the tree as its directive text.

    A ``str`` subclass because that text IS the truthful rendering, and because
    everything downstream of the resolver reads a leaf as text — the reference
    walkers in :mod:`companion.routes.related` test leaves with
    ``isinstance(value, str)``, and a bare object would have gone unseen there.

    The tag and its argument are kept beside the text for one reason: the
    **dump**. Preserving the directive as a plain string was only half of the
    job, because to YAML a string beginning with ``!`` is not a tag — it is a
    string that must be quoted to stay a string. So the emitter quoted it, and
    the file came back out saying something else::

        entity_id: !input button_entity      # what the blueprint says
        entity_id: '!input button_entity'    # what resolved mode rendered

    The second is a working blueprint turned into one that triggers on an
    entity literally named ``!input button_entity``, and it is still valid YAML
    so nothing complains (finding #20). The same happened to
    ``Authorization: !secret tibber_token``. The registered representer below
    puts the tag back where the resolver said it was.

    The second attribute is deliberately ``argument`` and not ``value``:
    :meth:`YamlResolver._walk_and_resolve` recognises a ruamel tagged node by
    ``hasattr(node, "tag") and hasattr(node, "value")``, and a PreservedTag that
    answered to both would be re-resolved as if it had just been parsed.
    """

    tag: str
    argument: str

    def __new__(cls, tag: str, argument: str) -> PreservedTag:
        arg = argument.strip()
        obj = super().__new__(cls, f"{tag} {arg}".strip())
        obj.tag = tag
        obj.argument = arg
        return obj


def _represent_preserved_tag(representer: RoundTripRepresenter, data: PreservedTag) -> Any:
    """Emit a :class:`PreservedTag` as the tag it came from, not as a string."""
    return representer.represent_scalar(data.tag, data.argument)


# Registered on the round-trip representer itself, at import, once. Only this
# module can mint a PreservedTag, so the scope is exactly right: wherever one
# reaches a dumper — this resolver's, ``routes/config.py``'s, ``surgical.py``'s
# — it has to come out as a tag. A per-instance registration would have left
# whichever YAML() nobody thought about still quoting it.
RoundTripRepresenter.add_representer(PreservedTag, _represent_preserved_tag)


#: What :meth:`YamlResolver._read` answers for a directory member it skipped.
_SKIPPED = object()


class YamlResolver:
    """Resolves HA YAML !include directives, returning complete content."""

    def __init__(self, base_path: str | Path, *, lenient: bool = False) -> None:
        """``lenient``: an include that cannot be read is skipped and recorded instead of failing the load.

        For a reader that wants what it can get (``ent related``): one bad include
        must not cost it every other file. The skips are in :attr:`skipped`.
        """
        self._base = Path(base_path).resolve()
        self._yaml = round_trip_yaml()
        self._yaml.preserve_quotes = True
        self._lenient = lenient
        #: Config-relative locations of the includes left out of the last load, in order.
        self.skipped: list[str] = []

    def _check_path(self, path: Path) -> Path:
        """Validate path is within base and not denied; return the confined path.

        Callers must touch the disk with the *returned* path: that is what makes
        the confinement visible to CodeQL (see :func:`pathguard.confine`).
        """
        try:
            resolved = confine(self._base, path)
        except ValueError:
            msg = f"Path traversal not allowed: {self._named(path)}"
            raise OutsideConfigError(msg) from None
        if is_denied_path(resolved, self._base):
            msg = f"Access to {resolved.name} is denied"
            raise DeniedFileError(msg)
        return resolved

    def load(self, rel_path: str, *, resolve: bool = True) -> Any:
        """Load a YAML file, optionally resolving !include directives."""
        target = self._check_path(self._base / rel_path)
        if not target.is_file():
            msg = f"File not found: {rel_path}"
            raise MissingFileError(msg)

        if not resolve:
            return self._parse(target, target)

        visited: set[str] = set()
        self.skipped = []
        return self._resolve_file(self._base / rel_path, visited)

    def _location(self, path: Path) -> str:
        """``path`` as the config-relative location an error names."""
        try:
            return path.relative_to(self._base).as_posix()
        except ValueError:
            return path.name

    def _named(self, path: Path) -> str:
        """``path`` as the config wrote it: relative to the config directory, unless it was absolute."""
        try:
            return path.relative_to(self._base).as_posix()
        except ValueError:
            return str(path)

    def _parse(self, source: str | Path, path: Path) -> Any:
        """Parse one file (its text, or the file itself); a YAML error becomes a :class:`ConfigYamlError`."""
        if isinstance(source, str) and not source.strip():
            return None
        try:
            return self._yaml.load(source)
        except YAMLError as exc:
            raise ConfigYamlError.from_error(self._location(path), exc) from exc

    def _resolve_file(self, lexical: Path, visited: set[str]) -> Any:
        """Load and recursively resolve a single YAML file.

        ``lexical`` is the file as the include chain names it; its includes are
        joined to that name's directory, not the real file's, as Home Assistant
        joins them (D-28, observed: a symlinked includer).
        """
        path = self._check_path(lexical)
        key = str(path)
        if key in visited:
            raise CircularIncludeError(self._location(path))
        visited.add(key)

        try:
            with config_text(self._location(path)):
                text = path.read_text(encoding="utf-8")
        except PermissionError as exc:
            msg = f"{self._location(path)} cannot be read: permission denied"
            raise DeniedFileError(msg) from exc
        data = self._parse(text, path)
        if data is not None:
            data = self._walk_and_resolve(data, lexical.parent, visited)
        visited.discard(key)
        return data

    def _walk_and_resolve(self, node: Any, context_dir: Path, visited: set[str]) -> Any:
        """Walk a parsed YAML tree and resolve any tagged include values."""
        if isinstance(node, dict):
            resolved: dict[str, Any] = {}
            for k, v in node.items():
                resolved[k] = self._walk_and_resolve(v, context_dir, visited)
            return resolved
        if isinstance(node, list):
            return [self._walk_and_resolve(item, context_dir, visited) for item in node]
        # Check for tagged scalar (ruamel.yaml tagged values)
        if hasattr(node, "tag") and hasattr(node, "value"):
            tag = node.tag.value if hasattr(node.tag, "value") else str(node.tag)
            value = str(node.value) if hasattr(node, "value") else str(node)
            return self._resolve_tag(tag, value, context_dir, visited)
        return node

    def _resolve_tag(self, tag: str, value: str, context_dir: Path, visited: set[str]) -> Any:
        """Resolve a single tagged scalar, on one of three tracks.

        The tag decides which, and the boundary between the tracks is the whole
        point of this function:

        1. **A known include tag** (:data:`INCLUDE_TAGS`) is resolved — the file
           or directory it names is read and inlined.
        2. **An unknown tag that claims to include content** — anything else in
           the ``!include*`` family, e.g. a tag HA adds after this release — is a
           **hard error**. Preserving it would leave the content it names missing
           from the answer with nothing to say so, and a caller cannot tell an
           empty directory from a directory we never opened. That is exactly the
           `!include_dir_merge_list` failure, and the next one would be silent
           the same way.
        3. **Any other tag keeps its directive text.** Chiefly the known
           value-carrying tags (:data:`PRESERVED_TAGS`). Preserving is truthful
           for them: they name no file, so nothing is hidden by leaving them
           alone. Note this is *preserve*, not unwrap — returning the bare value
           made ``!secret home_lat`` render as the string ``home_lat``, the
           secret's key standing where its value belongs, indistinguishable from
           a real setting.

           A tag outside all three sets lands here too, and that is deliberate
           even though HA itself would refuse to load such a config (see
           :data:`PRESERVED_TAGS`). Reading a broken config is precisely when
           somebody needs this service: HA has already failed, and a second
           refusal on top of HA's would remove the only view they have left.
           Nothing is concealed by rendering it — the directive is printed as
           written, and the missing-content problem that justifies track 2 does
           not arise for a tag that names no file.

           The result is a :class:`PreservedTag`, which reads as its directive
           text everywhere and re-emits as a tag when the tree is dumped. A
           plain string here was finding #20: preserved correctly, quoted on
           the way out, and so changed in meaning by the rendering.
        """
        rule = TAG_RULES.get(tag)
        if rule is not None:
            path = context_dir / value.strip()
            if not rule.directory:
                return self._include_file(path, visited)
            if rule.placement == "named":
                return self._include_dir_named(path, visited)
            if rule.placement == "indexed":
                return self._include_dir_list(path, visited)
            if rule.collection == "list":
                return self._include_dir_merge_list(path, visited)
            return self._include_dir_merge_named(path, visited)

        if claims_to_include(tag):
            msg = (
                f"Unsupported include directive {tag!r} (at {value.strip()!r}): this resolver knows "
                f"{', '.join(sorted(INCLUDE_TAGS))}. Everything {tag} would have pulled in is missing "
                f"from this answer, so the answer is not shown. Read the file unresolved "
                f"(resolve=false) to see it as written, and please report the tag."
            )
            raise UnknownIncludeTagError(msg)

        return PreservedTag(tag, value)

    def _include_file(self, path: Path, visited: set[str]) -> Any:
        """Resolve !include <path> — inline file content."""
        return self._read(path, visited, None)

    def _read(self, path: Path, visited: set[str], absent: Any) -> Any:
        """One included file, resolved; ``absent`` if it is skipped (lenient only, recorded)."""
        try:
            resolved = self._check_path(path)
            if not resolved.is_file():
                msg = f"Included file not found: {self._named(path)}"
                raise MissingFileError(msg)
            return self._resolve_file(path, visited)
        except (PermissionError, ValueError, FileNotFoundError, CircularIncludeError):
            if not self._lenient:
                raise
            self.skipped.append(self._location(path))
            return absent

    def _members(self, dir_path: Path) -> list[Path]:
        """The files a directory include of ``dir_path`` loads, as the chain names them (D-28).

        :func:`companion.includes.dir_members`: recursive, dot-names and
        ``secrets.yaml`` skipped. The directory is confined first; a member
        symlinked out of the config directory is refused when it is read.
        """
        if not self._check_path(dir_path).is_dir():
            return []
        members: list[Path] = []
        for member in dir_members(str(dir_path), str(self._base)):
            # Listed under another name, `secrets.yaml` is a member Home Assistant
            # loads (it skips the listed name only) and the path guard will not read
            # (C-3). It is left out and recorded, as the old listing left it out;
            # refusing the whole read for it would hide every other file.
            if is_denied_path(Path(os.path.realpath(member)), self._base):
                self.skipped.append(self._location(Path(member)))
                continue
            members.append(Path(member))
        return members

    def _include_dir_named(self, dir_path: Path, visited: set[str]) -> dict[str, Any]:
        """Resolve !include_dir_named <dir> — files become named dict entries."""
        result: dict[str, Any] = {}
        for f in self._members(dir_path):
            content = self._read(f, visited, _SKIPPED)
            if content is not _SKIPPED:
                result[f.stem] = content
        return result

    def _include_dir_list(self, dir_path: Path, visited: set[str]) -> list[Any]:
        """Resolve !include_dir_list <dir> — files become list items."""
        result: list[Any] = []
        for f in self._members(dir_path):
            content = self._read(f, visited, _SKIPPED)
            if content is not _SKIPPED:
                result.append(content)
        return result

    def _include_dir_merge_list(self, dir_path: Path, visited: set[str]) -> list[Any]:
        """Resolve !include_dir_merge_list <dir> — concatenate list files.

        This is the standard tag for a split automations/ or scripts/ directory,
        where each file holds a list and the lists are joined into one. Until it
        was implemented the tag fell through to the unknown-tag branch and
        resolved to the bare directory string, so every automation in a split
        layout was invisible to `ent related`, `ref scan` and `config file`.
        """
        result: list[Any] = []
        for f in self._members(dir_path):
            content = self._read(f, visited, _SKIPPED)
            # A file holding anything but a list contributes nothing: HA's
            # loader drops it (tests/integration/test_include_dir_oracle.py
            # — a single automation written as a mapping was not loaded).
            if isinstance(content, list):
                result.extend(content)
        return result

    def _include_dir_merge_named(self, dir_path: Path, visited: set[str]) -> dict[str, Any]:
        """Resolve !include_dir_merge_named <dir> — a *shallow* merge of named files.

        A key defined in two files is the later file's value, whole: HA's loader
        does ``dict.update``. This used to be a deep merge, which showed a config
        HA does not run — tests/integration/test_include_dir_oracle.py wrote one
        script key into two files, and HA dropped the first file's ``alias``
        while this resolver combined both.
        """
        result: dict[str, Any] = {}
        for f in self._members(dir_path):
            content = self._read(f, visited, _SKIPPED)
            if isinstance(content, dict):
                result.update(content)
        return result

    def dump_to_string(self, data: Any) -> str:
        """Serialize data back to YAML string."""
        from io import StringIO

        stream = StringIO()
        self._yaml.dump(data, stream)
        return stream.getvalue()

    def save(self, rel_path: str, data: Any) -> None:
        """Round-trip dump ``data`` back to ``rel_path``, within base only.

        This is a **whole-document re-serialization**. The resolver's own YAML
        instance (``preserve_quotes=True``) keeps comments and the quote style of
        quoted scalars. It does *not* keep indentation or line folding. Every
        collection is re-indented to ruamel's defaults and every long scalar is
        re-folded at ruamel's own width, all through the file, wherever the
        change was. The result is semantically the same file and visibly a
        different one. So a writer that changes part of a file should splice
        (:mod:`companion.surgical`) and keep this as the fallback.

        Path is re-validated through ``_check_path``, so writes outside base or
        to a denied file (``secrets.yaml``) raise rather than escaping the config
        dir.
        """
        target = self._check_path(self._base / rel_path)
        atomicio.atomic_write(target, self.dump_to_string(data))

    def read_source(self, rel_path: str) -> str:
        """The text of ``rel_path`` exactly as it is on disk, within base only.

        It is read with ``newline=""``: universal-newline translation would turn
        a CRLF file into LF, and a splice built on that text would rewrite every
        line ending in the file.
        """
        target = self._check_path(self._base / rel_path)
        with target.open(encoding="utf-8", newline="") as stream:
            return stream.read()

    def save_source(self, rel_path: str, text: str) -> None:
        """Write ``text`` to ``rel_path`` byte for byte, within base only.

        The counterpart to :meth:`read_source`. No newline translation, so a
        spliced file keeps the line endings it was read with.
        """
        target = self._check_path(self._base / rel_path)
        atomicio.atomic_write(target, text)
