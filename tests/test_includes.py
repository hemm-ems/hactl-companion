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
from companion.refscan import SkipLog, iter_config_trees, replace_yaml_literal
from companion.wiring import readable_domain_files
from companion.yaml_resolver import CircularIncludeError, YamlResolver

SRC = Path(__file__).resolve().parent.parent / "src" / "companion"

#: Every file the companion reads from :func:`config`'s config, by real path: what Home Assistant
#: loads, less what the path guard refuses (a target outside the config directory, a member that is
#: ``secrets.yaml`` by another name).
READ = {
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
    # `ddpk` is a symlink to the DIRECTORY dd/a/b, and `..` behind it is resolved by
    # the kernel after the link is followed, as Home Assistant's plain join leaves it.
    "dd/a/b/s.yaml",  # ddpk/s.yaml
    "dd/a/leaf1.yaml",  # ddpk/../leaf1.yaml, written in ddpk/s.yaml (one level)
    "dd/leaf2.yaml",  # ddpk/../../leaf2.yaml (two levels; string-normalized it would leave the config dir)
    "dd/a/dd_autos.yaml",  # automation dd: !include ddpk/../dd_autos.yaml
    "dd/a/pkg_dd.yaml",  # a package: !include ddpk/../pkg_dd.yaml
    "cycle/a.yaml",
    "cycle/b.yaml",
}

#: What Home Assistant loads that the companion does not read: ``groups/z_link.yaml`` is listed by
#: its own name, so HA's ``secrets.yaml`` skip does not apply, and it IS ``groups/secrets.yaml``.
LOADED_UNREAD = {"groups/secrets.yaml"}

WIRING = (
    "script: !include_dir_merge_named scripts\n"
    "sensor: !include_dir_list sensors\n"
    "group: !include_dir_named groups\n"
    "template: !include_dir_merge_list templates\n"
    "linked: !include link/list.yaml\n"
    "dotdot: !include ddpk/s.yaml\n"
)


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
        "automation dd: !include ddpk/../dd_autos.yaml\n" + WIRING + "outside: !include ../outside.yaml\n"
        "cyc: !include cycle/a.yaml\n"
        "homeassistant:\n  packages:\n    pdd: !include ddpk/../pkg_dd.yaml\n",
    )
    # The same wiring without the two includes the resolver refuses (outside, a cycle), for its test.
    _write(base, "view.yaml", WIRING)
    _write(tmp_path, "outside.yaml", "where: outside\n")
    _write(base, "automations.yaml", "- id: a1\n  alias: one\n")
    _write(base, "scripts/a.yaml", "s_a:\n  alias: a\n")
    _write(base, "scripts/sub/b.yaml", "s_b:\n  alias: b\n")
    _write(base, "scripts/secrets.yaml", "s_secret:\n  alias: never loaded\n")
    _write(base, "scripts/.hidden.yaml", "s_hidden:\n  alias: never loaded\n")
    _write(base, "scripts/.hiddendir/h.yaml", "s_hidden_dir:\n  alias: never loaded\n")
    _write(base, "scripts/c.yml", "s_yml:\n  alias: never loaded\n")
    _write(base, "sensors/s1.yaml", "platform: template\n")
    _write(base, "sensors/sub/s2.yaml", "platform: template\n")
    _write(base, "groups/g.yaml", "name: g\n")
    _write(base, "groups/secrets.yaml", "name: sec\n")
    os.symlink("secrets.yaml", base / "groups" / "z_link.yaml")
    _write(base, "templates/t.yaml", "- sensor:\n    - name: t\n")
    _write(base, "real/list.yaml", "- !include leaf.yaml\n")
    _write(base, "real/leaf.yaml", "where: real\n")
    _write(base, "link/leaf.yaml", "where: link\n")
    os.symlink("../real/list.yaml", base / "link" / "list.yaml")
    _write(base, "dd/a/b/s.yaml", "- !include ../leaf1.yaml\n- !include ../../leaf2.yaml\n")
    _write(base, "dd/a/leaf1.yaml", "where: dd_one\n")
    _write(base, "dd/leaf2.yaml", "where: dd_two\n")
    _write(base, "dd/a/dd_autos.yaml", "- id: dd_physical\n  alias: physical\n")
    _write(base, "dd/a/pkg_dd.yaml", "script:\n  s_pkg:\n    alias: p\n")
    # Decoys where a string-normalized join would land instead.
    _write(base, "leaf1.yaml", "where: decoy_one\n")
    _write(base, "dd_autos.yaml", "- id: dd_lexical\n  alias: decoy\n")
    _write(base, "pkg_dd.yaml", "script:\n  s_decoy:\n    alias: decoy\n")
    os.symlink("dd/a/b", base / "ddpk")
    _write(base, "cycle/a.yaml", "- !include b.yaml\n")
    _write(base, "cycle/b.yaml", "- !include a.yaml\n")
    return base


