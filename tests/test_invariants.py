"""Cross-cutting invariant tests, quantified over the full route table.

``INVARIANTS.md`` at the repo root states the companion's cross-cutting rules;
this module is their enforcement. Every test derives its case list from
``ENDPOINT_META`` — the same table that generates the OpenAPI spec and that
``test_openapi.py`` proves complete against the registered routes — so a newly
added route is covered automatically. A new *mutating* route additionally
fails the classification canary until a human sorts it into ``FILE_WRITES``
(with a request probe) or ``SERVICE_ENDPOINTS`` (with a reason).

The point of quantifying: the 2026-07 review bugs (auth spoof, write-gate
holes) were not misunderstood features but route #N forgetting a rule routes
#1..N-1 followed. Example-based tests cannot catch that; a table-driven sweep
can.
"""

from __future__ import annotations

import asyncio
import difflib
import errno
import json
import os
import re
import shutil
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient
from ruamel.yaml import YAML

from companion import atomicio, core_api, trash, writelock
from companion.backups import BACKUP_DIRNAME
from companion.openapi import ENDPOINT_META
from companion.refsources import ESPHOME_DIR, SEARCH_ONLY_SOURCES
from companion.server import AUTH_EXEMPT_PATHS, create_app
from tests.conftest import FIXTURES_DIR
from tests.refsources_fixture import seed_all as seed_ref_sources

_TEXT = "text/plain"


def _url(path: str) -> str:
    """Substitute a dummy value for path-template segments like ``{domain}``."""
    return re.sub(r"\{[^}]+\}", "probe", path)


def _params(keys: Any) -> list[Any]:
    return [pytest.param(method, path, id=f"{method} {path}") for method, path in sorted(keys)]


# ---------------------------------------------------------------------------
# C-1: auth on every route
# ---------------------------------------------------------------------------

PROTECTED = [(m, p) for (m, p) in ENDPOINT_META if p not in AUTH_EXEMPT_PATHS]


def test_auth_exemptions_are_exactly_health_and_status() -> None:
    """Canary: widening the exemption set must be a conscious, reviewed act."""
    assert {"/v1/health", "/v1/status"} == AUTH_EXEMPT_PATHS, (
        f"AUTH_EXEMPT_PATHS changed to {sorted(AUTH_EXEMPT_PATHS)} — if intentional, update INVARIANTS.md C-1 "
        "and this canary in the same PR"
    )


@pytest.mark.parametrize(("method", "path"), _params(PROTECTED))
async def test_missing_token_rejected(client: TestClient, method: str, path: str) -> None:
    resp = await client.request(method, _url(path))
    assert resp.status == 401, f"{method} {path} answered {resp.status} without any credential"


@pytest.mark.parametrize(("method", "path"), _params(PROTECTED))
async def test_wrong_token_rejected(client: TestClient, method: str, path: str) -> None:
    resp = await client.request(method, _url(path), headers={"Authorization": "Bearer wrong-token"})
    assert resp.status == 401, f"{method} {path} answered {resp.status} with a wrong bearer token"


@pytest.mark.parametrize(("method", "path"), _params(PROTECTED))
async def test_spoofed_ingress_header_rejected(client: TestClient, method: str, path: str) -> None:
    """The client-controlled X-Ingress-Path header must never bypass auth on its own.

    The test client connects from 127.0.0.1, which is not a trusted ingress
    proxy IP — so the header alone has to be worthless on every single route.
    """
    resp = await client.request(method, _url(path), headers={"X-Ingress-Path": "/api/hassio_ingress/abc123"})
    assert resp.status == 401, f"{method} {path} answered {resp.status} for a spoofed ingress header"


#: Each header a proxy-aware rewrite of ``is_trusted_ingress`` might consult for the
#: "real" client address, naming the trusted proxy as the client.
_FORWARDED_SPOOFS = {
    "X-Forwarded-For": "{ip}",
    "X-Forwarded-For (list)": "{ip}, 127.0.0.1",
    "Forwarded": "for={ip}",
    "X-Real-IP": "{ip}",
}


@pytest.mark.parametrize("spoof", sorted(_FORWARDED_SPOOFS))
@pytest.mark.parametrize(("method", "path"), _params(PROTECTED))
async def test_forwarded_address_spoof_rejected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, method: str, path: str, spoof: str
) -> None:
    """C-1: the source address is the socket peer, never a forwarding header.

    The test client connects from 127.0.0.1; the trusted proxy is set to an
    address it is not. A request carrying the ingress header *and* a forwarding
    header that names the trusted proxy must still be refused: those headers are
    client-controlled, so honouring one would let any peer authenticate with two
    headers (review D, CM1: that rewrite of ``is_trusted_ingress`` passed every
    non-Docker test before this sweep).
    """
    trusted = "172.30.32.2"
    monkeypatch.setenv("INGRESS_PROXY_IPS", trusted)
    header = spoof.split(" ", 1)[0]
    headers = {"X-Ingress-Path": "/api/hassio_ingress/abc123", header: _FORWARDED_SPOOFS[spoof].format(ip=trusted)}
    resp = await client.request(method, _url(path), headers=headers)
    assert resp.status == 401, f"{method} {path} answered {resp.status} for a spoofed {spoof} header"


# ---------------------------------------------------------------------------
# C-7 / D-19: a query parameter the route does not declare is refused
# ---------------------------------------------------------------------------


def _declared_query(method: str, path: str) -> list[str]:
    params = ENDPOINT_META[(method, path)].get("parameters", [])
    return sorted(p["name"] for p in params if p.get("in") == "query")  # type: ignore[union-attr]


@pytest.mark.parametrize(("method", "path"), _params(ENDPOINT_META))
async def test_undeclared_query_param_refused(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, method: str, path: str
) -> None:
    """D-19: an unknown key is a 400 naming it and the route's accepted ones, and nothing is touched.

    The accepted list in the message is compared against ``ENDPOINT_META``, so
    the refusal and the spec cannot disagree. Unauthenticated, the same request
    is a 401: the check runs after auth (C-1 first).
    """
    before = _snapshot(config_dir)
    url = f"{_url(path)}?bogus_flag=true"

    resp = await client.request(method, url, headers=auth_headers)

    assert resp.status == 400, f"{method} {path} answered {resp.status} for an undeclared query parameter"
    message = (await resp.json())["error"]["message"]
    accepted = ", ".join(_declared_query(method, path)) or "none"
    assert message == (
        f"Unknown query parameter(s) for {method} {path}: bogus_flag. This route accepts: {accepted}."
    ), message
    assert _snapshot(config_dir) == before, f"{method} {path}: a refused request modified files on disk"
    if path not in AUTH_EXEMPT_PATHS:
        unauthenticated = await client.request(method, url)
        assert unauthenticated.status == 401


@pytest.mark.parametrize(("method", "path"), _params(ENDPOINT_META))
async def test_declared_query_params_are_not_refused(
    client: TestClient, auth_headers: dict[str, str], method: str, path: str
) -> None:
    """D-19's other half: every declared key passes the gate (whatever the handler then makes of its value)."""
    declared = _declared_query(method, path)
    query = "&".join(f"{name}=x" for name in declared)
    resp = await client.request(method, f"{_url(path)}?{query}", headers=auth_headers)
    if resp.status == 400:
        message = (await resp.json())["error"]["message"]
        assert not message.startswith("Unknown query parameter"), f"{method} {path}: {message}"


# ---------------------------------------------------------------------------
# C-4 / C-5: write gate — dry-run defaults and backup-before-mutate
# ---------------------------------------------------------------------------


def _seed_ref_target(config_dir: Path) -> None:
    """A reference to rewrite, beside a block a whole-file dump would re-indent.

    The four-space block is what makes the C-14 sweep able to tell the two
    writers apart on this route: ruamel re-indents it to two spaces, a splice
    leaves it alone.
    """
    (config_dir / "configuration.yaml").write_text(
        "probe_block:\n    name: Probe home\n    unit_system: metric\nsensor:\n  value: sensor.gone\n",
        encoding="utf-8",
    )


