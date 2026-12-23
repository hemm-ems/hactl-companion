"""Single-entry config writes that change only the entry's own bytes.

Every CRUD route in this service loads a whole config file, mutates one entry
and writes the file back with ``yaml.dump(data, f)``. That dump is a *full
re-serialization*: ruamel round-trip keeps comments and quote style, but it
re-folds every long scalar at its own best width and re-indents every
collection to its own defaults. On a hand-maintained ``automations.yaml`` the
result is that creating one automation reformats dozens of unrelated ones —
semantically lossless, and still a defect: it clobbers hand-maintained
formatting and makes ``git diff`` on a config repo useless. (Live-fire 2026-07-30,
P1 #4: one confirmed write rewrote ~34 unrelated real automations.)

This module replaces that with a **splice**: locate the entry's own lines in
the file text, swap just those bytes, leave every other byte alone.

Why a line splice and not a smarter emitter
-------------------------------------------
ruamel's own node marks cannot draw the boundary. Composing

    - id: one
      alias: One

    # comment that documents entry two
    - id: two

reports item ``one``'s ``end_mark`` *after* the blank line and the comment —
that comment is inside ``one``'s span by the parser's accounting even though it
plainly belongs to ``two``. Symmetrically, ``yaml.dump([data[0]])`` emits that
same comment as trailing output. Using either directly would move a comment or
duplicate it. So the span is computed from the source lines: an entry owns from
its own first line down to its last line that is neither blank nor a full-line
comment. Blank lines and comments between two entries stay where they are, and
belong (as YAML convention and human intent agree) to the entry that follows.

Why the result is verified before it is written
-----------------------------------------------
Span arithmetic on text is exactly the kind of code that is right for every
file anyone thought of. So it is not trusted: the spliced text is re-parsed and
compared against the tree the route intended to write. If they differ at all —
or the splice does not parse, or the file uses a construct the splice cannot
carry, such as an anchor whose definition lives in the entry being replaced —
the whole-file dump runs instead. The surgical path is therefore never a
correctness risk over the status quo; the worst case is the behaviour this
module exists to replace, and :func:`write_fields` says so on the wire.

The same argument, one level down
---------------------------------
``ref replace`` rewrites scalars at any depth, in every file of the
``!include`` graph, and so has no single entry to scope a write to.
:func:`splice_leaves` does the same work for it at scalar granularity. It
rewrites each matching scalar's own source text in place, then verifies and
falls back exactly as above.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any, Literal

from aiohttp import web
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from companion import atomicio
from companion.backups import make_backup
from companion.config_errors import config_location
from companion.pathguard import is_denied_path, is_within
from companion.yaml_resolver import config_text

#: What the route did to the container it loaded.
#:
#: ``where`` addresses the entry **in the file as it was read** — a list index
#: or a mapping key. For ``append`` it is ignored: a new entry goes at the end
#: of the file, after any trailing comment, because that is the only position
#: that disturbs nothing.
EditKind = Literal["replace", "delete", "append"]


@dataclass(frozen=True)
class Edit:
    """One single-entry change to a top-level YAML list or mapping."""

    kind: EditKind
    where: int | str = -1


def contained(base: str | Path, path: str | Path) -> Path:
    """``path``, proven to be a config file this service may touch (C-3).

    The routes reach their target through :mod:`companion.wiring`, which already
    resolves the ``!include`` inside the config base. This re-establishes the
    precondition at the point of use rather than inheriting it: an unchecked
    write is the one mistake here that cannot be taken back, and a future caller
    that reaches this module without going through the wiring resolver would
    otherwise get no check at all. The rules are ``pathguard``'s, the same ones
    ``PUT /v1/config/file`` applies.
    """
    root = Path(base).resolve()
    target = Path(path).resolve()
    if not is_within(target, root):
        raise web.HTTPBadRequest(text="Path traversal is not allowed")
    if is_denied_path(target, root):
        raise web.HTTPForbidden(text=f"Access to {target.name} is denied")
    return target


def read_source(base: str | Path, path: str | Path) -> str:
    """The file's text with its line endings intact.

    ``Path.read_text`` runs universal-newline translation, so a CRLF file arrives
    as LF and every splice would write it back LF — the whole file changed, under
    a promise that only one entry did. Reading with ``newline=""`` keeps the
    bytes honest; :func:`_splice` then emits its replacement in the file's own
    convention. A file that is not UTF-8 is a 422 naming it (D-32).
    """
    target = contained(base, path)
    with config_text(config_location(base, Path(target))), open(target, encoding="utf-8", newline="") as stream:
        return stream.read()


def write_fields(surgical: bool) -> dict[str, Any]:
    """The formatting field a write route puts on the wire.

    ``reformatted`` is **absent** when the write was surgical, present and true
    when the file had to be re-serialized whole — the same "present only when it
    matters" shape :func:`companion.core_api.reload_fields` uses for
    ``reload_error``, so a normal success response is byte-identical to the one
    this service sent before the field existed.

    Silence would be the bug here. A caller that hands its config directory to
    git needs to know the difference between "your entry changed" and "the file
    was rewritten"; a fallback nobody is told about is indistinguishable from
    the defect.
    """
    return {} if surgical else {"reformatted": True}


def save_entry(base: str | Path, path: str | Path, data: Any, source: str, edit: Edit, yaml: YAML) -> bool:
    """Write ``data`` back to ``path``, rewriting only the bytes ``edit`` names.

    ``source`` is the file text the route parsed ``data`` from, before it
    mutated it. ``data`` is the mutated tree — the whole-file fallback dumps it,
    and the verification step compares against it.

    The prior content is backed up first (C-5) either way. Returns True when the
    surgical path produced the file, False when the whole-file dump did.
    """
    target = contained(base, path)
    spliced = _splice(source, data, edit, yaml)
    if spliced is not None and not _parses_back_to(spliced, data, yaml):
        spliced = None

    if spliced is None:
        buffer = StringIO()
        yaml.dump(data, buffer)
        text = buffer.getvalue()
    else:
        text = spliced
    # Whole or not at all (C-22): a failed backup writes nothing, a failed write leaves the file as it was.
    try:
        make_backup(target, base=base)
        atomicio.atomic_write(target, text)
    except OSError as exc:
        name = os.path.relpath(target, Path(base).resolve())
        raise web.HTTPInternalServerError(
            text=f"{name} could not be written ({atomicio.os_reason(exc)}); the file is unchanged"
        ) from exc
    return spliced is not None


# ---------------------------------------------------------------------------
# splice
# ---------------------------------------------------------------------------


def _splice(source: str, data: Any, edit: Edit, yaml: YAML) -> str | None:
    """The file text with only ``edit``'s entry rewritten, or None if unsupported.

    Returning None is not a failure — it hands the write to the whole-file dump,
    which is what this service did for every write until now.
    """
    try:
        root = yaml.compose(StringIO(source))
    except YAMLError:
        return None

    if root is None:
        # An empty file, or one holding nothing but comments. There are no
        # entries to preserve, but a header comment may be there — and the first
        # entry appended after it disturbs nothing, so this is still surgical.
        return _append(source, data, edit, yaml, "") if edit.kind == "append" else None

    if getattr(root, "flow_style", None):
        # A flow-style top level (`[]`, `{a: 1}`) has no per-entry block to
        # splice — and no hand-maintained line structure to protect either.
        return None

    starts = _entry_line_starts(source, root)
    if starts is None:
        return None

    if edit.kind == "append":
        return _append(source, data, edit, yaml, " " * root.start_mark.column)

    if edit.where not in starts:
        return None
    ordered = list(starts)
    position = ordered.index(edit.where)
    start = starts[edit.where]
    limit = starts[ordered[position + 1]] if position + 1 < len(ordered) else len(source)
    end = _content_end(source, start, limit)

    if edit.kind == "delete":
        return source[:start] + source[end:]

    block = _entry_block(data, edit, yaml)
    if block is None:
        return None
    indent = source[start : start + root.start_mark.column]
    if indent.strip():
        return None
    return source[:start] + _reindent(block, indent, _line_ending(source)) + source[end:]


def _append(source: str, data: Any, edit: Edit, yaml: YAML, indent: str) -> str | None:
    """``source`` with the new entry added at the end, after any trailing comment.

    End-of-file is the one insertion point that needs no span at all, so an
    append never disturbs an existing byte. A trailing comment stays above the
    new entry rather than being pushed down — it was written about the file, or
    about the entry it already followed, and either way moving it would be a
    guess.
    """
    block = _entry_block(data, edit, yaml)
    if block is None:
        return None
    eol = _line_ending(source)
    tail = source if source.endswith("\n") or not source else source + eol
    return tail + _reindent(block, indent, eol)


def _entry_line_starts(source: str, root: Any) -> dict[Any, int] | None:
    """Character offset of the first line of every top-level entry, keyed by index/key.

    For a sequence the entry starts at its ``-`` indicator, which the composer
    does not mark; it is recovered by walking back from the item's first content
    character over what must be nothing but the indicator and whitespace. Any
    layout where that does not hold (a flow item, a same-line neighbour) returns
    None so the caller falls back rather than guessing.
    """
    starts: dict[Any, int] = {}
    if root.id == "sequence":
        anchors: list[tuple[Any, Any]] = list(enumerate(root.value))
    elif root.id == "mapping":
        anchors = [(key.value, key) for key, _value in root.value]
    else:
        return None

    for where, node in anchors:
        content = node.start_mark.index
        if root.id == "sequence":
            dash = source.rfind("-", 0, content)
            if dash < 0 or source[dash + 1 : content].strip():
                return None
            content = dash
        line_start = source.rfind("\n", 0, content) + 1
        if source[line_start:content].strip():
            # Something other than indentation shares the entry's first line —
            # `- a: 1` inside a flow context, or a compact nested sequence.
            return None
        starts[where] = line_start
    return starts


def _content_end(source: str, start: int, limit: int) -> int:
    """End of the entry that begins at ``start``, excluding what follows it.

    ``limit`` is where the next entry's first line begins (or EOF). Blank lines
    and full-line comments immediately before it are *not* part of this entry:
    they introduce the next one, or trail the file. Excluding them is what keeps
    a comment from being carried off by the entry above it.
    """
    end = limit
    while end > start:
        line_start = max(start, source.rfind("\n", start, end - 1) + 1)
        line = source[line_start:end]
        if line.strip() and not line.lstrip().startswith("#"):
            return end
        end = line_start
    return end


def _entry_block(data: Any, edit: Edit, yaml: YAML) -> str | None:
    """The entry, serialized alone, as the lines that replace its old ones.

    Trailing blank lines and comments are dropped from the emitted block for the
    same reason :func:`_content_end` excludes them from the span: ruamel attaches
    the comment *between* two entries to the first one, so a standalone dump ends
    with text that belongs to the entry below. It is only dropped from the
    replacement — the file's own copy is outside the span and never moves.
    """
    try:
        if isinstance(data, list):
            index = -1 if edit.kind == "append" else int(edit.where)
            payload: Any = [data[index]]
        else:
            # Reuse the key object the file was parsed with, so a quoted key stays
            # quoted; a brand-new key has no stored object and is used as given.
            key = next((k for k in data if k == edit.where), edit.where)
            payload = {key: data[edit.where]}
    except (KeyError, IndexError, TypeError, ValueError):
        return None

    buffer = StringIO()
    try:
        yaml.dump(payload, buffer)
    except YAMLError:
        return None
    block = buffer.getvalue()
    return block[: _content_end(block, 0, len(block))]


def _line_ending(source: str) -> str:
    """The file's own line ending, so a spliced block matches the lines around it."""
    return "\r\n" if "\r\n" in source else "\n"