def _rel(base: Path, path: str | Path) -> str:
    return Path(os.path.realpath(path)).relative_to(base.resolve()).as_posix()


def test_ref_scan_walks_what_home_assistant_loads(config: Path) -> None:
    skipped = SkipLog()
    files = {_rel(config, abs_path) for _location, abs_path, _tree in iter_config_trees(config, skipped=skipped)}
    assert files == READ
    assert {(record.location, record.reason) for record in skipped.files()} == {
        ("outside.yaml", "unreadable"),
        ("groups/secrets.yaml", "unreadable"),
    }


def test_replace_chains_follow_all_directory_tags_and_the_lexical_includer(config: Path) -> None:
    _write(config, "scripts/a.yaml", "s_a:\n  sequence: !include ../shared.yaml\n")
    _write(config, "templates/t.yaml", "- sensor:\n    - unique_id: room\n      state: !include ../shared.yaml\n")
    _write(config, "groups/g.yaml", "entities: !include ../shared.yaml\n")
    _write(config, "sensors/s1.yaml", "items: !include ../shared.yaml\n")
    _write(config, "shared.yaml", "- sensor.gone\n")
    _write(config, "link/leaf.yaml", "value: sensor.gone\n")
    _write(config, "real/leaf.yaml", "value: sensor.gone\n")
    _write(config, "groups/secrets.yaml", "value: sensor.gone\n")

    changes = replace_yaml_literal(config, "sensor.gone", "sensor.new", dry_run=True)
    assert len(changes) == 2
    chains = {change["location"]: change["include_chains"] for change in changes}
    assert chains["link/leaf.yaml"] == [
        [
            {"file": "configuration.yaml", "path": "linked"},
            {"file": "real/list.yaml", "path": "[0]"},
            {"file": "link/leaf.yaml"},
        ]
    ]
    assert chains["shared.yaml"] == [
        [{"file": "configuration.yaml", "path": domain}, hop, {"file": "shared.yaml"}]
        for domain, hop in [
            ("script", {"file": "scripts/a.yaml", "entry_id": "s_a", "path": "sequence"}),
            ("sensor", {"file": "sensors/s1.yaml", "path": "items"}),
            ("group", {"file": "groups/g.yaml", "path": "entities"}),
            ("template", {"file": "templates/t.yaml", "entry_id": "room", "path": "state"}),
        ]
    ]


def test_replace_chains_use_the_original_entry_id_and_keep_unowned_paths(config: Path) -> None:
    _write(
        config,
        "configuration.yaml",
        "homeassistant:\n  packages: !include_dir_named packages\n"
        "script: !include_dir_named named\n"
        "variables:\n  script:\n    decoy: !include shared.yaml\n",
    )
    _write(config, "packages/heat.yaml", "automation home: !include_dir_list ../heating\n")
    _write(config, "heating/a.yaml", "id: sensor.gone\ntrigger: !include ../shared.yaml\n")
    _write(config, "named/demo.yaml", "sequence: !include ../shared.yaml\n")
    _write(config, "shared.yaml", "- sensor.gone\n")
    changes = replace_yaml_literal(config, "sensor.gone", "sensor.new", dry_run=True)
    shared = next(c for c in changes if c["location"] == "shared.yaml")
    assert [chain[-2] for chain in shared["include_chains"]] == [
        {"file": "configuration.yaml", "path": "variables.script.decoy"},
        {"file": "named/demo.yaml", "entry_id": "demo", "path": "sequence"},
        {"file": "heating/a.yaml", "entry_id": "sensor.gone", "path": "trigger"},
    ]


