"""``/v1/config/split``: move one top-level block of a YAML file into a file of its own (D-33).

The block's own bytes move, less their indentation, and ``<key>: !include <file>``
stays in their place. No YAML is re-emitted, so comments, quoting and folding
survive, and nothing is written unless the move is proven to change nothing
Home Assistant loads (:func:`plan`):

* the new file parses to exactly the value the key had,
* the old file parses to its old tree with that one value replaced by the
  include, the keys in the same order, and
* the same text in another directory still means the same: a block holding an
  ``!include`` moves only within its directory (Home Assistant resolves an
  include relative to the file that names it), and one holding a ``!secret``
  never past another ``secrets.yaml``.

:func:`listing` answers the question before that one: which blocks are there,
how long is each, and where would it go or why does it stay.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from ruamel.yaml.error import YAMLError

from companion import surgical
from companion.blockrm import YAML_SUFFIXES, BlockRefusedError, refusal_reason
from companion.includes import CONFIGURATION_FILE, include_tag
from companion.loadgraph import load_graph
from companion.yaml_resolver import round_trip_yaml

#: The files Home Assistant's own editors write; a split keeps these domains editable in the UI.
UI_FILES = {"automation": "automations.yaml", "script": "scripts.yaml", "scene": "scenes.yaml"}

#: Read out of configuration.yaml before anything is merged (``auth_providers``, ``packages``).
_HOMEASSISTANT = "homeassistant"

#: A block this short gains nothing from a file of its own. Advice in the listing, never a refusal.
SHORT_LINES = 3

_BLANK = re.compile(r"[ \t]*\r?\n?")
_KEY_REST = re.compile(r":[ \t]*(#.*)?$")


@dataclass
class Block:
    """One top-level key as the listing shows it."""

    key: str
    first_line: int  # 1-based
    lines: int
    target: str | None  # the file a split writes when none is named; None when it cannot be split
    recommended: bool
    reason: str | None  # why it stays, or why a split is not recommended

    def row(self) -> dict[str, object]:
        return {
            "key": self.key,
            "line": self.first_line,
            "lines": self.lines,
            "target": self.target,
            "recommended": self.recommended,
            "reason": self.reason,
        }


@dataclass
class SplitPlan:
    """A move every check has passed: the two texts, proven to load as the one before."""

    root: Path
    source: Path
    rel: str
    key: str
    target: Path
    target_rel: str
    before: str  # the source file's text when planned
    after: str
    content: str  # the new file's text
    include: str  # the line that stays
    lines: tuple[int, int]
    loaded: bool


def _lines(text: str) -> list[str]:
    """``text`` cut after each ``\\n`` only: ``str.splitlines`` also cuts at characters YAML keeps in a scalar."""
    return re.findall(r"[^\n]*\n|[^\n]+$", text)


def _blank(line: str) -> bool:
    return _BLANK.fullmatch(line) is not None


def _yaml() -> Any:
    yaml = round_trip_yaml()
    yaml.preserve_quotes = True
    return yaml


def _walk(node: Any) -> Iterator[Any]:
    stack, seen = [node], set()
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if current.id == "mapping":
            for key, value in current.value:
                stack.extend((key, value))
        elif current.id == "sequence":
            stack.extend(current.value)


def _domain(key: str) -> str:
    return key.split(" ", 1)[0]


def target_name(key: str) -> str:
    """The file a block goes to when the caller names none: the UI's own for its three, ``<key>.yaml`` otherwise."""
    return UI_FILES.get(key) or re.sub(r"[^A-Za-z0-9_-]+", "_", key) + ".yaml"


def _readable(root: Path, source: Path) -> tuple[str, str, Any]:
    """``(rel, text, composed root)`` of a file whose blocks can be listed; :class:`BlockRefusedError` if none."""
    rel = os.path.relpath(source, root)
    if reason := refusal_reason(rel):
        raise BlockRefusedError(reason)
    if not source.name.lower().endswith(YAML_SUFFIXES):
        raise BlockRefusedError(f"{rel} is not a YAML file (*.yaml, *.yml)", status=400)
    if not source.is_file():
        raise BlockRefusedError(f"File not found: {rel}", status=404)
    text = surgical.read_source(root, source)
    try:
        composed = _yaml().compose(StringIO(text))
    except YAMLError as exc:
        raise BlockRefusedError(f"{rel} does not parse as YAML ({exc.__class__.__name__})") from exc
    if composed is None or composed.id != "mapping" or composed.flow_style:
        raise BlockRefusedError(f"{rel} is not a file of top-level `key:` blocks, so there is nothing to split")
    return rel, text, composed