def _reindent(block: str, indent: str, eol: str) -> str:
    """Shift a block emitted at column 0 to the container's column and line ending."""
    lines = block.splitlines(keepends=True)
    out = [(indent + line if indent and line.strip() else line) for line in lines]
    if eol != "\n":
        out = [line[:-1] + eol if line.endswith("\n") else line for line in out]
    return "".join(out)


# ---------------------------------------------------------------------------
# leaf splice
# ---------------------------------------------------------------------------

#: Rewrites one piece of scalar text and says how many substitutions it made,
#: the shape of :meth:`re.Pattern.subn`.
Rewrite = Callable[[str], tuple[str, int]]


def splice_leaves(source: str, data: Any, paths: list[list[Any]], rewrite: Rewrite, yaml: YAML) -> str | None:
    """``source`` with only the scalars at ``paths`` rewritten in place, or None.

    The entry splice above works on whole top-level entries. This one works on
    single scalars at any depth, for ``ref replace``. That route rewrites
    entity ids scattered through a whole ``!include`` graph, and an entry span
    does not help it. One level down the boundary problem goes away. A
    composed ``ScalarNode``'s marks are exact: the span ends where the scalar
    ends, so a comment after it is never inside it. That is not true of a
    collection's span (see the module docstring).

    ``data`` is the tree after the route mutated it, and ``paths`` are the
    leaves it changed (what :func:`companion.refscan._replace_tree` returns).
    Each path is walked through the *composed* node tree to its scalar.
    ``rewrite`` is applied to the scalar's **raw source text**, not to its
    parsed value, and the result is put back where that text was. The quotes,
    block indicator, escapes and line folding of the scalar are never
    re-emitted, so they cannot change.

    Raw text and parsed value differ, and that is the risk here. An escaped
    line continuation inside double quotes can split a token in the source that
    the value joins back up. An escape sequence can sit next to the token, and a
    replacement can hold a quote the scalar style cannot carry. None of these is
    special-cased. Each one either makes a different number of substitutions in
    the raw text than in the value, or produces a file that parses to something
    other than ``data``. Either way None is returned and the caller falls back to
    the whole-file dump. That is the same safety argument :func:`save_entry`
    uses: the splice can only change formatting, never content.
    """
    try:
        root = yaml.compose(StringIO(source))
    except YAMLError:
        return None
    if root is None:
        return None

    # Keyed by span: an alias resolves to the very node it names, so two paths
    # can arrive at one scalar. Its text is rewritten once and both positions
    # read the new value on re-parse, which is what ``data`` says.
    #
    # A path that leads nowhere in the composed tree is a key the mapping only
    # has through a merge (``<<: *base``). Its bytes are the merged-in scalar,
    # which its own path reaches, so there is nothing more to rewrite. If that
    # reasoning is wrong for some input, the re-parse below says so.
    spans: dict[tuple[int, int], Any] = {}
    for path in paths:
        node = _node_at(root, path)
        if node is None:
            continue
        if node.id != "scalar":
            return None
        spans[(node.start_mark.index, node.end_mark.index)] = node
    if not spans:
        return None

    pieces: list[str] = []
    cursor = 0
    for (start, end), node in sorted(spans.items()):
        if start < cursor:
            return None
        body = _scalar_body_start(source, start, end, node)
        raw = source[body:end]
        rewritten, made = rewrite(raw)
        # As many substitutions in the bytes as in the value, or the two
        # disagree about where the token is (a split token, an escape glued to
        # it, an anchor name that happens to match). Re-parsing could pass some
        # of these, for example a renamed anchor nothing aliases. It would
        # still have rewritten bytes that are not the scalar's content.
        if made == 0 or made != rewrite(str(node.value))[1]:
            return None
        pieces.append(source[cursor:body])
        pieces.append(rewritten)
        cursor = end
    pieces.append(source[cursor:])
    spliced = "".join(pieces)
    return spliced if _parses_back_to(spliced, data, yaml) else None