# Every file-mutating endpoint, with a request that provably reaches its write
# path against the standard fixtures (asserted below — a probe that stops
# writing fails loudly rather than passing vacuously).
#   gated: endpoint declares dry_run (spec cross-checked in
#          test_dry_run_gated_classification_matches_spec)
#   url/data/json: request WITHOUT dry_run — C-4 asserts omission never writes
#   apply: overrides for apply mode (dry_run=false) — C-5 asserts backups
#   wiring: {"domain": ...} for a route that CREATES a new definition in a file
#           chosen by convention — C-10 sweeps these (see below). Routes without
#           it must give a `no_wiring_reason`; the canary enforces the choice.
#   surgical: the file this route writes — C-14 sweeps it and proves the write
#           left every byte outside its own entry alone. A route that rewrites a
#           whole file by nature must give a `whole_file_reason` instead.
#   check_config: True when this probe's apply reaches HA's `check_config` —
#           C-6 sweeps every probe and proves which ones do, and that each one
#           compares before and after instead of reading the verdict.
def _seed_orphan_tree(config_dir: Path) -> None:
    """A tree Home Assistant does not load, for the path-removal probe."""
    (config_dir / "notebooks" / "sub").mkdir(parents=True)
    (config_dir / "notebooks" / "a.ipynb").write_text("{}\n", encoding="utf-8")
    (config_dir / "notebooks" / "sub" / "b.txt").write_text("b\n", encoding="utf-8")
    (config_dir / "notebooks" / "link").symlink_to("../configuration.yaml")


_RESTORE_ID = "20261128T120000Z"


def _seed_trashed_tree(config_dir: Path) -> None:
    """The orphan tree, moved into a batch with a fixed id the way a removal moves it, for the restore probe."""
    _seed_orphan_tree(config_dir)
    root = config_dir.resolve()
    directory = root / BACKUP_DIRNAME / trash.TRASH_DIRNAME / _RESTORE_ID
    directory.mkdir(parents=True)
    batch = trash.Batch(
        trash_id=_RESTORE_ID, directory=directory, source=root / "notebooks", dest=directory / "notebooks"
    )
    os.rename(batch.source, batch.dest)
    trash.write_manifest(batch, root, kind="dir", loaded=False, validated=False)


def _seed_block_target(config_dir: Path) -> None:
    """A loaded configuration.yaml with a node to remove, beside a block a whole-file dump would re-indent."""
    path = config_dir / "configuration.yaml"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "\nprobe_block:\n    name: Probe home\n    unit_system: metric\n"
        + "shell_command:\n  # goes with it\n  probe_old: echo old\n  probe_keep: echo keep\n",
        encoding="utf-8",
    )


_BACKUP_NAME = "automations.yaml.bak.20260101T000000"


def _seed_backup(config_dir: Path) -> None:
    """An older automations.yaml among the backups, for the restore probe."""
    directory = config_dir / BACKUP_DIRNAME
    directory.mkdir()
    (directory / _BACKUP_NAME).write_text("- id: automation.older\n  alias: Older\n", encoding="utf-8")


FILE_WRITES: dict[tuple[str, str], dict[str, Any]] = {
    ("POST", "/v1/config/split"): {
        # C-25: one block's bytes move to a new file; C-14 bounds what the old file loses.
        "surgical": "configuration.yaml",
        "url": "/v1/config/split",
        "json": {"path": "configuration.yaml", "key": "shell_command"},
        "gated": True,
        "seed": _seed_block_target,
        "apply": {"json": {"path": "configuration.yaml", "key": "shell_command", "dry_run": False}},
        "no_wiring_reason": "writes the include and the file it names together; the pair is proven to load the same",
        "check_config": True,
    },
    ("POST", "/v1/config/backups/restore"): {
        "whole_file_reason": "writes back the whole file a backup holds",
        "url": "/v1/config/backups/restore",
        "json": {"path": "automations.yaml", "backup": _BACKUP_NAME},
        "gated": True,
        "seed": _seed_backup,
        "apply": {"json": {"path": "automations.yaml", "backup": _BACKUP_NAME, "dry_run": False}},
        "no_wiring_reason": "puts back text the file held; HA check_config validates the result (C-6)",
        "check_config": True,
    },
    ("DELETE", "/v1/config/file"): {
        # C-18: the path moves whole into the trash, so C-5's backup IS the trash copy.
        "removes_path": "notebooks",
        "url": "/v1/config/file?path=notebooks",
        "gated": True,
        "seed": _seed_orphan_tree,
        "apply": {"url": "/v1/config/file?path=notebooks&dry_run=false"},
        "whole_file_reason": "moves a path whole into the trash with one rename; rewrites no bytes of any file",
        "no_wiring_reason": "removes a path; creates no definition (a loaded path is validated by C-6 instead)",
    },
    ("POST", "/v1/config/trash/restore"): {
        # C-20: the batch moves back whole with one rename; the only write outside the trash is that rename.
        "restores_path": "notebooks",
        "url": "/v1/config/trash/restore",
        "json": {"trash_id": _RESTORE_ID},
        "gated": True,
        "seed": _seed_trashed_tree,
        "apply": {"json": {"trash_id": _RESTORE_ID, "dry_run": False}},
        "whole_file_reason": "moves a path whole out of the trash with one rename; rewrites no bytes of any file",
        "no_wiring_reason": "puts back a path that was there; a path HA would load is validated by C-6 instead",
    },
    ("POST", "/v1/config/trash/empty"): {
        # C-18's one deliberate exception (D-12): the only route that deletes, and only inside the trash.
        "empties_trash": _RESTORE_ID,
        "url": "/v1/config/trash/empty",
        "json": {"older_than_seconds": 0},
        "gated": True,
        "seed": _seed_trashed_tree,
        "apply": {"json": {"older_than_seconds": 0, "dry_run": False}},
        "whole_file_reason": "deletes whole trash batches and records; rewrites no bytes of any file",
        "no_wiring_reason": "deletes only what is in the trash, which Home Assistant never loads",
    },
    ("DELETE", "/v1/config/block"): {
        # D-11: one node cut out of a file that stays; C-14 bounds the bytes, C-5 keeps the old ones.
        "surgical": "configuration.yaml",
        "url": "/v1/config/block?path=configuration.yaml&key=shell_command.probe_old",
        "gated": True,
        "seed": _seed_block_target,
        "apply": {"url": "/v1/config/block?path=configuration.yaml&key=shell_command.probe_old&dry_run=false"},
        "no_wiring_reason": "removes a node; creates no definition (a loaded file is validated by C-6 instead)",
        "check_config": True,
    },
    ("PUT", "/v1/config/file"): {
        "whole_file_reason": "the caller supplies the whole file; there is no single entry to scope a write to",
        "url": "/v1/config/file?path=automations.yaml",
        "data": "probe:\n  value: 1\n",
        "gated": True,
        "apply": {"url": "/v1/config/file?path=automations.yaml&dry_run=false"},
        "no_wiring_reason": "caller names the path explicitly; HA check_config validates the result (C-6)",
        "check_config": True,
    },
    ("PUT", "/v1/config/template"): {
        "surgical": "template.yaml",
        "url": "/v1/config/template?id=tpl_energie_zaehler",
        "data": 'name: "Updated"\nunique_id: tpl_energie_zaehler\nstate: "{{ 1 }}"\n',
        "gated": True,
        "apply": {"url": "/v1/config/template?id=tpl_energie_zaehler&dry_run=false"},
        "no_wiring_reason": "edits an entry that already exists; refusing would strand a user mid-cleanup",
    },
    ("POST", "/v1/config/template"): {
        "surgical": "template.yaml",
        "url": "/v1/config/template?domain=sensor",
        "data": 'name: "New"\nunique_id: tpl_probe\nstate: "{{ 1 }}"\n',
        "gated": False,
        "wiring": {"domain": "template"},
    },
    ("DELETE", "/v1/config/template"): {
        "surgical": "template.yaml",
        "url": "/v1/config/template?id=tpl_energie_zaehler",
        "gated": False,
        "no_wiring_reason": "removes an entry; a user must be able to clean up a file HA ignores",
    },
    ("PUT", "/v1/config/script"): {
        "surgical": "scripts.yaml",
        "url": "/v1/config/script?id=welcome_home",
        "data": "alias: Updated\nsequence:\n  - service: light.turn_on\n",
        "gated": True,
        "apply": {"url": "/v1/config/script?id=welcome_home&dry_run=false"},
        "no_wiring_reason": "edits an entry that already exists; refusing would strand a user mid-cleanup",
    },
    ("POST", "/v1/config/script"): {
        "surgical": "scripts.yaml",
        "url": "/v1/config/script",
        "data": "probe_script:\n  alias: Probe\n  sequence:\n    - service: light.turn_off\n",
        "gated": False,
        "wiring": {"domain": "script"},
    },
    ("DELETE", "/v1/config/script"): {
        "surgical": "scripts.yaml",
        "url": "/v1/config/script?id=welcome_home",
        "gated": False,
        "no_wiring_reason": "removes an entry; a user must be able to clean up a file HA ignores",
    },
    ("PUT", "/v1/config/automation"): {
        "surgical": "automations.yaml",
        "url": "/v1/config/automation?id=automation.door_light",
        "data": "id: automation.door_light\nalias: Updated\ntrigger: []\naction: []\n",
        "gated": True,
        "apply": {"url": "/v1/config/automation?id=automation.door_light&dry_run=false"},
        "no_wiring_reason": "edits an entry that already exists; refusing would strand a user mid-cleanup",
    },
    ("POST", "/v1/config/automation"): {
        "surgical": "automations.yaml",
        "url": "/v1/config/automation",
        "data": "id: automation.probe\nalias: Probe\ntrigger: []\naction: []\n",
        "gated": False,
        "wiring": {"domain": "automation"},
    },
    ("DELETE", "/v1/config/automation"): {
        "surgical": "automations.yaml",
        "url": "/v1/config/automation?id=automation.door_light",
        "gated": False,
        "no_wiring_reason": "removes an entry; a user must be able to clean up a file HA ignores",
    },
    ("POST", "/v1/config/helper"): {
        "surgical": "input_boolean.yaml",
        "url": "/v1/config/helper?domain=input_boolean",
        "data": "probe_helper:\n  name: Probe\n",
        "gated": False,
        "wiring": {"domain": "input_boolean"},
    },
    ("PUT", "/v1/config/helper"): {
        "surgical": "input_boolean.yaml",
        "url": "/v1/config/helper?id=guest_mode",
        "data": "name: Probe 2\n",
        "gated": False,
        "no_wiring_reason": "edits an entry that already exists; refusing would strand a user mid-cleanup",
    },
    ("DELETE", "/v1/config/helper"): {
        "surgical": "input_boolean.yaml",
        "url": "/v1/config/helper?id=guest_mode",
        "gated": False,
        "no_wiring_reason": "removes an entry; a user must be able to clean up a file HA ignores",
    },
    ("POST", "/v1/ref/replace"): {
        "surgical": "configuration.yaml",
        "url": "/v1/ref/replace",
        "json": {"old": "sensor.gone", "new": "sensor.new"},
        "gated": True,
        "seed": _seed_ref_target,
        "apply": {"json": {"old": "sensor.gone", "new": "sensor.new", "dry_run": False}},
        "no_wiring_reason": "rewrites files already reachable from configuration.yaml; creates no file",
        # C-19: the same rewrite, applied, with every search source named.
        "widened": {
            "url": "/v1/ref/replace",
            "json": {"old": "sensor.gone", "new": "sensor.new", "dry_run": False, "sources": "config,esphome,entries"},
        },
    },
}

