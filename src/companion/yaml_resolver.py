"""YAML !include resolver for Home Assistant configuration files."""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.constructor import RoundTripConstructor
from ruamel.yaml.error import MarkedYAMLError, YAMLError
from ruamel.yaml.nodes import MappingNode, Node
from ruamel.yaml.representer import RoundTripRepresenter

from companion.pathguard import confine, is_denied, is_denied_path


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


class UnknownIncludeTagError(Exception):
    """Raised for an include-family tag this resolver does not implement.

    An include tag exists to pull file content into the document. If we do not
    implement one, the content it names is simply absent from every answer built
    on the resolved tree — and absence reads as "there is nothing there". That is
    how ``!include_dir_merge_list`` made a whole split automation directory
    invisible to ``ent related``, ``ref scan`` and ``config file`` (one of the
    five root causes of hactl#81) while every test stayed green. Degrading was
    the bug; failing loudly is the fix.
    """


# Every include-family tag Home Assistant defines, and which this resolver
# implements. Enumerated rather than prefix-matched so that a *new* HA include
# tag is an unknown tag (a loud error) instead of quietly matching nothing.
INCLUDE_TAGS: frozenset[str] = frozenset(
    {
        "!include",
        "!include_dir_list",
        "!include_dir_merge_list",
        "!include_dir_named",
        "!include_dir_merge_named",
    }
)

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


