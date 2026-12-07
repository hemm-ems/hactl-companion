"""C-23 / D-28: one include graph.

Every reader of the include graph — ``ref scan`` (:mod:`companion.refscan`),
the load graph and mounts behind ``config rm`` / ``block rm``
(:mod:`companion.loadgraph`), the resolver behind ``config file?resolve=true``
(:class:`companion.yaml_resolver.YamlResolver`) and the C-15 domain read
(:mod:`companion.wiring`) — takes its rules from :mod:`companion.includes`.
These tests hold them to one fixture that exercises every tag and the two
rules Home Assistant was observed to apply
(``tests/integration/test_include_dir_oracle.py``): an include is joined to
the directory of the name the chain used (a symlinked includer), and a
directory include skips ``secrets.yaml``.

The second half is the closure: no module but ``includes.py`` spells a
directory-include tag, so a new reader cannot grow its own copy of the rules.
"""

from __future__ import annotations

import io
import os
import tokenize
from pathlib import Path

import pytest

from companion.includes import TAG_RULES, entry_kind
from companion.loadgraph import load_graph, load_mounts
from companion.refscan import SkipLog, iter_config_trees
from companion.wiring import readable_domain_files
from companion.yaml_resolver import YamlResolver

SRC = Path(__file__).resolve().parent.parent / "src" / "companion"

#: Every file Home Assistant loads from :func:`_fixture`'s config, by real path.
LOADED = {
    "configuration.yaml",
    "automations.yaml",
    "scripts/a.yaml",
    "scripts/sub/b.yaml",
    "sensors/s1.yaml",
    "sensors/sub/s2.yaml",
    "groups/g.yaml",
    "templates/t.yaml",
    "real/list.yaml",  # reached as link/list.yaml
    "link/leaf.yaml",  # joined to link/, the name the chain used
}


def _write(base: Path, rel: str, text: str) -> None:
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def config(tmp_path: Path) -> Path:
    base = tmp_path / "config"
    _write(
        base,
        "configuration.yaml",
        "automation: !include automations.yaml\n"
        "script: !include_dir_merge_named scripts\n"
        "sensor: !include_dir_list sensors\n"
        "group: !include_dir_named groups\n"
        "template: !include_dir_merge_list templates\n"
        "linked: !include link/list.yaml\n",
    )
    _write(base, "automations.yaml", "- id: a1\n  alias: one\n")
    _write(base, "scripts/a.yaml", "s_a:\n  alias: a\n")
    _write(base, "scripts/sub/b.yaml", "s_b:\n  alias: b\n")
    _write(base, "scripts/secrets.yaml", "s_secret:\n  alias: never loaded\n")
    _write(base, "scripts/.hidden.yaml", "s_hidden:\n  alias: never loaded\n")
    _write(base, "sensors/s1.yaml", "platform: template\n")
    _write(base, "sensors/sub/s2.yaml", "platform: template\n")
    _write(base, "groups/g.yaml", "name: g\n")
    _write(base, "templates/t.yaml", "- sensor:\n    - name: t\n")
    _write(base, "real/list.yaml", "- !include leaf.yaml\n")
    _write(base, "real/leaf.yaml", "where: real\n")
    _write(base, "link/leaf.yaml", "where: link\n")
    os.symlink("../real/list.yaml", base / "link" / "list.yaml")
    return base


def _rel(base: Path, path: str | Path) -> str:
    return Path(os.path.realpath(path)).relative_to(base.resolve()).as_posix()


def test_ref_scan_walks_what_home_assistant_loads(config: Path) -> None:
    skipped = SkipLog()
    files = {_rel(config, abs_path) for _location, abs_path, _tree in iter_config_trees(config, skipped=skipped)}
    assert files == LOADED
    assert skipped.files() == []


def test_the_load_graph_records_what_home_assistant_loads(config: Path) -> None:
    graph = load_graph(config)
    recorded = {_rel(config, path) for path in (*graph.plain, *graph.members) if os.path.isfile(path)}
    assert recorded == LOADED
    assert not graph.loads_under(str(config.resolve() / "scripts" / "secrets.yaml"))
    assert graph.plain_under(str(config.resolve() / "real" / "leaf.yaml")) is None


def test_the_mounts_are_what_home_assistant_loads(config: Path) -> None:
    mounts, _trees = load_mounts(config)
    assert {_rel(config, mount.file) for mount in mounts} == LOADED


def test_the_resolver_builds_what_home_assistant_builds(config: Path) -> None:
    resolved = YamlResolver(config).load("configuration.yaml")
    assert sorted(resolved["script"]) == ["s_a", "s_b"]
    assert len(resolved["sensor"]) == 2
    assert list(resolved["group"]) == ["g"]
    assert resolved["linked"] == [{"where": "link"}]


def test_the_domain_read_selects_the_same_members(config: Path) -> None:
    files = readable_domain_files(config, "script", "scripts.yaml", strict=True)
    assert sorted(_rel(config, f.path) for f in files) == ["scripts/a.yaml", "scripts/sub/b.yaml"]
    assert {f.kind for f in files} == {"member"}


@pytest.mark.parametrize(
    ("tag", "list_shaped", "kind"),
    [
        (None, False, "keyed"),
        ("!include", True, "root"),
        ("!include_dir_merge_list", True, "member"),
        ("!include_dir_merge_named", False, "member"),
        # `ent related` used to attribute merge_named members to nothing while the
        # C-15 read treated them as members; both now ask entry_kind (D-28).
        ("!include_dir_merge_named", True, "member"),
        ("!include_dir_list", True, "single"),
        ("!include_dir_list", False, None),
        ("!include_dir_named", True, None),
    ],
)
def test_entry_kind_is_the_one_rule(tag: str | None, list_shaped: bool, kind: str | None) -> None:
    assert entry_kind(tag, list_shaped=list_shaped) == kind


def _string_literals(path: Path) -> list[tuple[int, str]]:
    tokens = tokenize.generate_tokens(io.StringIO(path.read_text(encoding="utf-8")).readline)
    return [(tok.start[0], tok.string) for tok in tokens if tok.type == tokenize.STRING]


def _offenders(root: Path) -> list[str]:
    """``file:line`` of every string literal that is a directory-include tag, outside ``includes.py``."""
    dir_tags = [tag for tag, rule in TAG_RULES.items() if rule.directory]
    return [
        f"{path.relative_to(root)}:{line}"
        for path in sorted(root.rglob("*.py"))
        if path.name != "includes.py"
        for line, literal in _string_literals(path)
        if any(literal.strip("'\"") == tag for tag in dir_tags)
    ]


def test_no_module_but_includes_spells_a_directory_include_tag() -> None:
    """A reader that spells ``!include_dir_*`` itself has a second copy of the rules (C-23)."""
    assert _offenders(SRC) == []


def test_the_closure_check_sees_a_planted_copy(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text('if tag == "!include_dir_named":\n    pass\n', encoding="utf-8")
    (tmp_path / "includes.py").write_text('TAG = "!include_dir_list"\n', encoding="utf-8")
    assert _offenders(tmp_path) == ["planted.py:1"]
