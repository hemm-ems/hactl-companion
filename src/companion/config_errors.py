"""Errors for a config file the companion cannot use as config (D-23).

Both are the *server's data* being wrong, not the request and not the server:
``server.config_error_middleware`` answers each with a 422 on every route, so a
route only has to raise them. A 5xx would be wrong twice over: it claims a
server fault, and hactl retries an idempotent 5xx three times for a file that
does not parse differently the second time (D-13).
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from companion.yaml_resolver import ConfigYamlError


class ConfigShapeError(Exception):
    """A fixed-shape config file (``automations.yaml`` a list, ``scripts.yaml`` a mapping) has the wrong top level."""

    def __init__(self, location: str, shape: str) -> None:
        self.location = location
        self.shape = shape
        super().__init__(f"{location} must be a top-level {shape}")


def config_location(base: str | Path, target: Path) -> str:
    """``target`` as the config-relative path an error names; its bare name when it is not under ``base``."""
    try:
        return target.resolve().relative_to(Path(base).resolve()).as_posix()
    except ValueError:
        return target.name


def parse_config(yaml: YAML, source: str, location: str) -> Any:
    """Parse ``source`` with ``yaml``; a YAML error becomes a :class:`ConfigYamlError` naming ``location``.

    The loader's own error does not know which file it read (it parsed a
    string), and its text quotes the offending source line, so it is never the
    message: :class:`ConfigYamlError` keeps only the problem, line and column.
    """
    try:
        return yaml.load(StringIO(source))
    except YAMLError as exc:
        raise ConfigYamlError.from_error(location, exc) from exc
