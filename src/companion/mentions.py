"""Whether a file the walk skipped could name the ids a caller asked about (D-16, hactl #247).

A ``ref`` route steps over a file it cannot parse and names it in ``skipped``,
and a caller certifying something about an id has to treat that file as
"references unknown". Most of the time the file cannot hold the id at all: an
ESPHome node with a stray prose line is unparseable, and its text names none of
the entities a delete is about. With ``ids`` on the request, each ``skipped``
entry says so in ``mentions``, and a caller can stop counting a file whose raw
text proves it holds no literal reference.

The dangerous answer is a false ``false``: a caller could then delete something
a file still names. So every choice here errs towards ``true``, or towards
absent (unknown, which a caller counts like ``true``):

* the match is a plain substring, ignoring case, with no token boundary. That is
  broader than every parsed search a caller runs over the same files (``ref
  scan``'s whole token, hactl's case-insensitive ``\\b(?:ids)\\b`` grep);
* the text is searched in several readings (:func:`text_views`), and a hit in
  any of them counts;
* a file whose bytes cannot be read, or that C-3 refuses, has no answer: this
  module never reads anything ``GET /v1/config/file`` would not serve;
* a ``config`` file that names an include tag has no answer either: the walk did
  not follow its includes, so the files behind it went unread too.
"""

from __future__ import annotations

import codecs
import re
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from companion.pathguard import confine, is_denied_path

if TYPE_CHECKING:
    from companion.refscan import SkipOrigin


def check_ids(raw: str | None) -> tuple[tuple[str, ...] | None, str | None]:
    """The ids a request names (``None`` when it named none), or ``(None, reason)`` when refused.

    An empty value or an empty item is refused, as for ``sources``: an empty id
    is in every text, and a stray comma should not quietly ask about it. The
    reason is returned, not raised, so a route answers its own text.
    """
    if raw is None:
        return None, None
    ids = tuple(part.strip() for part in raw.split(","))
    if "" in ids:
        return None, f"ids must be a comma-separated list of ids, with no empty item; got {raw!r}"
    return tuple(dict.fromkeys(ids)), None


# A tag that pulls another file in: `!include`, every `!include_dir_*`, and any
# spelling of one this service does not know. Broader than the resolver's own
# list on purpose: a false positive only costs an answer.
_INCLUDE_TAG_RE = re.compile(r"!\S*include", re.IGNORECASE)

# YAML double-quoted escapes. Decoding one that was not inside double quotes, or
# that was itself escaped (`\\x41`), only adds a reading: never a false miss.
_HEX_ESCAPE_RE = re.compile(r"\\(?:x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8}))")
# An escaped line break joins the two lines with no separator, and the next
# line's indent is not content.
_ESCAPED_BREAK_RE = re.compile(r"\\\r?\n[ \t]*")
_SIMPLE_ESCAPES = {
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "\t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\x85",
    "_": "\xa0",
    "L": "\u2028",
    "P": "\u2029",
}
_SIMPLE_ESCAPE_RE = re.compile(r"\\([0abt\tnvfre \"/\\N_LP])")

_BOMS: tuple[tuple[bytes, str], ...] = (
    # UTF-32 first: its little-endian mark begins with UTF-16's.
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def _hex(match: re.Match[str]) -> str:
    digits = match.group(1) or match.group(2) or match.group(3)
    try:
        return chr(int(digits, 16))
    except ValueError:  # above U+10FFFF: YAML refuses it too
        return match.group(0)


def unescape_yaml(text: str) -> str:
    """``text`` with YAML's quoted-scalar escapes decoded, wherever they stand."""
    text = _ESCAPED_BREAK_RE.sub("", text)
    text = _HEX_ESCAPE_RE.sub(_hex, text)
    text = _SIMPLE_ESCAPE_RE.sub(lambda m: _SIMPLE_ESCAPES[m.group(1)], text)
    return text.replace("''", "'")


def text_views(data: bytes) -> list[str]:
    """Every reading of ``data`` the raw check searches.

    UTF-8 with invalid bytes replaced; Latin-1, in which every byte is a
    character, so a file in a legacy single-byte encoding reads as written; the
    bytes with NULs removed, which is how an ASCII id reads in a UTF-16 or UTF-32
    file without a byte-order mark; the file decoded by its byte-order mark when
    it has one; and each of those with YAML's escapes decoded. Each reading can
    only add a match, never take one away.
    """
    views = [data.decode("utf-8", errors="replace"), data.decode("latin-1")]
    for bom, codec in _BOMS:
        if data.startswith(bom):
            views.append(data.decode(codec, errors="replace"))
            break
    if b"\x00" in data:
        views.append(data.replace(b"\x00", b"").decode("utf-8", errors="replace"))
    views.extend([unescape_yaml(view) for view in views if "\\" in view or "''" in view])
    return views


def text_mentions(views: Iterable[str], ids: Iterable[str]) -> bool:
    """Whether any id is a substring of any view, ignoring case (``re.IGNORECASE``, as ``ref grep`` does)."""
    patterns = [re.compile(re.escape(i), re.IGNORECASE) for i in ids]
    return any(pattern.search(view) for view in views for pattern in patterns)


def _origin_mentions(origin: SkipOrigin, ids: tuple[str, ...], base: Path) -> bool | None:
    if origin.path is None:
        return None
    try:
        confined = confine(base, origin.path)
    except ValueError:  # outside the config directory (C-3)
        return None
    if is_denied_path(confined, base):  # secrets.yaml, .storage (C-3)
        return None
    try:
        if not confined.is_file():
            return None
        data = confined.read_bytes()
    except OSError:
        return None
    views = text_views(data)
    if origin.follows_includes and any(_INCLUDE_TAG_RE.search(view) for view in views):
        return None
    return text_mentions(views, ids)


def skip_mentions(origins: Iterable[SkipOrigin], ids: tuple[str, ...], base: str | Path) -> bool | None:
    """``mentions`` for one ``skipped`` entry: ``None`` (absent, unknown) unless every origin has an answer.

    One location can be recorded from several places (two includers of one file);
    each is checked, and any unknown makes the entry unknown.
    """
    base_path = Path(base).resolve()
    verdicts = [_origin_mentions(origin, ids, base_path) for origin in origins]
    if not verdicts or any(verdict is None for verdict in verdicts):
        return None
    return any(verdicts)