def _node_at(root: Any, path: list[Any]) -> Any:
    """The composed node at ``path`` (keys and indices of the loaded tree), or None.

    A mapping segment matches a key node by its text, and only when exactly one
    key in that mapping has that text (ruamel refuses duplicate keys on load, so
    two is not expected). A key reached only through a merge (``<<: *base``) is
    not among the mapping's own pairs, so it finds nothing.
    """
    node = root
    for segment in path:
        if node.id == "sequence":
            if not isinstance(segment, int) or not 0 <= segment < len(node.value):
                return None
            node = node.value[segment]
        elif node.id == "mapping":
            text = str(segment)
            found = [value for key, value in node.value if key.id == "scalar" and key.value == text]
            if len(found) != 1:
                return None
            node = found[0]
        else:
            return None
    return node


def _scalar_body_start(source: str, start: int, end: int, node: Any) -> int:
    """Where a scalar's content begins inside its span.

    A block scalar's span starts at its ``|``/``>`` indicator. The rest of that
    header line is not content, and can hold a comment, which must not be
    rewritten. So for those styles the content starts on the next line. Any
    other style is content from its first character. (The anchor or tag before a
    scalar can also sit inside the span; the substitution count check above
    covers that case.)
    """
    if node.style in ("|", ">"):
        newline = source.find("\n", start, end)
        return end if newline < 0 else newline + 1
    return start


