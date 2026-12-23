# hactl-companion

[![CI](https://github.com/hemm-ems/hactl-companion/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/hemm-ems/hactl-companion/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/hemm-ems/hactl-companion)](https://github.com/hemm-ems/hactl-companion/releases/latest)
[![CodeQL](https://github.com/hemm-ems/hactl-companion/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/hemm-ems/hactl-companion/actions/workflows/codeql.yml)
[![License](https://img.shields.io/github/license/hemm-ems/hactl-companion)](LICENSE)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fhemm-ems%2Fhactl-companion%2Fmain%2Fpyproject.toml&label=Python)](pyproject.toml)

Home Assistant app that exposes HA-internal features for the [hactl](https://github.com/hemm-ems/hactl) CLI.

## What it does

The standard HA REST/WebSocket API doesn't give you everything — no direct config file access, no Supervisor queries, no log tailing, no reload triggers. hactl-companion fills that gap. It runs as an aiohttp server inside an HA app, accessible only via Ingress, and gives hactl a bridge to the things that normally require SSH or shell access: reading and writing YAML config with diff previews and automatic backups, querying the Supervisor API for system info and app state, reading Core/Supervisor/app logs, and running whitelisted HA CLI commands like reloads and restarts.

> **Requires HA OS or Supervised.** The app won't work on HA Container or Core installs — those don't have the Supervisor or the app infrastructure.

## Install

Add this custom repository in **Settings → Add-ons → Add-on Store → ⋮ → Repositories**:

```
https://github.com/hemm-ems/hactl-companion
```

After refreshing, "hactl companion" will appear in the store. Install it, then start it. No configuration needed.

> **Note:** This is a custom repository, not part of the default HA add-on catalogue. The "My Home Assistant" one-click badge below only works if `my.home-assistant.io` is configured for your HA instance — the manual method above always works.
>
> [![Add repository to your Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fhemm-ems%2Fhactl-companion)

**Auth**: no secret is needed. hactl auto-discovers the companion URL via the Supervisor WebSocket and accesses it through HA Ingress, which handles authentication automatically. `COMPANION_URL` in `.env` is only needed if you want to bypass Ingress with a direct connection.

Supported architectures: `amd64`, `aarch64`.

## Architecture

```
HA OS / Supervised
├── HA Core (REST/WS API)
├── hactl-companion App (aiohttp, Ingress only, port 9100)
│   ├── /config (bind mount, read/write)
│   ├── Supervisor API (http://supervisor)
│   └── ha CLI (subprocess)
└── hactl (Go CLI, external) → HA Ingress → companion
```

## API

Every route, as the OpenAPI spec ([`openapi/companion-v1.yaml`](openapi/companion-v1.yaml)) describes
it; the spec carries the parameters, the answers and the refusals. "Writes files" marks the routes
that hold the write lock (INVARIANTS.md C-22).

<!-- api-table:start (generated from ENDPOINT_META by `make readme`; do not edit) -->

| Method | Endpoint | Summary | Writes files |
|--------|----------|---------|--------------|
| GET | `/v1/health` | Liveness check |  |
| GET | `/v1/status` | Companion capability report |  |
| GET | `/v1/config/files` | List YAML config files |  |
| GET | `/v1/config/file` | Read a config file (with optional !include resolution) |  |
| GET | `/v1/config/block` | Read a specific block from a config file |  |
| PUT | `/v1/config/file` | Write a config file (dry-run or apply) | yes |
| DELETE | `/v1/config/file` | Move a file or directory into the trash (dry-run or apply) | yes |
| GET | `/v1/config/tree` | Describe a file or directory subtree: entry count, bytes, the first 20 paths |  |
| GET | `/v1/config/trash` | List the trash: what removals moved, newest first |  |
| POST | `/v1/config/trash/restore` | Move a trash batch back to its original path (dry-run or apply) | yes |
| POST | `/v1/config/trash/empty` | Delete trash batches and records older than a threshold (dry-run or apply) | yes |
| DELETE | `/v1/config/block` | Remove one YAML key or list item from a file (dry-run or apply) | yes |
| GET | `/v1/config/split` | List a file's top-level blocks and where each could go |  |
| POST | `/v1/config/split` | Move one top-level block into a file of its own (dry-run or apply) | yes |
| GET | `/v1/config/backups` | List the backups of one config file, newest first |  |
| POST | `/v1/config/backups/restore` | Write a backup back over its file (dry-run or apply) | yes |
| GET | `/v1/related/entity` | Find entities related to an entity from HA config and storage metadata |  |
| GET | `/v1/ref/scan` | Find every literal reference to a value across the config file graph |  |
| GET | `/v1/ref/grep` | Search every config file for a substring or pattern (read-only) |  |
| GET | `/v1/ref/entities` | Enumerate every entity_id-shaped reference across config files |  |
| POST | `/v1/ref/replace` | Rewrite a literal reference across config files (dry-run or apply) | yes |
| GET | `/v1/config/templates` | List all template sensor definitions |  |
| GET | `/v1/config/template` | Get single template definition |  |
| PUT | `/v1/config/template` | Update template definition | yes |
| POST | `/v1/config/template` | Create a new template entry | yes |
| DELETE | `/v1/config/template` | Delete template sensor | yes |
| GET | `/v1/config/scripts` | List all script definitions |  |
| GET | `/v1/config/script` | Get single script definition |  |
| PUT | `/v1/config/script` | Update script definition | yes |
| POST | `/v1/config/script` | Create new script | yes |
| DELETE | `/v1/config/script` | Delete script | yes |
| GET | `/v1/config/automations` | List all automation definitions |  |
| GET | `/v1/config/automation` | Get single automation definition |  |
| PUT | `/v1/config/automation` | Update automation definition | yes |
| POST | `/v1/config/automation` | Create new automation | yes |
| DELETE | `/v1/config/automation` | Delete automation | yes |
| GET | `/v1/config/helpers` | List all helpers |  |
| GET | `/v1/config/helper` | Get single helper definition |  |
| POST | `/v1/config/helper` | Create new helper | yes |
| PUT | `/v1/config/helper` | Update helper definition | yes |
| DELETE | `/v1/config/helper` | Delete helper (dry-run or apply) | yes |
| GET | `/v1/config/wiring` | Would a create for this domain reach a file Home Assistant reads? |  |
| POST | `/v1/ha/reload/{domain}` | Reload an HA integration domain |  |
| POST | `/v1/ha/check-config` | Validate HA configuration via the core API |  |
| POST | `/v1/wireguard/config` | Push WireGuard tunnel configuration |  |
| POST | `/v1/wireguard/start` | Start a WireGuard tunnel |  |
| POST | `/v1/wireguard/stop` | Stop a WireGuard tunnel |  |
| GET | `/v1/wireguard/status` | Get WireGuard tunnel status |  |
| GET | `/v1/logs` | Query recent companion log records from the in-memory ring buffer |  |

<!-- api-table:end -->

## Security

The app is only reachable via HA Ingress — no port is exposed to the network. Auth is handled via the Supervisor token or the Ingress session header. All config endpoints prevent path traversal, and `secrets.yaml` is always denied regardless of the request. Write operations default to dry-run and include automatic rollback on validation failure. CLI access is whitelisted; there's no arbitrary command execution.

## Development

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv venv .venv
uv pip install -e ".[dev]"

# Lint
ruff check src/ tests/

# Unit tests
pytest -v

# Format
ruff format src/ tests/
```

### Integration tests

The integration suite is unusually thorough for an app — it spins up real HA Core (stable) and the companion in Docker, performs a headless HA onboarding (user creation, token generation), tests every API endpoint against the live stack, and tears everything down on completion. It requires Docker Desktop.

```bash
uv pip install -e ".[dev,integration]"

# Compose up → test → compose down
make test-int
```

```bash
# Or manually:
docker compose -f docker-compose.integration.yaml up -d --build
pytest tests/integration -v --tb=short
docker compose -f docker-compose.integration.yaml down -v
```

## hactl integration

The interface between this add-on and the hactl Go CLI — which capabilities need the companion
at all, and the shape of every endpoint — is defined by the API contract in the hactl repo:
[docs/HACTL_INTEGRATION.md](https://github.com/hemm-ems/hactl/blob/main/docs/HACTL_INTEGRATION.md).
The OpenAPI spec in [`openapi/`](openapi/) is generated from this repo's routes and is what both
sides test against.

## License

[MIT](LICENSE)

Built by [Jan Kipping · kipp.ing](https://kipp.ing)