def _spans(text: str, composed: Any) -> list[tuple[int, int]]:
    """Each key's ``[first, end)`` line indices: from its line through its last content line."""
    lines = _lines(text)
    starts = [key.start_mark.line for key, _value in composed.value]
    spans = []
    for start, limit in zip(starts, [*starts[1:], len(lines)], strict=True):
        end = limit
        # Blank lines and column-0 comments after the last content line belong to what follows (C-14's span).
        while end > start + 1 and (_blank(lines[end - 1]) or lines[end - 1].startswith("#")):
            end -= 1
        spans.append((start, end))
    return spans


def _duplicates(composed: Any) -> list[str]:
    counts = Counter(str(key.value) for key, _value in composed.value)
    return sorted(key for key, count in counts.items() if count > 1)


def _why_not(key: Any, value: Any, rest_of_line: str) -> str | None:
    """Why this block has no body to move, or None."""
    if key.id != "scalar" or not str(key.tag).endswith(":str"):
        return "its key is not plain text"
    if _domain(key.value) == _HOMEASSISTANT:
        return "Home Assistant reads auth_providers and packages from here before anything is merged"
    tagged = include_tag(value)
    if tagged is not None:
        return f"already {tagged[0]} {tagged[1]}"
    if value.id == "scalar":
        return "nothing below it" if str(value.value).strip() in ("", "null", "~") else "a single value"
    if value.flow_style:
        return "written in flow style ({...} or [...])"
    if not _KEY_REST.match(rest_of_line):
        return "its value starts on the key's own line (an anchor or a tag)"
    return None


def _rest_of_line(lines: list[str], key: Any) -> str:
    return str(lines[key.start_mark.line][key.end_mark.column :]).rstrip("\r\n")


def listing(root: Path, source: Path) -> dict[str, object]:
    """Every top-level block of ``source`` with where it could go; read only."""
    rel, text, composed = _readable(root, source)
    lines = _lines(text)
    blocks = []
    for (key, value), (start, end) in zip(composed.value, _spans(text, composed), strict=True):
        reason = _why_not(key, value, _rest_of_line(lines, key))
        count = end - start
        name = str(key.value)
        if reason is not None:
            blocks.append(Block(name, start + 1, count, None, False, reason))
            continue
        target = target_name(name)
        advice = None
        beside = source.parent / target
        if os.path.lexists(beside):
            advice = f"{os.path.relpath(beside, root)} already exists; name another file"
        elif rel == CONFIGURATION_FILE and name == "http":
            advice = "Home Assistant 2026.12 and later imports it once and then ignores it; remove it instead"
        elif count <= SHORT_LINES:
            advice = "short enough to stay"
        blocks.append(Block(name, start + 1, count, target, advice is None, advice))
    return {
        "path": rel,
        "lines": len(lines),
        "blocks": [block.row() for block in blocks],
        "duplicates": _duplicates(composed),
    }


def _check_target(root: Path, source: Path, target: Path) -> tuple[str, bool]:
    """``(target_rel, whether Home Assistant loads source)``; :class:`BlockRefusedError` for a target never written."""
    rel = os.path.relpath(target, root)
    if reason := refusal_reason(rel):
        raise BlockRefusedError(reason)
    if not target.name.endswith(".yaml") or target.name.startswith("."):
        raise BlockRefusedError(f"{rel} is not a *.yaml file name", status=400)
    graph = load_graph(root)
    if os.path.lexists(target):
        used = graph.plain_under(str(target)) is not None or graph.loads_under(str(target))
        state = "Home Assistant loads it" if used else "Home Assistant does not load it"
        raise BlockRefusedError(f"{rel} already exists ({state}); a split never writes into a file that is there")
    if graph.would_load(str(target), [str(target)]):
        raise BlockRefusedError(
            f"Home Assistant would load {rel} a second time: the config already includes that file or its directory"
        )
    if source.name == CONFIGURATION_FILE and source.parent == root:
        return rel, True
    return rel, graph.plain_under(str(source)) is not None or graph.loads_under(str(source))


def _check_moves(root: Path, source: Path, target: Path, value: Any, key: str) -> None:
    """Refuse a block whose text would mean something else in the target's directory."""
    if target.parent == source.parent:
        return
    for node in _walk(value):
        if include_tag(node) is not None:
            raise BlockRefusedError(
                f"{key} holds an !include, which is relative to its own file; keep the new file in the same directory"
            )
        if str(node.tag) == "!secret":
            for directory in {*_between(root, source.parent), *_between(root, target.parent)}:
                if (directory / "secrets.yaml").exists():
                    raise BlockRefusedError(
                        f"{key} holds a !secret, and {os.path.relpath(directory, root)}/ has a secrets.yaml of its "
                        "own that could answer it differently; keep the new file in the same directory"
                    )