# ---------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------


def _parses_back_to(spliced: str, data: Any, yaml: YAML) -> bool:
    """True if ``spliced`` parses to exactly the tree the route meant to write.

    This is the whole safety argument. Text arithmetic that is subtly wrong for
    some file nobody thought of produces a tree that differs from ``data``, and
    the caller writes the whole-file dump instead — the pre-existing behaviour.
    So the splice can only ever change *formatting*, never content.

    Any exception from the re-parse counts as "does not parse back", not only
    a :class:`YAMLError`. Loading *constructs* the spliced text, and a
    constructor can raise on text that scans and parses fine: a date-shaped
    plain scalar that is no calendar date (``2020-13-45``) raises ValueError,
    ``!!int abc`` likewise, ``!!set`` on a scalar AttributeError. The writer
    this check guards never constructed anything, so letting those escape
    would add a failure it did not have; the whole-file dump writes the value
    as a quoted string instead.
    """
    try:
        reparsed = yaml.load(StringIO(spliced))
    except Exception:  # any failure means "fall back", see the docstring
        return False
    return bool(_plain(reparsed) == _plain(data))


def _plain(node: Any) -> Any:
    """Project a ruamel tree onto plain Python, so two parses compare by value.

    ruamel's scalars are ``str``/``int`` subclasses and compare fine, but a
    tagged scalar (``!secret home_lat``) is an opaque object that never equals
    another parse of itself. Rendering it as its tag and text makes an unchanged
    ``!secret`` compare equal and a moved one compare different, which is what
    the check is for.
    """
    if isinstance(node, dict):
        return {_plain(k): _plain(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_plain(v) for v in node]
    if isinstance(node, str):
        return str(node)
    if hasattr(node, "tag") and hasattr(node, "value"):
        tag = node.tag.value if hasattr(node.tag, "value") else str(node.tag)
        return f"{tag} {node.value}"
    return node


def plain(node: Any) -> Any:
    """:func:`_plain`, for another module's proof."""
    return _plain(node)


def ordered(node: Any) -> Any:
    """A plain tree with each mapping as its list of pairs, so that comparing two compares key order too."""
    if isinstance(node, dict):
        return [("k", k, ordered(v)) for k, v in node.items()]
    if isinstance(node, list):
        return [ordered(v) for v in node]
    return node


# ---------------------------------------------------------------------------
# node removal (block-rm)
# ---------------------------------------------------------------------------

#: The phrase every unprovable removal answers with (D-11): there is no whole-file fallback to offer.
REFORMAT_NEEDED = "reformatted would be needed"


class SpliceRefusedError(Exception):
    """The node cannot be cut out byte for byte; nothing is written. ``reason`` is the answer's text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        # The answer reads this, never ``str(exc)``: a message this module wrote, not a traceback.
        self.reason = reason


@dataclass(frozen=True)
class Cut:
    """One node's own bytes, located and proven removable: the text that goes and the file without it."""

    start: int  # offset of the first removed byte (a line start)
    end: int  # offset just past the last removed byte (a line start, or EOF)
    comments: int  # full-line comments directly above the node that go with it
    first_line: int  # 1-based
    last_line: int  # 1-based, inclusive
    text: str  # source[start:end]
    result: str  # source[:start] + source[end:]


#: One step from a composed container to a child: ``(container node, child position)``. For a mapping
#: the position is the index of the (key, value) pair, for a sequence the item index.
Step = tuple[Any, int]


def splice_out(
    source: str, chain: list[Step], data: Any, path: list[Any], yaml: YAML, *, empty_parent: bool = False
) -> Cut:
    """``source`` with the node at the end of ``chain`` cut out, verified; :class:`SpliceRefusedError` if never.

    ``chain`` walks the *composed* tree of ``source`` from its root to the node;
    ``data`` is the same text *loaded*, and ``path`` the node's keys and indices
    in it. This is the entry splice of :func:`_splice` generalized to any depth,
    and stricter than it in one way: there is no whole-file dump to fall back to
    (D-11). A cut that cannot be proven is refused, saying why.

    The node owns its first line through its last content line (C-14's span:
    trailing blank lines and comments belong to what follows), plus the
    full-line comments directly above it with no blank line between. The proof
    is the one :func:`_parses_back_to` gives every splice: the result must parse
    to ``data`` with exactly that node gone. Every byte outside the span is the
    old byte by construction, and the result is re-checked against that too.

    The only entry under its parent is refused, because its parent would load
    as null rather than as an empty collection. ``empty_parent`` is the caller
    saying null is what it wants (D-14: a helper domain key Home Assistant reads
    as "no helpers"); the proof is then the tree with the parent set to null.
    """
    parent, position = chain[-1]
    if getattr(parent, "flow_style", None):
        raise SpliceRefusedError(f"{REFORMAT_NEEDED}: its parent is written in flow style ({{...}} or [...])")
    siblings = _children(parent)
    if len(siblings) == 1 and not (empty_parent and len(chain) > 1):
        if len(chain) == 1:
            raise SpliceRefusedError(
                "it is the only entry in the file, which would be left empty; remove the file instead "
                "(DELETE /v1/config/file)"
            )
        raise SpliceRefusedError(
            "it is the only entry under its parent, which would become null rather than empty; remove the parent"
        )

    # An alias item (`- *base`) composes to the anchored node itself, whose marks are the anchor's:
    # its offsets then fall out of order with its neighbours, and no span drawn from them is its own.
    offsets = [node.start_mark.index for node in siblings]
    if offsets != sorted(set(offsets)) or not parent.start_mark.index <= offsets[0] <= parent.end_mark.index:
        raise SpliceRefusedError(f"{REFORMAT_NEEDED}: an entry here is an alias, so its lines are not its own")

    start = _line_start_of(source, parent, siblings[position])
    if start is None:
        raise SpliceRefusedError(f"{REFORMAT_NEEDED}: it shares its first line with its parent (a compact `- key:`)")
    if position + 1 < len(siblings):
        limit = _line_start_of(source, parent, siblings[position + 1])
        if limit is None:
            raise SpliceRefusedError(f"{REFORMAT_NEEDED}: the entry after it shares a line with it")
    else:
        limit = parent.end_mark.index
    end = _content_end(source, start, limit)
    if end <= start:
        raise SpliceRefusedError(f"{REFORMAT_NEEDED}: its lines could not be told apart from its neighbours'")

    start, comments = _attached_comments(source, start, _last_scalar_end_before(chain[0][0], start))
    result = source[:start] + source[end:]
    if result[:start] != source[:start] or result[start:] != source[end:]:
        raise SpliceRefusedError(f"{REFORMAT_NEEDED}: the cut would change bytes outside the node")

    expected = _nulled(_plain(data), path[:-1]) if len(siblings) == 1 else _without(_plain(data), path)
    if expected is None or not _parses_back_to_plain(result, expected, yaml):
        own = parent.value[position]  # a mapping's (key, value) pair, or the item
        anchors = sorted({a for part in (own if isinstance(own, tuple) else (own,)) for a in _anchors_in(part)})
        why = (
            f"it defines {', '.join('&' + name for name in anchors)}, which the rest of the file may alias"
            if anchors
            else "the file without its lines does not parse back to the file without the node"
        )
        raise SpliceRefusedError(f"{REFORMAT_NEEDED}: {why}")
    return Cut(
        start=start,
        end=end,
        comments=comments,
        first_line=source.count("\n", 0, start) + 1,
        last_line=source.count("\n", 0, end - 1) + 1,
        text=source[start:end],
        result=result,
    )


def _children(container: Any) -> list[Any]:
    """The nodes whose first line starts a child: a mapping's key nodes, a sequence's items."""
    if container.id == "mapping":
        return [key for key, _value in container.value]
    return list(container.value)


def _line_start_of(source: str, container: Any, node: Any) -> int | None:
    """Offset of the line ``node`` (a child of ``container``) starts on, or None when it shares that line.

    A sequence item starts at its ``-``, which the composer does not mark; it is
    recovered as :func:`_entry_line_starts` recovers it. Anything other than
    indentation before the child on its line (a compact ``- key:``, a flow
    neighbour) is None: the line is not the child's alone.
    """
    content = node.start_mark.index
    if container.id == "sequence":
        dash = source.rfind("-", 0, content)
        if dash < 0 or source[dash + 1 : content].strip():
            return None
        content = dash
    line_start = source.rfind("\n", 0, content) + 1
    if source[line_start:content].strip():
        return None
    return line_start


def _attached_comments(source: str, start: int, floor: int) -> tuple[int, int]:
    """``start`` (a line start) moved up over the comments that belong to its node; and how many it took.

    A comment belongs to the node below it when it is a full line, directly
    above (a blank line ends the walk: a comment block with a blank line under
    it introduces a section, not this node), and at the node's own indentation
    (a deeper one is the tail of the block before it). ``floor`` ends the walk
    too: the end of the last scalar before the node, so a line inside a block
    scalar that happens to start with ``#`` is never taken for a comment.
    """
    line = source[start : source.find("\n", start) if "\n" in source[start:] else len(source)]
    indent = line[: len(line) - len(line.lstrip(" \t"))]
    taken = 0
    while start > 0:
        above = source.rfind("\n", 0, start - 1) + 1
        if above < floor:
            break
        text = source[above:start]
        if not text.startswith(indent + "#"):
            break
        start = above
        taken += 1
    return start, taken


def _last_scalar_end_before(root: Any, offset: int) -> int:
    """The largest end of a scalar (a key, a value, a block scalar's last line) that ends at or before ``offset``."""
    best = 0
    stack = [root]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if node.id == "scalar":
            if node.end_mark.index <= offset:
                best = max(best, node.end_mark.index)
        elif node.id == "mapping":
            for key, value in node.value:
                stack.extend((key, value))
        else:
            stack.extend(node.value)
    return best


def _anchors_in(node: Any) -> list[str]:
    """Every anchor defined in ``node``'s subtree, for the refusal that names them."""
    found: list[str] = []
    stack = [node]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        anchor = getattr(current, "anchor", None)
        if anchor:
            found.append(str(anchor))
        if current.id == "mapping":
            for key, value in current.value:
                stack.extend((key, value))
        elif current.id == "sequence":
            stack.extend(current.value)
    return sorted(set(found))


def _without(tree: Any, path: list[Any]) -> Any:
    """A copy of the plain ``tree`` with the node at ``path`` removed, or None when ``path`` is not in it."""
    if not path:
        return None
    head, rest = path[0], path[1:]
    if isinstance(tree, dict):
        if head not in tree:
            return None
        if not rest:
            return {k: v for k, v in tree.items() if k != head}
        child = _without(tree[head], rest)
        return None if child is None else {k: (child if k == head else v) for k, v in tree.items()}
    if isinstance(tree, list):
        if not isinstance(head, int) or not 0 <= head < len(tree):
            return None
        if not rest:
            return tree[:head] + tree[head + 1 :]
        child = _without(tree[head], rest)
        return None if child is None else [child if i == head else v for i, v in enumerate(tree)]
    return None


def _nulled(tree: Any, path: list[Any]) -> Any:
    """A copy of the plain ``tree`` with the node at ``path`` set to None, or None when ``path`` is not in it."""
    if not path:
        return None
    head, rest = path[0], path[1:]
    if isinstance(tree, dict) and head in tree:
        child = None if not rest else _nulled(tree[head], rest)
        return None if rest and child is None else {k: (child if k == head else v) for k, v in tree.items()}
    if isinstance(tree, list) and isinstance(head, int) and 0 <= head < len(tree):
        child = None if not rest else _nulled(tree[head], rest)
        return None if rest and child is None else [child if i == head else v for i, v in enumerate(tree)]
    return None


def _parses_back_to_plain(spliced: str, expected: Any, yaml: YAML) -> bool:
    """:func:`_parses_back_to` against an already-plain tree (the old one minus the node)."""
    try:
        reparsed = yaml.load(StringIO(spliced))
    except Exception:  # any failure means "cannot be proven", as in _parses_back_to
        return False
    return bool(_plain(reparsed) == expected)