# Mutating endpoints that never touch the /config YAML graph — each with the
# reason it sits outside the file-write gate.
SERVICE_ENDPOINTS: dict[tuple[str, str], str] = {
    ("POST", "/v1/ha/reload/{domain}"): "HA service call; touches no config files",
    ("POST", "/v1/ha/check-config"): "HA service call; touches no config files",
    (
        "POST",
        "/v1/wireguard/config",
    ): "writes WireGuard add-on config via Supervisor and /etc/wireguard, not /config YAML",
    ("POST", "/v1/wireguard/start"): "Supervisor add-on control; no file writes",
    ("POST", "/v1/wireguard/stop"): "Supervisor add-on control; no file writes",
}


def test_every_mutating_endpoint_is_classified() -> None:
    """Canary: a new PUT/POST/DELETE route must be sorted into a bucket."""
    mutating = {key for key in ENDPOINT_META if key[0] in {"PUT", "POST", "DELETE"}}
    classified = FILE_WRITES.keys() | SERVICE_ENDPOINTS.keys()
    assert mutating == classified, (
        f"unclassified mutating endpoints: {sorted(mutating - classified)} — add each to FILE_WRITES (with a "
        f"request probe) or SERVICE_ENDPOINTS (with a reason). Stale entries: {sorted(classified - mutating)}"
    )


def _declared_dry_run_params() -> list[tuple[str, str, object]]:
    """Every dry_run parameter in the spec (query or request-body) with its default."""
    found: list[tuple[str, str, object]] = []
    for (method, path), meta in ENDPOINT_META.items():
        for param in meta.get("parameters", []):  # type: ignore[union-attr]
            if param["name"] == "dry_run":
                found.append((method, path, param["schema"].get("default")))
        body = meta.get("requestBody")
        if isinstance(body, dict):
            for content in body.get("content", {}).values():
                props = content.get("schema", {}).get("properties", {})
                if "dry_run" in props:
                    found.append((method, path, props["dry_run"].get("default")))
    return found


def test_every_declared_dry_run_defaults_true() -> None:
    declared = _declared_dry_run_params()
    assert declared, "no dry_run parameters found in ENDPOINT_META — did the spec change shape?"
    for method, path, default in declared:
        assert default is True, f"{method} {path}: spec default for dry_run must be True, got {default!r}"


def test_dry_run_gated_classification_matches_spec() -> None:
    """The gated flags above must agree with the spec — neither may drift alone."""
    specced = {(method, path) for method, path, _default in _declared_dry_run_params()}
    classified = {key for key, probe in FILE_WRITES.items() if probe["gated"]}
    assert specced == classified, (
        f"spec-declared dry_run endpoints {sorted(specced)} != gated FILE_WRITES entries {sorted(classified)}"
    )


def _snapshot(root: Path) -> dict[str, bytes]:
    """Every file's bytes; a symlink as its own text, never followed (a moved link may dangle in the trash)."""
    found: dict[str, bytes] = {}
    for p in root.rglob("*"):
        if p.is_symlink():
            found[str(p.relative_to(root))] = b"symlink -> " + os.readlink(p).encode()
        elif p.is_file():
            found[str(p.relative_to(root))] = p.read_bytes()
    return found


def _request_kwargs(probe: dict[str, Any], auth_headers: dict[str, str], *, apply: bool = False) -> dict[str, Any]:
    overrides = probe.get("apply", {}) if apply else {}
    kwargs: dict[str, Any] = {"headers": dict(auth_headers)}
    data = overrides.get("data", probe.get("data"))
    json_body = overrides.get("json", probe.get("json"))
    if data is not None:
        kwargs["data"] = data
        kwargs["headers"]["Content-Type"] = _TEXT
    if json_body is not None:
        kwargs["json"] = json_body
    return kwargs


def _probe_url(probe: dict[str, Any], *, apply: bool = False) -> str:
    if apply:
        return probe.get("apply", {}).get("url", probe["url"])
    return probe["url"]