def include_dir_files(directory: Path, base: Path) -> list[Path]:
    """The files an ``!include_dir_*`` tag expands to — the files HA reads, in HA's order.

    Home Assistant's loader walks the directory *recursively*, skips every entry
    whose name starts with a dot (files, and whole directories), and takes only
    ``*.yaml``. Asked of a live instance rather than assumed, by
    tests/integration/test_include_dir_oracle.py: from a probe tree HA loaded the
    top-level file and the ones one and two directories down, and nothing from a
    hidden directory, a hidden file or a ``.yml`` file.

    This used to be ``iterdir()`` over ``.yaml``/``.yml``: one level deep, dotfiles
    included, ``.yml`` included — wrong in both directions at once. A nested
    split-config file was invisible to every answer built on the resolved tree
    (and to ``ref replace``, which then left the old reference in it), while a
    file HA never reads was shown as live config.

    Order: a directory's own files first (sorted), then its subdirectories, each
    the same way — ``os.walk`` top-down, which is what HA uses. HA leaves the
    sibling-directory order to the filesystem; it is sorted here so that the one
    thing it can decide (which of two same-named keys wins a merge) is at least
    stable.

    Only *which files* — deny-list filtering (``secrets.yaml``) stays with each
    caller, which handles it in its own way.

    Confined to ``base`` here, not only by the callers: a directory outside it is
    refused (``ValueError``, as :meth:`YamlResolver._check_path` refuses a file)
    rather than walked. ``realpath`` + ``startswith(base + os.sep)`` is the shape
    CodeQL recognises as a path sanitizer; ``Path.resolve`` + ``is_relative_to``
    is not, so the walk read as unchecked user input. A *file* that is a symlink
    out of ``base`` is still listed — each caller refuses it loudly on read, and
    dropping it here would make it look like it was never there.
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
    found: list[Path] = []
    for root, dirs, files in os.walk(top):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        found.extend(
            Path(os.path.realpath(os.path.join(root, name)))
            for name in sorted(files)
            if not name.startswith(".") and fnmatch.fnmatchcase(name, "*.yaml")
        )
    return found


def claims_to_include(tag: str) -> bool:
    """True if ``tag`` advertises that it pulls in content from elsewhere.

    Drawn on the name because the name is all an unimplemented tag gives us, and
    HA names this family by prefix (``!include``, ``!include_dir_*``). The line
    is deliberately narrow: a tag has to say "include" to be treated as
    content-bearing. Wrong in the permissive direction re-creates the bug that
    hid a whole automation directory behind a tag nobody implemented.

    The realistic case this exists for is *forward* compatibility, not exotic
    user configs: today's HA refuses to load any tag outside
    ``INCLUDE_TAGS | PRESERVED_TAGS`` (see the note there), so an unknown tag
    can only reach us from an HA newer than this build. That is exactly when
    silently resolving it to nothing would be most convincing and most wrong.
    """
    return tag.lstrip("!").lower().startswith("include")


class YamlResolver:
    """Resolves HA YAML !include directives, returning complete content."""

    def __init__(self, base_path: str | Path) -> None:
        self._base = Path(base_path).resolve()
        self._yaml = round_trip_yaml()
        self._yaml.preserve_quotes = True

    def _check_path(self, path: Path) -> Path:
        """Validate path is within base and not denied; return the confined path.

        Callers must touch the disk with the *returned* path: that is what makes
        the confinement visible to CodeQL (see :func:`pathguard.confine`).
        """
        try:
            resolved = confine(self._base, path)
        except ValueError:
            msg = f"Path traversal not allowed: {path}"
            raise ValueError(msg) from None
        if is_denied_path(resolved, self._base):
            msg = f"Access to {resolved.name} is denied"
            raise PermissionError(msg)
        return resolved

    def load(self, rel_path: str, *, resolve: bool = True) -> Any:
        """Load a YAML file, optionally resolving !include directives."""
        target = self._check_path(self._base / rel_path)
        if not target.is_file():
            msg = f"File not found: {rel_path}"
            raise FileNotFoundError(msg)

        if not resolve:
            return self._parse(target, target)

        visited: set[str] = set()
        return self._resolve_file(target, visited)

    def _location(self, path: Path) -> str:
        """``path`` as the config-relative location an error names."""
        try:
            return path.relative_to(self._base).as_posix()
        except ValueError:
            return path.name

    def _parse(self, source: str | Path, path: Path) -> Any:
        """Parse one file (its text, or the file itself); a YAML error becomes a :class:`ConfigYamlError`."""
        if isinstance(source, str) and not source.strip():
            return None
        try:
            return self._yaml.load(source)
        except YAMLError as exc:
            raise ConfigYamlError.from_error(self._location(path), exc) from exc

    def _resolve_file(self, path: Path, visited: set[str]) -> Any:
        """Load and recursively resolve a single YAML file."""
        path = self._check_path(path)
        key = str(path)
        if key in visited:
            raise CircularIncludeError(self._location(path))
        visited.add(key)

        data = self._parse(path.read_text(encoding="utf-8"), path)
        if data is not None:
            data = self._walk_and_resolve(data, path.parent, visited)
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
        if tag in INCLUDE_TAGS:
            path = context_dir / value.strip()
            if tag == "!include":
                return self._include_file(path, visited)
            if tag == "!include_dir_named":
                return self._include_dir_named(path, visited)
            if tag == "!include_dir_list":
                return self._include_dir_list(path, visited)
            if tag == "!include_dir_merge_list":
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
        resolved = self._check_path(path)
        if not resolved.is_file():
            msg = f"Included file not found: {path}"
            raise FileNotFoundError(msg)
        return self._resolve_file(resolved, visited)

    def _include_dir_named(self, dir_path: Path, visited: set[str]) -> dict[str, Any]:
        """Resolve !include_dir_named <dir> — files become named dict entries."""
        resolved = self._check_path(dir_path)
        if not resolved.is_dir():
            return {}
        result: dict[str, Any] = {}
        for f in include_dir_files(resolved, self._base):
            if not is_denied(f.name):
                name = f.stem
                content = self._resolve_file(f, visited)
                result[name] = content
        return result

    def _include_dir_list(self, dir_path: Path, visited: set[str]) -> list[Any]:
        """Resolve !include_dir_list <dir> — files become list items."""
        resolved = self._check_path(dir_path)
        if not resolved.is_dir():
            return []
        result: list[Any] = []
        for f in include_dir_files(resolved, self._base):
            if not is_denied(f.name):
                content = self._resolve_file(f, visited)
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
        resolved = self._check_path(dir_path)
        if not resolved.is_dir():
            return []
        result: list[Any] = []
        for f in include_dir_files(resolved, self._base):
            if not is_denied(f.name):
                content = self._resolve_file(f, visited)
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
        resolved = self._check_path(dir_path)
        if not resolved.is_dir():
            return {}
        result: dict[str, Any] = {}
        for f in include_dir_files(resolved, self._base):
            if not is_denied(f.name):
                content = self._resolve_file(f, visited)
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
        with target.open("w", encoding="utf-8") as stream:
            self._yaml.dump(data, stream)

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
        with target.open("w", encoding="utf-8", newline="") as stream:
            stream.write(text)