def _between(root: Path, directory: Path) -> list[Path]:
    """``directory`` and its parents below ``root``: where Home Assistant looks for secrets before the root's."""
    return [d for d in (directory, *directory.parents) if d != root and d.is_relative_to(root)]


def plan(root: Path, source: Path, key: str, target: Path | None) -> SplitPlan:
    """Every check a split makes, dry run and apply alike; :class:`BlockRefusedError` when one fails.

    ``source`` and ``target`` are confined paths (the path guard applied);
    ``target`` None is the default name beside ``source``.
    """
    rel, text, composed = _readable(root, source)
    if duplicates := _duplicates(composed):
        raise BlockRefusedError(
            f"{rel} has {', '.join(duplicates)} more than once; Home Assistant loads only the last one and drops "
            "the rest. Merge them first"
        )
    position = next((i for i, (k, _v) in enumerate(composed.value) if str(k.value) == key), None)
    if position is None:
        raise BlockRefusedError(f"{key} is not a top-level key of {rel}", status=404)
    key_node, value = composed.value[position]
    lines = _lines(text)
    rest = _rest_of_line(lines, key_node)
    if reason := _why_not(key_node, value, rest):
        raise BlockRefusedError(f"{key} in {rel} stays where it is: {reason}")

    target = source.parent / target_name(key) if target is None else target
    target_rel, loaded = _check_target(root, source, target)
    _check_moves(root, source, target, value, key)

    start, end = _spans(text, composed)[position]
    name = Path(os.path.relpath(target, source.parent)).as_posix()
    eol = "\r\n" if lines[start].endswith("\r\n") else "\n"
    match = _KEY_REST.match(rest)
    comment = f" {match.group(1)}" if match and match.group(1) else ""
    include = f"{lines[start][: key_node.end_mark.column]}: !include {name}{comment}"
    content = _dedented(lines[start + 1 : end], value.start_mark.column, key, eol)
    after = "".join(lines[:start]) + include + eol + "".join(_collapsed(lines[end:], limit=_next_key(lines, end)))

    _prove(text, after, content, key, name)
    return SplitPlan(
        root=root,
        source=source,
        rel=rel,
        key=key,
        target=target,
        target_rel=target_rel,
        before=text,
        after=after,
        content=content,
        include=include,
        lines=(start + 1, end),
        loaded=loaded,
    )


def _dedented(body: list[str], indent: int, key: str, eol: str) -> str:
    out = []
    for line in body:
        if _blank(line):
            out.append(line.lstrip(" \t"))
        elif not line[:indent].strip():
            out.append(line[indent:])
        elif line.lstrip().startswith("#"):
            out.append(line.lstrip())  # a comment further left than the block is still the block's
        else:
            raise BlockRefusedError(f"{surgical.REFORMAT_NEEDED}: a line of {key} is indented less than the block")
    text = "".join(out)
    return text if text.endswith("\n") else text + eol


def _next_key(lines: list[str], end: int) -> int:
    """How many lines after ``end`` lie before the next key."""
    count = 0
    while end + count < len(lines) and (_blank(lines[end + count]) or lines[end + count].startswith("#")):
        count += 1
    return count


def _collapsed(tail: list[str], *, limit: int) -> list[str]:
    """``tail`` with runs of blank lines among its first ``limit`` lines cut to one; every other line kept."""
    out: list[str] = []
    for i, line in enumerate(tail):
        if i < limit and _blank(line) and out and _blank(out[-1]):
            continue
        out.append(line)
    return out


def _prove(before: str, after: str, content: str, key: str, name: str) -> None:
    """The move changes nothing that loads, or :class:`BlockRefusedError`; there is no fallback."""
    yaml = _yaml()
    try:
        old = surgical.plain(yaml.load(StringIO(before)))
        new = surgical.plain(yaml.load(StringIO(after)))
        moved = surgical.plain(yaml.load(StringIO(content)))
    except YAMLError as exc:
        raise BlockRefusedError(
            f"{surgical.REFORMAT_NEEDED}: {key} does not stand on its own ({exc.__class__.__name__}); an anchor or "
            "alias may tie it to the rest of the file"
        ) from exc
    expected = {k: (f"!include {name}" if k == key else v) for k, v in old.items()}
    same_order = surgical.ordered(moved) == surgical.ordered(old[key]) and list(new) == list(old)
    if moved != old[key] or new != expected or not same_order:
        raise BlockRefusedError(f"{surgical.REFORMAT_NEEDED}: {key} would not load as it does now")


__all__ = ["SplitPlan", "listing", "plan", "target_name"]