@pytest.mark.parametrize(("method", "path"), _params(k for k, v in FILE_WRITES.items() if v["gated"]))
async def test_omitted_dry_run_never_touches_disk(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, method: str, path: str
) -> None:
    """C-4: on every dry-run-gated endpoint, omitting dry_run must not write."""
    probe = FILE_WRITES[(method, path)]
    if seed := probe.get("seed"):
        seed(config_dir)
    before = _snapshot(config_dir)

    resp = await client.request(method, probe["url"], **_request_kwargs(probe, auth_headers))
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    # status == "dry_run" proves the request reached the write path — without
    # this, an early 400 would make the no-write assertion pass vacuously.
    assert body["status"] == "dry_run", body

    assert _snapshot(config_dir) == before, f"{method} {path}: request without dry_run modified files on disk"


@pytest.mark.parametrize(("method", "path"), _params(FILE_WRITES.keys()))
async def test_applied_write_backs_up_every_modified_file(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, method: str, path: str
) -> None:
    """C-5: any applied change to a pre-existing file leaves its prior content in .hactl_backups/."""
    probe = FILE_WRITES[(method, path)]
    if seed := probe.get("seed"):
        seed(config_dir)
    before = _snapshot(config_dir)

    url = _probe_url(probe, apply=True)
    resp = await client.request(method, url, **_request_kwargs(probe, auth_headers, apply=True))
    assert resp.status < 400, await resp.text()
    after = _snapshot(config_dir)

    changed = {
        name
        for name, content in before.items()
        if BACKUP_DIRNAME not in Path(name).parts and name in after and after[name] != content
    }
    removed = {name for name in before if BACKUP_DIRNAME not in Path(name).parts and name not in after}
    if restored := probe.get("restores_path"):
        # A restore writes only paths that were absent (C-20 never overwrites), so there is no prior content to
        # back up; what it must keep is the trash's bytes, now at their old place.
        batch = f"{BACKUP_DIRNAME}/{trash.TRASH_DIRNAME}/{_RESTORE_ID}"
        put = {name[len(batch) + 1 :]: content for name, content in before.items() if name.startswith(batch + "/")}
        assert put and all(name == restored or name.startswith(restored + "/") for name in put), put
        assert not changed and not removed, f"{method} {path}: a restore changed {sorted(changed | removed)}"
        assert {name: after.get(name) for name in put} == put, f"{method} {path}: restored bytes differ from the trash"
        return
    if emptied := probe.get("empties_trash"):
        # The one write with no backup (D-12): deleting from the trash is what was asked, and a backup of the
        # trash would be the trash. What it must not do is change anything outside it.
        trash_prefix = f"{BACKUP_DIRNAME}/{trash.TRASH_DIRNAME}/"
        assert not changed and not removed, f"{method} {path}: emptying the trash changed {sorted(changed | removed)}"
        gone = {name for name in before if name not in after}
        assert gone and all(name.startswith(trash_prefix + emptied) for name in gone), (
            f"{method} {path}: the probe removed {sorted(gone)}, not the batch {emptied}"
        )
        return
    assert changed or removed, (
        f"{method} {path}: apply request modified or removed no pre-existing file — probe no longer exercises a write"
    )

    for name in changed:
        rel = Path(name)
        backup_rel_dir = rel.parent / BACKUP_DIRNAME
        candidates = [
            b for b in after if Path(b).parent == backup_rel_dir and Path(b).name.startswith(rel.name + ".bak.")
        ]
        assert any(after[b] == before[name] for b in candidates), (
            f"{method} {path}: modified {name} without a backup of the prior content in {backup_rel_dir}/"
        )
    # A removal's backup is the trash (C-18): the same bytes, at the same relative path, in one batch.
    for name in removed:
        assert any(after.get(f"{batch}/{name}") == before[name] for batch in _trash_batches(after)), (
            f"{method} {path}: removed {name} without its content in {BACKUP_DIRNAME}/{trash.TRASH_DIRNAME}/<id>/"
        )


def _trash_batches(snapshot: dict[str, bytes]) -> set[str]:
    prefix = Path(BACKUP_DIRNAME) / trash.TRASH_DIRNAME
    return {
        str(prefix / Path(name).relative_to(prefix).parts[0]) for name in snapshot if Path(name).is_relative_to(prefix)
    }


# ---------------------------------------------------------------------------
# C-6: validate or roll back, by comparing check_config before and after
# ---------------------------------------------------------------------------

_CLEAN = core_api.ConfigReport(True, (), ())
_WARNED = core_api.ConfigReport(
    True, (), ("Invalid config for 'input_number' at probe.yaml, line 1: required key 'max' not provided",)
)


def _outside_backups(snapshot: dict[str, bytes]) -> dict[str, bytes]:
    return {name: content for name, content in snapshot.items() if BACKUP_DIRNAME not in Path(name).parts}


@pytest.mark.parametrize(("method", "path"), _params(FILE_WRITES.keys()))
async def test_no_write_validates_by_the_verdict_alone(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
) -> None:
    """C-6 (#165): a write that asks ``check_config`` asks before and after, and a warning it adds undoes it.

    Home Assistant answers ``"result": "valid"`` for an integration whose config
    is broken, with the error under ``warnings`` (observed, HA 2026.11.2), so
    the verdict-only ``core_api.check_config`` belongs to the read route
    ``POST /v1/ha/check-config`` and no write may call it. Every write that
    asks for the report gets a clean one first and a warning after: it must
    refuse with 400 and leave every file outside the backups as it found it.
    Which probes reach validation is declared (``check_config``), so a route
    that starts or stops validating says so here.
    """
    probe = FILE_WRITES[(method, path)]
    if seed := probe.get("seed"):
        seed(config_dir)
    reports: list[str] = []

    async def _verdict_only() -> tuple[bool, str]:
        raise AssertionError(f"{method} {path} validated by the verdict alone")

    async def _report() -> core_api.ConfigReport:
        reports.append("check_config")
        return _CLEAN if len(reports) == 1 else _WARNED

    monkeypatch.setattr(core_api, "check_config", _verdict_only)
    monkeypatch.setattr(core_api, "check_config_report", _report)
    before = _outside_backups(_snapshot(config_dir))

    resp = await client.request(
        method, _probe_url(probe, apply=True), **_request_kwargs(probe, auth_headers, apply=True)
    )

    assert bool(reports) == probe.get("check_config", False), (
        f"{method} {path}: asked check_config {len(reports)} time(s); declare `check_config` to match"
    )
    if not reports:
        assert resp.status < 400, await resp.text()
        return
    assert reports == ["check_config", "check_config"], f"{method} {path}: not checked before and after"
    assert resp.status == 400, f"{method} {path} kept a write that added a warning: {await resp.text()}"
    assert _outside_backups(_snapshot(config_dir)) == before, f"{method} {path}: the refused write left changes"


# ---------------------------------------------------------------------------
# C-10: a create proves Home Assistant reads the file first
# ---------------------------------------------------------------------------

CREATES = {key: probe for key, probe in FILE_WRITES.items() if "wiring" in probe}


def test_every_file_write_declares_a_wiring_stance() -> None:
    """Canary: each file-writing route either gets the C-10 sweep or says why not.

    The defect this closes (D46) was not a misunderstood feature — ``helpers.py``
    had carried the include-wiring check for a year while ``template``,
    ``script`` and ``automation`` wrote by convention and reported success for a
    file HA never read. Routes #N..#N+2 forgot a rule route #1 followed, and
    nothing asked them to declare a position. This asks.
    """
    undeclared = {
        key for key, probe in FILE_WRITES.items() if "wiring" not in probe and not probe.get("no_wiring_reason")
    }
    assert not undeclared, (
        f"file-writing endpoints with no wiring stance: {sorted(undeclared)} — a route that creates a new "
        "definition in a conventionally-named file needs 'wiring' (C-10 sweeps it); any other file writer "
        "needs a 'no_wiring_reason' saying why the guard does not apply"
    )
    assert CREATES, "no create routes carry a 'wiring' declaration — did the probe table lose its C-10 coverage?"


