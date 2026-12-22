"""C-8 over the whole route table: every error is a JSON envelope, and a broken config is a 422 (D-23).

The envelope used to be applied to ``HTTPException`` only. Anything else a
handler let escape became aiohttp's own ``500 text/plain``, and D-13's 422 for
a file that is not valid YAML existed on ``GET /v1/config/file`` alone: a
malformed ``automations.yaml`` made ``GET /v1/config/automations`` a bare 500,
which hactl retries three times for a file that does not parse differently the
second time (hactl-companion #188).

The sweep reuses the C-12 conformance probes (``RESPONSE_PROBES``, proven to
cover every route in ``ENDPOINT_META``), so a new route is swept the moment it
gets its probe. Each probe runs against a config whose every YAML file is then
broken one of four ways:

* **malformed** — not YAML at all;
* **wrong shape** — valid YAML whose top level is a scalar, the wrong type for
  every file the companion reads (a list or a mapping);
* **bad value** — a value its own tag refuses (``!!int hunter2``);
* **not UTF-8** — text in another encoding.

Whatever a route answers, it is JSON; an error is the envelope; nothing is a
5xx. The fixed-file entry routes (automations, scripts, templates, helpers),
which read one file of a known shape, must answer exactly 422.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient

from companion.backups import BACKUP_DIRNAME
from companion.openapi import ENDPOINT_META
from companion.server import create_app
from tests.conftest import TEST_TOKEN
from tests.test_spec_conformance import RESPONSE_PROBES, Probe

MALFORMED = "broken: [unclosed\n"
WRONG_SHAPE = "just a scalar\n"
# YAML that parses, with a value its own tag refuses: Python's ValueError, which quotes the value.
BAD_VALUE = "broken: !!int hunter2\n"
# Not UTF-8 text (a file saved as Latin-1).
NOT_UTF8 = b"broken: caf\xe9\n"

#: The routes that read one file of a fixed top-level shape (automations.yaml a
#: list, scripts.yaml a mapping, ...). Derived from the table, not hand-listed.
_ENTRY_PREFIXES = ("/v1/config/automation", "/v1/config/script", "/v1/config/template", "/v1/config/helper")
ENTRY_ROUTES = {key for key in ENDPOINT_META if key[1].startswith(_ENTRY_PREFIXES)}


#: The fixed-shape files those routes read in the standard fixture.
ENTRY_FILES = ("automations.yaml", "scripts.yaml", "template.yaml", "input_boolean.yaml")


def _break_yaml_files(config_dir: Path, content: str | bytes, only: tuple[str, ...] | None = None) -> None:
    """Overwrite every YAML file the companion could read, or only those named (backups and trash are not config)."""
    for path in config_dir.rglob("*"):
        if BACKUP_DIRNAME in path.relative_to(config_dir).parts or path.is_symlink():
            continue
        if only is not None and path.relative_to(config_dir).as_posix() not in only:
            continue
        if path.is_file() and path.suffix in (".yaml", ".yml"):
            path.write_bytes(content if isinstance(content, bytes) else content.encode())


def _request_kwargs(probe: Probe) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {TEST_TOKEN}"}
    kwargs: dict[str, Any] = {"headers": headers}
    if probe.data is not None:
        kwargs["data"] = probe.data
        headers["Content-Type"] = "text/plain"
    if probe.json_body is not None:
        kwargs["json"] = probe.json_body
    return kwargs


def _cases() -> list[Any]:
    return [
        pytest.param(method, path, i, id=f"{method} {path} [{probe.label or i}]")
        for (method, path), probes in sorted(RESPONSE_PROBES.items(), key=lambda kv: kv[0][::-1])
        for i, probe in enumerate(probes)
    ]


async def _drive(
    client: TestClient,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    index: int,
    content: str | bytes,
    only: tuple[str, ...] | None = None,
) -> tuple[int, Any, str]:
    probe = RESPONSE_PROBES[(method, path)][index]
    teardown: Callable[[], None] | None = None
    if probe.setup is not None:
        teardown = probe.setup(config_dir, monkeypatch)
    try:
        _break_yaml_files(config_dir, content, only)
        resp = await client.request(method, probe.url, **_request_kwargs(probe))
        text = await resp.text()
        assert resp.content_type == "application/json", (
            f"{method} {path}: {resp.status} answered {resp.content_type}, not JSON (C-8): {text[:200]}"
        )
        return resp.status, await resp.json(), text
    finally:
        if teardown is not None:
            teardown()


def _assert_envelope(method: str, path: str, status: int, body: Any) -> None:
    if status < 400:
        return
    assert isinstance(body, dict) and set(body) == {"error"}, f"{method} {path}: {status} body is not the envelope"
    assert body["error"]["code"] == status
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]


@pytest.mark.parametrize(("method", "path", "index"), _cases())
async def test_a_malformed_config_never_answers_5xx_or_non_json(
    client: TestClient,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    index: int,
) -> None:
    status, body, text = await _drive(client, config_dir, monkeypatch, method, path, index, MALFORMED)
    _assert_envelope(method, path, status, body)
    assert status < 500, f"{method} {path}: a malformed config answered {status}: {text[:300]}"


@pytest.mark.parametrize("content", [BAD_VALUE, NOT_UTF8], ids=["bad-value", "not-utf8"])
@pytest.mark.parametrize(("method", "path", "index"), _cases())
async def test_an_unreadable_value_never_answers_5xx_or_quotes_it(
    client: TestClient,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    index: int,
    content: str | bytes,
) -> None:
    status, body, text = await _drive(client, config_dir, monkeypatch, method, path, index, content)
    _assert_envelope(method, path, status, body)
    assert status < 500, f"{method} {path}: an unreadable value answered {status}: {text[:300]}"
    if status >= 400:
        assert "hunter2" not in text and str(config_dir) not in text, text[:300]


@pytest.mark.parametrize(("method", "path", "index"), _cases())
async def test_a_wrong_shape_config_never_answers_5xx_or_non_json(
    client: TestClient,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    index: int,
) -> None:
    status, body, text = await _drive(client, config_dir, monkeypatch, method, path, index, WRONG_SHAPE)
    _assert_envelope(method, path, status, body)
    assert status < 500, f"{method} {path}: a wrong-shape config answered {status}: {text[:300]}"


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(MALFORMED, id="malformed"),
        pytest.param(WRONG_SHAPE, id="shape"),
        pytest.param(BAD_VALUE, id="bad-value"),
        pytest.param(NOT_UTF8, id="not-utf8"),
    ],
)
@pytest.mark.parametrize(
    ("method", "path"), [pytest.param(m, p, id=f"{m} {p}") for m, p in sorted(ENTRY_ROUTES, key=lambda k: k[::-1])]
)
async def test_an_entry_route_answers_422_for_its_own_broken_file(
    client: TestClient,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    content: str | bytes,
) -> None:
    """Every fixed-file entry route: its own file broken (configuration.yaml intact) is a 422, never a 5xx.

    A probe that never reads one of the broken files (a helper kept inline in
    configuration.yaml, one created in HA's UI) may still succeed; at least one
    probe per route must reach the file, or the assertion would be vacuous.
    """
    statuses = []
    for index in range(len(RESPONSE_PROBES[(method, path)])):
        status, body, text = await _drive(client, config_dir, monkeypatch, method, path, index, content, ENTRY_FILES)
        _assert_envelope(method, path, status, body)
        assert status < 400 or status == 422, f"{method} {path} [{index}]: answered {status}, not 422: {text[:300]}"
        statuses.append(status)
    assert 422 in statuses, f"{method} {path}: no probe reached a broken file ({statuses})"


@pytest.mark.parametrize(
    ("url", "file", "shape"),
    [
        ("/v1/config/automations", "automations.yaml", "list"),
        ("/v1/config/scripts", "scripts.yaml", "mapping"),
        ("/v1/config/templates", "template.yaml", "list"),
        ("/v1/config/helper?id=guest_mode", "input_boolean.yaml", "mapping"),
    ],
)
async def test_a_fixed_shape_file_of_the_wrong_type_is_422_naming_it(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, url: str, file: str, shape: str
) -> None:
    (config_dir / file).write_text(WRONG_SHAPE, encoding="utf-8")
    resp = await client.get(url, headers=auth_headers)
    assert resp.status == 422, await resp.text()
    assert (await resp.json())["error"]["message"] == f"{file} must be a top-level {shape}"


@pytest.mark.parametrize(
    ("url", "file"),
    [
        ("/v1/config/automations", "automations.yaml"),
        ("/v1/config/scripts", "scripts.yaml"),
        ("/v1/config/template?id=tpl_energie_zaehler", "template.yaml"),
        ("/v1/config/helpers", "input_boolean.yaml"),
        ("/v1/config/block?path=automations.yaml&id=x", "automations.yaml"),
    ],
)
async def test_a_malformed_file_is_422_naming_it_and_where(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, url: str, file: str
) -> None:
    """D-23: the message names the file and the position, and never quotes the source line."""
    (config_dir / file).write_text("ok: 1\nsecret_line: [hunter2\n", encoding="utf-8")
    resp = await client.get(url, headers=auth_headers)
    assert resp.status == 422, await resp.text()
    message = (await resp.json())["error"]["message"]
    assert message.startswith(f"{file}: "), message
    assert "line " in message and "column " in message, message
    assert "hunter2" not in message, message


@pytest.mark.parametrize(
    ("text", "status", "message"),
    [
        (b"x: !!int hunter2\n", 422, "t.yaml: not a valid int (line 1, column 4)"),
        (b"x: !!bool hunter2\n", 422, "t.yaml: not a valid bool (line 1, column 4)"),
        (b"ok: 1\nx: 2026-13-45\n", 422, "t.yaml: not a valid timestamp (line 2, column 4)"),
        (b"x: caf\xe9\n", 422, "t.yaml: not UTF-8 text (byte 6 cannot be decoded)"),
        (b"x: !include bad.yaml\n", 422, "bad.yaml: not a valid int (line 1, column 4)"),
        (b"x: !include gone.yaml\n", 404, "Included file not found: gone.yaml"),
        (b"x: !include ../../etc/passwd\n", 403, "Path traversal not allowed: ../../etc/passwd"),
        (b"x: !include /etc/passwd\n", 403, "Path traversal not allowed: /etc/passwd"),
        (b"x: !include secrets.yaml\n", 403, "Access to secrets.yaml is denied"),
    ],
)
async def test_the_resolved_read_names_the_file_and_nothing_of_the_server(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, text: bytes, status: int, message: str
) -> None:
    """D-32: no server path, no quoted value, and a broken file is 422, not 403."""
    (config_dir / "t.yaml").write_bytes(text)
    (config_dir / "bad.yaml").write_text("x: !!int hunter2\n", encoding="utf-8")
    resp = await client.get("/v1/config/file?path=t.yaml&resolve=true", headers=auth_headers)
    assert (resp.status, (await resp.json())["error"]["message"]) == (status, message)


async def test_a_file_the_system_refuses_is_403_without_its_path(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (config_dir / "t.yaml").write_text("x: 1\n", encoding="utf-8")

    def refuse(self: Path, *_args: Any, **_kwargs: Any) -> str:
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "read_text", refuse)
    resp = await client.get("/v1/config/file?path=t.yaml&resolve=true", headers=auth_headers)
    assert resp.status == 403
    assert (await resp.json())["error"]["message"] == "t.yaml cannot be read: permission denied"


async def test_a_bad_value_in_the_request_body_is_a_400(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await client.post("/v1/config/script?id=x", data="sequence: !!int abc\n", headers=auth_headers)
    assert resp.status == 400, await resp.text()


async def test_ref_scan_steps_over_a_file_with_a_bad_value_and_says_so(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "configuration.yaml").write_text("a: !include bad.yaml\nb: light.kitchen\n", encoding="utf-8")
    (config_dir / "bad.yaml").write_text("x: !!int light.kitchen\n", encoding="utf-8")
    resp = await client.get("/v1/ref/scan?target=light.kitchen", headers=auth_headers)
    body = await resp.json()
    assert resp.status == 200, body
    assert [(s["location"], s["reason"]) for s in body["skipped"]] == [("bad.yaml", "unparseable")]


async def test_an_unhandled_exception_is_a_500_envelope_naming_only_its_class(
    aiohttp_client: Any, config_dir: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-23: the class, never the text (it can carry a path, a token or a config line); the traceback is logged."""

    async def boom(_request: web.Request) -> web.Response:
        raise RuntimeError("token=hunter2 at /config/secrets.yaml")

    monkeypatch.setenv("SUPERVISOR_TOKEN", TEST_TOKEN)
    app = create_app(config_base_path=str(config_dir))
    app.router.add_get("/v1/boom", boom)
    client = await aiohttp_client(app)

    resp = await client.get("/v1/boom", headers={"Authorization": f"Bearer {TEST_TOKEN}"})

    assert resp.status == 500
    assert resp.content_type == "application/json"
    body = await resp.json()
    assert body == {
        "error": {"code": 500, "message": "Internal server error (RuntimeError); the traceback is in the companion log"}
    }
    assert any(r.exc_info and "hunter2" in str(r.exc_info[1]) for r in caplog.records), "traceback was not logged"


@pytest.mark.parametrize("name", ["RepresenterError", "EmitterError", "SerializerError"])
async def test_a_dump_side_yaml_error_is_a_500_not_the_users_file(
    aiohttp_client: Any, config_dir: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """D-23: only LOAD-side YAML errors are the user's file (422). A dump-side error is a companion bug.

    Review of #192: ``except YAMLError`` also caught ruamel's representer/emitter/
    serializer errors, which would answer 422 "a config file: not valid YAML",
    blame a file that is fine, and never be retried.
    """
    import ruamel.yaml.emitter
    import ruamel.yaml.representer
    import ruamel.yaml.serializer

    error = {
        "RepresenterError": ruamel.yaml.representer.RepresenterError,
        "EmitterError": ruamel.yaml.emitter.EmitterError,
        "SerializerError": ruamel.yaml.serializer.SerializerError,
    }[name]

    async def dump_fails(_request: web.Request) -> web.Response:
        raise error("cannot represent an object")

    monkeypatch.setenv("SUPERVISOR_TOKEN", TEST_TOKEN)
    app = create_app(config_base_path=str(config_dir))
    app.router.add_get("/v1/dumpfail", dump_fails)
    client = await aiohttp_client(app)

    resp = await client.get("/v1/dumpfail", headers={"Authorization": f"Bearer {TEST_TOKEN}"})

    assert resp.status == 500, await resp.text()
    body = await resp.json()
    assert name in body["error"]["message"], body