def test_the_load_graph_records_what_home_assistant_loads(config: Path) -> None:
    graph = load_graph(config)
    recorded = {_rel(config, path) for path in (*graph.plain, *graph.members) if os.path.isfile(path)}
    assert recorded == READ | LOADED_UNREAD
    assert not graph.loads_under(str(config.resolve() / "scripts" / "secrets.yaml"))
    assert graph.plain_under(str(config.resolve() / "real" / "leaf.yaml")) is None
    for decoy in ("leaf1.yaml", "dd_autos.yaml", "pkg_dd.yaml"):
        assert graph.plain_under(str(config.resolve() / decoy)) is None, decoy
    # Removing the directory symlink breaks every path through it: it is on the chain.
    assert graph.plain_under(str(config.resolve() / "ddpk")) is not None


def test_the_mounts_are_what_home_assistant_loads(config: Path) -> None:
    mounts, _trees = load_mounts(config)
    assert {_rel(config, mount.file) for mount in mounts} == READ


def test_the_resolver_builds_what_home_assistant_builds(config: Path) -> None:
    resolver = YamlResolver(config)
    resolved = resolver.load("view.yaml")
    assert sorted(resolved["script"]) == ["s_a", "s_b"]
    assert len(resolved["sensor"]) == 2
    # z_link.yaml is secrets.yaml: HA loads it, the companion skips it and says so (C-3).
    assert list(resolved["group"]) == ["g"]
    assert resolver.skipped == ["groups/z_link.yaml"]
    assert resolved["linked"] == [{"where": "link"}]
    assert resolved["dotdot"] == [{"where": "dd_one"}, {"where": "dd_two"}]


def test_the_resolver_refuses_a_cycle(config: Path) -> None:
    with pytest.raises(CircularIncludeError):
        YamlResolver(config).load("cycle/a.yaml")


def test_the_domain_read_selects_the_same_members(config: Path) -> None:
    files = readable_domain_files(config, "script", "scripts.yaml", strict=True)
    assert sorted(_rel(config, f.path) for f in files) == ["dd/a/pkg_dd.yaml", "scripts/a.yaml", "scripts/sub/b.yaml"]
    assert {f.kind for f in files} == {"member", "keyed"}


def test_the_domain_read_follows_a_directory_symlink_then_dotdot(config: Path) -> None:
    files = readable_domain_files(config, "automation", "automations.yaml", strict=True, list_entries=True)
    assert sorted(_rel(config, f.path) for f in files) == ["automations.yaml", "dd/a/dd_autos.yaml"]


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
    # An f-string is FSTRING_START / FSTRING_MIDDLE / FSTRING_END since Python 3.12; its text is the middle.
    kinds = {tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", tokenize.STRING)}
    return [(tok.start[0], tok.string) for tok in tokens if tok.type in kinds]


#: The start every directory-include tag shares. A literal that opens with it is a tag, or a test for
#: one (``tag.startswith("!include_dir_")``), and either way a second copy of the rules.
DIR_TAG_STEM = "!include_d"


def _content(literal: str) -> str:
    """A string token's text without its prefix letters (``f``, ``r``, ...) and quotes."""
    return literal.lstrip("rRbBuUfF").strip("'\"")


def _offenders(root: Path) -> list[str]:
    """``file:line`` of every string literal that spells a directory-include tag, outside ``includes.py``."""
    assert all(tag.startswith(DIR_TAG_STEM) for tag, rule in TAG_RULES.items() if rule.directory)
    return [
        f"{path.relative_to(root)}:{line}"
        for path in sorted(root.rglob("*.py"))
        if path.name != "includes.py"
        for line, literal in _string_literals(path)
        if _content(literal).startswith(DIR_TAG_STEM)
    ]


def test_no_module_but_includes_spells_a_directory_include_tag() -> None:
    """A reader that spells ``!include_dir_*`` itself has a second copy of the rules (C-23)."""
    assert _offenders(SRC) == []


@pytest.mark.parametrize(
    "spelling",
    [
        'tag == "!include_dir_named"',
        "tag.startswith('!include_dir_')",
        'tag.startswith(r"!include_dir")',
        'f"!include_dir_{kind}" == tag',
    ],
)
def test_the_closure_check_sees_a_planted_copy(tmp_path: Path, spelling: str) -> None:
    (tmp_path / "planted.py").write_text(f"if {spelling}:\n    pass\n", encoding="utf-8")
    (tmp_path / "includes.py").write_text('TAG = "!include_dir_list"\n', encoding="utf-8")
    assert _offenders(tmp_path) == ["planted.py:1"]