def _inline_domain(config_dir: Path, domain: str) -> None:
    """Replace the domain's include with an inline mapping.

    The layout that produced the defect: the domain *is* configured, HA does
    read it, and there is still no file this route can append to. It is invisible
    to a "does configuration.yaml mention the domain?" check, which is exactly
    why the preview must ask the same function the create asks.
    """
    _unwire_domain(config_dir, domain)
    config_path = config_dir / "configuration.yaml"
    with config_path.open("a", encoding="utf-8") as f:
        f.write(f"\n{domain}:\n  probe_inline_entry:\n    name: Inline\n")


def _unwire_domain(config_dir: Path, domain: str) -> None:
    """Delete every ``<domain>:``/``<domain> <label>:`` line from configuration.yaml.

    Leaves the backing YAML file itself in place, so the *only* thing missing is
    the include that makes HA read it — exactly the D46 instance.
    """
    config_path = config_dir / "configuration.yaml"
    key = re.compile(rf"^{re.escape(domain)}(| .+):")
    kept = [line for line in config_path.read_text(encoding="utf-8").splitlines(keepends=True) if not key.match(line)]
    config_path.write_text("".join(kept), encoding="utf-8")


@pytest.mark.parametrize(("method", "path"), _params(CREATES.keys()))
async def test_create_refuses_when_configuration_does_not_include_the_file(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, method: str, path: str
) -> None:
    """C-10: with the domain's include removed, a create must refuse and write nothing.

    Both halves matter. The status proves the caller is told; the byte-for-byte
    disk comparison proves the refusal happened *before* the write, so there is
    no orphaned definition sitting in a file nobody reads.
    """
    probe = CREATES[(method, path)]
    domain = probe["wiring"]["domain"]

    # Precondition: the create works while the domain is wired. Without this the
    # 400 below could come from anywhere and the test would pass vacuously.
    ok = await client.request(method, probe["url"], **_request_kwargs(probe, auth_headers))
    assert ok.status == 201, f"{method} {path}: probe does not create while '{domain}:' is wired: {await ok.text()}"

    _unwire_domain(config_dir, domain)
    before = _snapshot(config_dir)

    resp = await client.request(method, probe["url"], **_request_kwargs(probe, auth_headers))
    assert resp.status == 400, (
        f"{method} {path}: answered {resp.status} with no '{domain}:' key in configuration.yaml — "
        f"Home Assistant never reads that file, so the definition would be written and ignored (D46)"
    )
    body = await resp.json()
    assert domain in body["error"]["message"], f"refusal does not name the missing key: {body}"

    assert _snapshot(config_dir) == before, f"{method} {path}: refused the create but still modified files on disk"


# ---------------------------------------------------------------------------
# C-14: a single-entry write rewrites only that entry's bytes
# ---------------------------------------------------------------------------

SURGICAL = {key: probe for key, probe in FILE_WRITES.items() if "surgical" in probe}


def test_every_file_write_declares_a_formatting_stance() -> None:
    """Canary: each file writer either gets the C-14 sweep or says why not.

    Same shape as the C-10 canary above, and for the same reason. The defect it
    closes (live-fire P1 #4) was not a misunderstood feature: four route families
    each wrote their file back with a whole-document ``yaml.dump``, so one
    confirmed automation write came back having reformatted ~34 unrelated real
    automations. Nothing had ever asked a write route to state which bytes it is
    allowed to change.
    """
    undeclared = {
        key for key, probe in FILE_WRITES.items() if "surgical" not in probe and not probe.get("whole_file_reason")
    }
    assert not undeclared, (
        f"file-writing endpoints with no formatting stance: {sorted(undeclared)} — a route that changes one "
        "entry needs 'surgical' (the file it writes; C-14 sweeps it); a route that rewrites a file by nature "
        "needs a 'whole_file_reason'"
    )
    assert SURGICAL, "no write route claims a surgical write — did the probe table lose its C-14 coverage?"


def _read(path: Path) -> str:
    with open(path, encoding="utf-8", newline="") as stream:
        return stream.read()


def _changed_lines(before: str, after: str) -> set[int]:
    """The ``before`` line numbers a rewrite changed or removed."""
    matcher = difflib.SequenceMatcher(
        None, before.splitlines(keepends=True), after.splitlines(keepends=True), autojunk=False
    )
    return {line for tag, start, end, _s, _e in matcher.get_opcodes() if tag != "equal" for line in range(start, end)}


def _entry_start_lines(text: str) -> list[int]:
    """Line numbers where a top-level entry begins — a ``-`` item or a mapping key.

    Derived here by column rather than by asking :mod:`companion.surgical`: a test
    that computes the boundary with the code under test would agree with it by
    construction, including when both are wrong.
    """
    return [n for n, line in enumerate(text.splitlines()) if line[:1] not in ("", " ", "\t", "#")]


def _whole_file_dump_damage(before: str) -> set[int]:
    """Which lines a whole-document re-serialization would rewrite.

    This is what the write used to do, computed from the same bytes the route was
    given — so the assertion below compares the two writers on identical input
    rather than against a hand-written expectation of what ruamel does.
    """
    yaml = YAML()
    yaml.preserve_quotes = True
    buffer = StringIO()
    yaml.dump(yaml.load(StringIO(before)), buffer)
    return _changed_lines(before, buffer.getvalue())


@pytest.mark.parametrize(("method", "path"), _params(SURGICAL.keys()))
async def test_single_entry_write_leaves_every_other_byte_alone(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, method: str, path: str
) -> None:
    """C-14: one entry changed means one contiguous region of the file changed.

    The check is on **bytes**, not on parsed values, because the defect this
    closes was semantically lossless — a value-level comparison over all 342
    automations found zero differences while ~34 of them had been reformatted.

    The last assertion is the anti-vacuity guard: it re-runs the *old* writer on
    the same input and requires it to have damaged at least one line outside the
    region this write touched. Without it a fixture that happens to already be in
    ruamel's canonical form would let this test pass against either writer.
    """
    probe = SURGICAL[(method, path)]
    if seed := probe.get("seed"):
        seed(config_dir)
    target = config_dir / probe["surgical"]
    before = _read(target)

    url = _probe_url(probe, apply=True)
    resp = await client.request(method, url, **_request_kwargs(probe, auth_headers, apply=True))
    assert resp.status < 400, await resp.text()
    body = await resp.json()
    # `ref replace` reports a fallback per change, since it can touch several files.
    flagged = [body, *body.get("changes", [])]
    assert not any("reformatted" in part for part in flagged), (
        f"{method} {path}: fell back to a whole-file re-serialization on a plain fixture: {body}"
    )

    after = _read(target)
    assert after != before, f"{method} {path}: apply request did not write {probe['surgical']} — probe is stale"

    touched = _changed_lines(before, after)
    intruded = [n for n in _entry_start_lines(before) if touched and min(touched) < n <= max(touched)]
    assert not intruded, (
        f"{method} {path}: the edit to {probe['surgical']} spans lines {min(touched)}..{max(touched)}, which "
        f"reaches into the entries starting at lines {intruded} — a single-entry write must stay inside its own entry"
    )
    assert _whole_file_dump_damage(before) - touched, (
        f"{method} {path}: a whole-file dump of {probe['surgical']} would not have touched anything outside the "
        "edited region either, so this case cannot tell the two writers apart — give the fixture a construct a "
        "re-serialization changes (an unwrapped long line, non-default indentation)"
    )


@pytest.mark.parametrize(("method", "path"), _params(CREATES.keys()))
async def test_wiring_probe_agrees_with_the_create_it_predicts(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, method: str, path: str
) -> None:
    """C-10, asked in advance: the probe's verdict is the create's verdict, on every layout.

    hactl's H-2 says a preview fails exactly where the confirmed run would. It
    could not: the layout check lived inside the create, so `helper create`'s
    dry run printed "would create" for all eight domains on an instance where
    all eight `--confirm` runs were a deterministic 400 (`input_boolean:` inline
    in configuration.yaml). A client can only keep that promise if it can ask
    the question, so `GET /v1/config/wiring` answers it — and this asserts the
    two answers are *equal*, over every create route in the probe table and
    every layout, rather than pinning two hand-written expectations that could
    drift apart one release later.

    The reason is compared verbatim: a preview that fails for the same input but
    explains it differently sends the operator somewhere else than the confirmed
    run would have.
    """
    probe = CREATES[(method, path)]
    domain = probe["wiring"]["domain"]
    kwargs = _request_kwargs(probe, auth_headers)

    for layout, apply_layout in (
        ("wired", lambda: None),
        ("inline", lambda: _inline_domain(config_dir, domain)),
        ("absent", lambda: _unwire_domain(config_dir, domain)),
    ):
        apply_layout()

        answer = await client.get(f"/v1/config/wiring?domain={domain}", headers=auth_headers)
        assert answer.status == 200, f"[{layout}] probe failed: {await answer.text()}"
        verdict = await answer.json()

        create = await client.request(method, probe["url"], **kwargs)
        created = create.status == 201

        assert verdict["wired"] == created, (
            f"{method} {path} [{layout}]: probe said wired={verdict['wired']} but the create answered "
            f"{create.status} — a preview built on this probe would lie in exactly that direction"
        )
        if not created:
            assert verdict["reason"] == (await create.json())["error"]["message"], (
                f"{method} {path} [{layout}]: probe and create refuse for the same reason but say it differently"
            )
        else:
            assert verdict["file"], f"{method} {path} [{layout}]: wired verdict names no file"


# ---------------------------------------------------------------------------
# C-19: a search widened past the config graph never widens the write
# ---------------------------------------------------------------------------


def _declared_sources() -> dict[tuple[str, str], tuple[str, object]]:
    """Every route declaring ``sources``: where (``query`` or ``body``) and its spec default."""
    found: dict[tuple[str, str], tuple[str, object]] = {}
    for (method, path), meta in ENDPOINT_META.items():
        for param in meta.get("parameters", []):  # type: ignore[union-attr]
            if param["name"] == "sources":
                found[(method, path)] = ("query", param["schema"].get("default"))
        body = meta.get("requestBody")
        if isinstance(body, dict):
            for content in body.get("content", {}).values():
                props = content.get("schema", {}).get("properties", {})
                if "sources" in props:
                    found[(method, path)] = ("body", props["sources"].get("default"))
    return found


SOURCES_ROUTES = _declared_sources()
#: A request to each declaring read route that reaches its search.
_SOURCES_READ_PROBES: dict[tuple[str, str], str] = {
    ("GET", "/v1/ref/grep"): "/v1/ref/grep?term=sensor.gone",
    ("GET", "/v1/ref/scan"): "/v1/ref/scan?target=sensor.gone",
    ("GET", "/v1/ref/entities"): "/v1/ref/entities",
}


def test_every_sources_route_is_swept() -> None:
    """Canary: a route that learns ``sources`` joins the sweeps below, or the suite says so."""
    assert SOURCES_ROUTES, "no route declares `sources` — did the spec change shape?"
    writers = {key for key in SOURCES_ROUTES if key in FILE_WRITES}
    readers = SOURCES_ROUTES.keys() - writers
    assert readers == _SOURCES_READ_PROBES.keys(), (
        f"read routes declaring `sources` {sorted(readers)} != probed {sorted(_SOURCES_READ_PROBES)}"
    )
    unprobed = sorted(key for key in writers if "widened" not in FILE_WRITES[key])
    assert not unprobed, f"file writers declaring `sources` need a 'widened' probe (C-19): {unprobed}"
    for key, (_where, default) in SOURCES_ROUTES.items():
        assert default == "config", f"{key}: `sources` must default to config, the pre-#199 search; got {default!r}"


def _sources_request(
    key: tuple[str, str], value: str | None, auth_headers: dict[str, str]
) -> tuple[str, dict[str, Any]]:
    where, _default = SOURCES_ROUTES[key]
    if key in FILE_WRITES:
        widened = FILE_WRITES[key]["widened"]
        body = {k: v for k, v in widened["json"].items() if k != "sources"} | {"dry_run": True}
        if value is not None:
            body["sources"] = value
        return widened["url"], {"headers": auth_headers, "json": body}
    url = _SOURCES_READ_PROBES[key]
    if value is not None:
        url += ("&" if "?" in url else "?") + f"sources={value}"
    assert where == "query"
    return url, {"headers": auth_headers}


@pytest.mark.parametrize(("method", "path"), _params(SOURCES_ROUTES.keys()))
async def test_omitted_sources_answers_as_before_the_parameter(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, method: str, path: str
) -> None:
    """With hits seeded in every source, omitting ``sources`` sees none of the new ones and names none of the fields.

    hactl's policy verdicts are computed from the default answer (decided
    2026-11-26), so the default may never move.
    """
    seed_ref_sources(config_dir)
    url, kwargs = _sources_request((method, path), None, auth_headers)

    resp = await client.request(method, url, **kwargs)
    assert resp.status == 200, await resp.text()
    body = await resp.json()

    assert "searched" not in body and "unwritable" not in body, body
    rows = body.get("hits", body.get("changes", body.get("entities", [])))
    assert rows, f"{method} {path}: the probe found nothing, so this case proves nothing"
    for row in rows:
        assert row["location"] == "configuration.yaml" and "source" not in row, row


@pytest.mark.parametrize("value", ["", "config,", "esphom", "config,dashboards"])
@pytest.mark.parametrize(("method", "path"), _params(SOURCES_ROUTES.keys()))
async def test_an_unknown_source_is_refused(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, method: str, path: str, value: str
) -> None:
    """Never a quiet config-only answer to a source the caller believes was searched."""
    url, kwargs = _sources_request((method, path), value, auth_headers)
    resp = await client.request(method, url, **kwargs)
    assert resp.status == 400, f"{method} {path} sources={value!r}: {resp.status} {await resp.text()}"


def _search_only_files(root: Path) -> dict[str, bytes]:
    snap = _snapshot(root)
    return {k: v for k, v in snap.items() if k.startswith((f"{ESPHOME_DIR}/", ".storage/"))}


@pytest.mark.parametrize(("method", "path"), _params(k for k in SOURCES_ROUTES if k in FILE_WRITES))
async def test_a_widened_write_writes_only_config_and_reports_the_rest(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, method: str, path: str
) -> None:
    """C-19: applied with every source, the write changes config files only; the other hits come back unwritable."""
    seed_ref_sources(config_dir)
    probe = FILE_WRITES[(method, path)]["widened"]
    before = _search_only_files(config_dir)
    assert before, "the seed holds no esphome/ or .storage/ files, so this case proves nothing"
    config_before = (config_dir / "configuration.yaml").read_bytes()

    resp = await client.request(method, probe["url"], headers=auth_headers, json=probe["json"])
    assert resp.status == 200, await resp.text()
    body = await resp.json()

    assert _search_only_files(config_dir) == before, f"{method} {path}: a search-only source was written"
    assert (config_dir / "configuration.yaml").read_bytes() != config_before, "the config half did not apply"
    reported = {row["source"] for row in body.get("unwritable", [])}
    assert reported == set(SEARCH_ONLY_SOURCES), (
        f"{method} {path}: every search-only source held a hit; unwritable named {sorted(reported)}"
    )


# ---------------------------------------------------------------------------
# C-18: a delete moves, never unlinks
# ---------------------------------------------------------------------------

REMOVALS = {key: probe for key, probe in FILE_WRITES.items() if "removes_path" in probe}


def test_every_delete_declares_what_it_removes() -> None:
    """Canary: a DELETE either moves a path (C-18 sweeps it) or edits one entry in a file that stays.

    An entry delete (`DELETE /v1/config/automation`) rewrites a file that stays
    where it is, so C-14 bounds the bytes it changes and C-5 keeps the old ones.
    A path delete has no file left to back up in place; only the trash can hold
    what it took, and only a move puts it there.
    """
    deletes = {key for key in ENDPOINT_META if key[0] == "DELETE"}
    undeclared = {key for key in deletes if key not in REMOVALS and "surgical" not in FILE_WRITES.get(key, {})}
    assert not undeclared, (
        f"DELETE routes with no removal stance: {sorted(undeclared)} — a route that removes a file or directory "
        "needs 'removes_path' (the path its probe removes; C-18 sweeps it); a route that removes one entry from a "
        "file needs 'surgical'"
    )
    assert REMOVALS, "no route declares 'removes_path' — did the probe table lose its C-18 coverage?"


_UNLINKERS = (
    (os, "unlink"),
    (os, "remove"),
    (os, "rmdir"),
    (os, "removedirs"),
    (shutil, "rmtree"),
    (Path, "unlink"),
    (Path, "rmdir"),
)
_COPIERS = ((shutil, "copy"), (shutil, "copy2"), (shutil, "copyfile"), (shutil, "copytree"), (shutil, "move"))


def _record(monkeypatch: pytest.MonkeyPatch, targets: Any, calls: list[tuple[str, str]], *, run: bool) -> None:
    for owner, name in targets:
        real = getattr(owner, name)

        def _wrapped(*args: Any, _real: Any = real, _name: str = name, **kwargs: Any) -> Any:
            calls.append((_name, str(args[0])))
            return _real(*args, **kwargs) if run else None

        monkeypatch.setattr(owner, name, _wrapped)


def _in_trash(config_dir: Path, path: str) -> bool:
    return Path(path).is_relative_to(config_dir.resolve() / BACKUP_DIRNAME / trash.TRASH_DIRNAME)


@pytest.mark.parametrize(("method", "path"), _params(FILE_WRITES.keys()))
async def test_an_applied_write_never_unlinks_what_it_did_not_create(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
) -> None:
    """C-18 over every writer: what was on disk before is on disk after, in place or in the trash.

    Two halves. The disk half: every pre-existing file outside ``.hactl_backups``
    either still exists or sits, byte-identical, in one trash batch. The call
    half: no unlink-family call touches a path outside ``.hactl_backups`` (C-5's
    rotation prunes its own old backups there), and inside the trash the only
    removal is ``rmdir`` (which cannot take a non-empty directory) — except on
    the one route that empties the trash (D-12, ``empties_trash``), whose every
    removal must lie inside the trash and nowhere else.
    """
    probe = FILE_WRITES[(method, path)]
    if seed := probe.get("seed"):
        seed(config_dir)
    before = _snapshot(config_dir)
    calls: list[tuple[str, str]] = []
    _record(monkeypatch, _UNLINKERS, calls, run=True)

    url = _probe_url(probe, apply=True)
    resp = await client.request(method, url, **_request_kwargs(probe, auth_headers, apply=True))
    assert resp.status < 400, await resp.text()
    monkeypatch.undo()
    after = _snapshot(config_dir)

    for name, content in before.items():
        if BACKUP_DIRNAME in Path(name).parts or after.get(name) is not None:
            continue
        assert any(after.get(f"{batch}/{name}") == content for batch in _trash_batches(after)), (
            f"{method} {path}: {name} vanished without its bytes in the trash"
        )
    emptied = probe.get("empties_trash")
    for name, target in calls:
        if emptied:
            # D-12: the one route that deletes, and nowhere but the trash (not even a backup rotation).
            assert _in_trash(config_dir, target), f"{method} {path}: {name}({target}) outside the trash"
            assert name in {"unlink", "rmdir"}, f"{method} {path}: {name}({target}) is not an lstat-guided removal"
        elif _in_trash(config_dir, target):
            assert name == "rmdir", f"{method} {path}: {name}({target}) removed something from the trash"
        else:
            assert BACKUP_DIRNAME in Path(target).parts, f"{method} {path}: {name}({target}) outside the backups"
    if emptied:
        batch = config_dir / BACKUP_DIRNAME / trash.TRASH_DIRNAME / emptied
        assert calls, f"{method} {path}: the probe deleted nothing"
        assert not os.path.lexists(batch), f"{method} {path}: the probe no longer empties {emptied}"
        assert not os.path.lexists(str(batch) + trash.MANIFEST_SUFFIX), f"{method} {path}: the manifest was left"

    if restored := probe.get("restores_path"):
        batch = f"{BACKUP_DIRNAME}/{trash.TRASH_DIRNAME}/{_RESTORE_ID}"
        put = {name[len(batch) + 1 :]: content for name, content in before.items() if name.startswith(batch + "/")}
        assert put, f"{method} {path}: the probe's batch holds nothing"
        assert {name: after.get(name) for name in put} == put, f"{method} {path}: the restore lost or changed bytes"
        assert not (config_dir / batch).exists(), f"{method} {path}: the empty batch scaffolding was left"
        record = config_dir / (batch + trash.RESTORED_SUFFIX)
        assert json.loads(record.read_text(encoding="utf-8"))["path"] == restored, "the manifest must be kept"
    if removed := probe.get("removes_path"):
        assert not (config_dir / removed).exists(), f"{method} {path}: the probe no longer removes {removed}"
        body = await resp.json()
        manifest = config_dir / (body["trash"] + trash.MANIFEST_SUFFIX)
        rows = {row["path"]: row for row in json.loads(manifest.read_text(encoding="utf-8"))["entries"]}
        moved = {name for name in before if name == removed or name.startswith(removed + "/")}
        assert set(rows) == moved, f"{method} {path}: the manifest lists {sorted(rows)}, the move took {sorted(moved)}"


RESTORES = {key: probe for key, probe in FILE_WRITES.items() if "restores_path" in probe}
RENAMERS = {**REMOVALS, **RESTORES}


def test_a_restore_is_swept() -> None:
    """Canary: the way back out of the trash keeps its C-18/C-20 coverage."""
    assert RESTORES, "no route declares 'restores_path' — did the probe table lose its C-20 coverage?"


@pytest.mark.parametrize(("method", "path"), _params(RENAMERS.keys()))
@pytest.mark.parametrize("code", [errno.EXDEV, errno.EBUSY])
async def test_a_refused_rename_moves_nothing_and_copies_nothing(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    code: int,
) -> None:
    """C-18, C-20: a rename the filesystem refuses is a 409 with the disk as it was — never copy-then-delete."""
    probe = RENAMERS[(method, path)]
    if seed := probe.get("seed"):
        seed(config_dir)
    before = _snapshot(config_dir)
    copies: list[tuple[str, str]] = []
    _record(monkeypatch, _COPIERS, copies, run=False)

    def _refuse(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        raise OSError(code, os.strerror(code), str(src))

    monkeypatch.setattr(os, "rename", _refuse)
    monkeypatch.setattr(os, "replace", _refuse)

    url = _probe_url(probe, apply=True)
    resp = await client.request(method, url, **_request_kwargs(probe, auth_headers, apply=True))
    text = await resp.text()
    monkeypatch.undo()
    assert resp.status == 409, text
    assert errno.errorcode[code] in text, text
    assert copies == [], f"{method} {path}: fell back to copying: {copies}"
    assert _snapshot(config_dir) == before, f"{method} {path}: a refused rename changed the disk"


# ---------------------------------------------------------------------------
# C-22: a write lands whole, one at a time, and its undo never erases another write
# ---------------------------------------------------------------------------


def test_the_write_lock_covers_exactly_the_file_writes() -> None:
    """D-18: the lock's set is derived from the route table, and it is this table's FILE_WRITES, no more, no less.

    The derivation (every mutating route but ``SERVICE_ROUTES``) locks a new
    route by default; this pins that the two hand-kept sets agree, so a route
    moved between the buckets here moves in ``writelock`` too.
    """
    derived = {key for key in ENDPOINT_META if writelock.writes_files(*key)}
    assert derived == FILE_WRITES.keys(), (
        f"write-locked routes {sorted(derived)} != FILE_WRITES {sorted(FILE_WRITES)}; "
        "move the route between writelock.SERVICE_ROUTES and this table's buckets together"
    )
    assert SERVICE_ENDPOINTS.keys() == writelock.SERVICE_ROUTES


def _lock_probes() -> list[Any]:
    """Every FILE_WRITES route applied, and every gated one as its dry run too (D-18: dry runs queue as well)."""
    cases = [pytest.param(method, path, True, id=f"{method} {path} apply") for method, path in sorted(FILE_WRITES)]
    cases += [
        pytest.param(method, path, False, id=f"{method} {path} dry run")
        for method, path in sorted(k for k, v in FILE_WRITES.items() if v["gated"])
    ]
    return cases


@pytest.mark.parametrize(("method", "path", "apply"), _lock_probes())
async def test_every_file_write_waits_for_the_write_lock(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, method: str, path: str, apply: bool
) -> None:
    """C-22, D-18: while another write holds the lock, a write does nothing; when it is released, it completes."""
    probe = FILE_WRITES[(method, path)]
    if seed := probe.get("seed"):
        seed(config_dir)
    before = _snapshot(config_dir)
    lock = client.app[writelock.WRITE_LOCK]

    await lock.acquire()
    try:
        request = asyncio.create_task(
            client.request(method, _probe_url(probe, apply=apply), **_request_kwargs(probe, auth_headers, apply=apply))
        )
        await asyncio.sleep(0.2)
        assert not request.done(), f"{method} {path} answered while another write held the lock"
        assert _snapshot(config_dir) == before, f"{method} {path} touched the disk while another write held the lock"
    finally:
        lock.release()
    resp = await request
    assert resp.status < 400, await resp.text()


@pytest.mark.parametrize(("method", "path"), _params(k for k in ENDPOINT_META if k[0] == "GET"))
async def test_reads_never_wait_for_the_write_lock(
    client: TestClient, auth_headers: dict[str, str], method: str, path: str
) -> None:
    """C-22: a read answers while a write holds the lock (whatever it answers, it does not queue)."""
    lock = client.app[writelock.WRITE_LOCK]
    await lock.acquire()
    try:
        async with asyncio.timeout(5):
            resp = await client.request(method, _url(path), headers=auth_headers)
            await resp.read()
    finally:
        lock.release()


def _fresh_config_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A second config directory with the standard fixtures, as ``conftest.config_dir`` builds one."""
    root = tmp_path_factory.mktemp("alone")
    for src in FIXTURES_DIR.iterdir():
        if src.is_file() and src.suffix in (".yaml", ".yml"):
            shutil.copy2(src, root / src.name)
        elif src.is_dir():
            shutil.copytree(src, root / src.name)
    return root


@pytest.mark.parametrize(("method", "path"), _params(FILE_WRITES.keys()))
async def test_a_rolled_back_write_never_erases_a_write_queued_behind_it(
    client: TestClient,
    aiohttp_client: Any,
    tmp_path_factory: pytest.TempPathFactory,
    auth_headers: dict[str, str],
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
) -> None:
    """C-22 (#187): a write that arrives during another write's validation is not erased by its rollback.

    Writer A puts the file this route writes (``configuration.yaml`` for the
    routes that move paths) and blocks in its ``check_config`` after the write.
    Writer B, this route, arrives in that window. A's check then finds a new
    warning and A rolls back. The disk must end exactly as B alone leaves a
    fresh copy of the fixtures: B ran after A's rollback, not before it.
    Without the lock, B wrote inside A's window and A's whole-file restore
    erased it while B had been answered success.
    """
    probe = FILE_WRITES[(method, path)]
    if seed := probe.get("seed"):
        seed(config_dir)

    # The reference: B alone, on a second copy of the same fixtures.
    alone_dir = _fresh_config_dir(tmp_path_factory)
    if seed:
        seed(alone_dir)
    alone = await aiohttp_client(create_app(config_base_path=str(alone_dir)))
    ref = await alone.request(method, _probe_url(probe, apply=True), **_request_kwargs(probe, auth_headers, apply=True))
    assert ref.status < 400, await ref.text()
    expected = _outside_backups(_snapshot(alone_dir))

    calls: list[int] = []
    validating = asyncio.Event()
    release = asyncio.Event()

    async def _report() -> core_api.ConfigReport:
        calls.append(1)
        if len(calls) == 2:  # A, after its write
            validating.set()
            await release.wait()
            return _WARNED
        return _CLEAN

    monkeypatch.setattr(core_api, "check_config_report", _report)
    shared = probe.get("surgical", "configuration.yaml")
    original = (config_dir / shared).read_text(encoding="utf-8")
    a = asyncio.create_task(
        client.put(
            f"/v1/config/file?path={shared}&dry_run=false",
            headers={**auth_headers, "Content-Type": _TEXT},
            data=original + "\n# written by A\n",
        )
    )
    async with asyncio.timeout(5):
        await validating.wait()
    b = asyncio.create_task(
        client.request(method, _probe_url(probe, apply=True), **_request_kwargs(probe, auth_headers, apply=True))
    )
    await asyncio.sleep(0.2)
    assert not b.done(), f"{method} {path} ran inside another write's validation window"
    release.set()

    a_resp = await a
    assert a_resp.status == 400, await a_resp.text()
    b_resp = await b
    assert b_resp.status < 400, await b_resp.text()
    assert _outside_backups(_snapshot(config_dir)) == expected, (
        f"{method} {path}: the disk differs from what this write alone leaves; A's rollback erased part of it"
    )


@pytest.mark.parametrize("stage", ["write", "backup"])
@pytest.mark.parametrize(("method", "path"), _params(FILE_WRITES.keys()))
async def test_a_failed_write_leaves_every_file_intact(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    stage: str,
) -> None:
    """C-22: ENOSPC halfway through a write leaves every file as it was, and the answer is a JSON error.

    ``write`` fails the first write that is not a rotation backup (the file
    itself, or a removal's manifest); ``backup`` fails the C-5 backup before
    it. The failure writes half the bytes into the temp file first, as a full
    disk does. Routes that write no bytes at that stage (a restore and the
    trash empty only rename and delete; a removal keeps no rotation backup)
    must not reach the injection and must succeed.
    """
    probe = FILE_WRITES[(method, path)]
    if seed := probe.get("seed"):
        seed(config_dir)
    before = _outside_backups(_snapshot(config_dir))
    fired: list[Path] = []
    real_write = atomicio.atomic_write
    real_write_all = atomicio._write_all
    failing = False

    def _enospc(fd: int, data: bytes) -> None:
        if not failing:
            real_write_all(fd, data)
            return
        os.write(fd, data[: len(data) // 2])
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def _write(target: Path, data: str | bytes, **kwargs: Any) -> str:
        nonlocal failing
        is_backup = ".bak." in target.name and target.parent.name == BACKUP_DIRNAME
        failing = not fired and is_backup == (stage == "backup")
        if failing:
            fired.append(target)
        try:
            return real_write(target, data, **kwargs)
        finally:
            failing = False

    monkeypatch.setattr(atomicio, "atomic_write", _write)
    monkeypatch.setattr(atomicio, "_write_all", _enospc)

    resp = await client.request(
        method, _probe_url(probe, apply=True), **_request_kwargs(probe, auth_headers, apply=True)
    )
    text = await resp.text()
    writes_no_bytes = "restores_path" in probe or "empties_trash" in probe
    keeps_no_backup = writes_no_bytes or "removes_path" in probe
    if writes_no_bytes or (stage == "backup" and keeps_no_backup):
        assert not fired, f"{method} {path} wrote {fired} at the {stage} stage; declare it a writer here"
        assert resp.status < 400, text
        return
    assert fired, f"{method} {path}: the probe never reached its {stage} write"
    assert resp.status >= 500, f"{method} {path} answered {resp.status} after a failed write: {text}"
    assert resp.content_type == "application/json", f"{method} {path}: not a JSON envelope: {text}"
    assert "ENOSPC" in (await resp.json())["error"]["message"], text
    after = _outside_backups(_snapshot(config_dir))
    assert after == before, (
        f"{method} {path}: a failed write changed {sorted(set(after.items()) ^ set(before.items()))}"
    )
    strays = [p for p in config_dir.rglob(f"*{atomicio.TEMP_SUFFIX}")]
    assert not strays, f"{method} {path}: left temp files {strays}"
