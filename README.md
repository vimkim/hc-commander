# hc-commander

`hc-commander` (`hcc`, `hcc-web`) is a general-purpose orchestration CLI, background supervision
daemon, web status site, and plugin host for `herdr-core` (`hc`). It uses the Python 3.11+ standard
library only and delegates domain rules, custom launchers, external signals, and workflow watchers
to versioned plugins (`PLUGIN_API_VERSION = 1`).

## Quickstart

Requires Python 3.11+, [`uv`](https://docs.astral.sh/uv/), and a running or installed `hc` binary.

```sh
just check
hcc config init
hcc status
hcc auto doctor
```

To run the background daemon and web status UI (`http://0.0.0.0:8779/`) under `systemd --user`:

```sh
just setup
just doctor
just up
just status
```

`hcc-web` generates a `0600` write token at `~/.config/hc-commander/web-token` (override with
`HCC_WEB_TOKEN_PATH`). Read routes are open; mutating routes queue actions into
`operator_commands` and require `Authorization: Bearer <token>` or a cookie from
`POST /api/auth/login`.

## Architecture

- **`domain/`**: Pure data models, zero-token triage skip keys, deterministic `PolicyGuard`
  chain, and circuit-breaker / decision state machines.
- **`transport/`**: Line-delimited JSON-RPC 2.0 Unix socket client for `herdr-core` (`hello`,
  `terminal.*`, `doc.*` with CAS, `events.subscribe`) and read-only `doc["herdr-app"]` hints.
- **`store/`**: Single SQLite WAL database (`state.db`) holding metadata, two-phase cursors,
  terminal supervision state, sticky decisions, daemon-brokered operator commands, watcher state,
  and audit logs.
- **`plugins/`**: Declarative config extensions plus typed Python plugins discovered through
  `hc_commander.plugins` entry points or `[plugins].paths`.
- **`runtime/`**: Pre-launch deduplication, guarded `send`, fail-closed `close`, `hc doc`
  handoffs, two-phase `digest` / `check`, auto-decider cycle (`decider.py`), and daemon / watcher
  / command queue loop (`daemon.py`).
- **`web/`**: Read-only snapshot loader (`mode=ro`), `0600` token + HMAC cookie auth, OpenAPI
  3.1.0 spec at `/openapi.json`, Scalar UI at `/api-docs`, and light-default / One Dark opt-in UI.
- **`cli/`**: Thin CLI returning `{ "ok": true, "schema_version": 1, "data": ... }` under
  `--json`.
- **`skills/`**: Public agent skills (`hcc-commander`, `hcc-check`, `hcc-auto`).

## Plugin API (v1)

Plugins register any subset of eight typed protocols against `PluginRegistry`:

- `LauncherPlugin`: resolve interactive command lines, check capacity, and run `pre_launch`.
- `SignalProvider`: attach read-only facts, badges, links, and banners (fail-open).
- `PolicyGuard`: inject prompt policy fragments and inspect outgoing sends (fail-closed).
- `Watcher`: emit background intents (`spawn`, `send`, `notify`, `decision`) on a schedule.
- `Provisioner`: prepare working directories, labels, and environment before spawn (fail-closed).
- `CloseGate`: audit terminal closure with `ALLOW` / `RECORD` / `HOLD` (fail-closed).
- `Notifier`: deliver escalation events.
- `WebContributor`: supply structured UI badges, links, and banners (fail-open).

## Commands

| Command | Purpose |
| --- | --- |
| `hcc status` | List live terminals sorted by attention rank, with optional signals |
| `hcc find` | Query terminals by group, labels, role, or working directory |
| `hcc spawn` | Deduplicated launch with session agent cap and `hcc.*` labels |
| `hcc send` | Policy-guarded send (direct or queued via `--via-daemon`) |
| `hcc read` | Read terminal screen and scrollback history |
| `hcc wait` | Wait for one terminal, output pattern, or child terminals |
| `hcc close` | Run `CloseGate` checks, then kill and remove a terminal |
| `hcc handoff write/read` | Store and read handoff notes via `hc doc` |
| `hcc digest` | Show terminal changes since the last committed cursor |
| `hcc check` | Two-phase delta brief with zero-token fast path and 1-shot LLM |
| `hcc auto on/off/status/decide/pause/resume/doctor` | Control auto-decider mode and health checks |
| `hcc daemon run [--once]` | Run the event-driven supervision daemon loop |
| `hcc decision list/act/resolve/reopen` | Manage sticky human decisions |
| `hcc web` / `hcc-web` | Run the status website and OpenAPI HTTP server |
| `hcc plugin list/doctor/signals` | Inspect loaded plugins, diagnostics, and collected signals |
| `hcc config init/show` | Initialize or inspect `~/.config/hc-commander/config.toml` |

## Development

```sh
just --list
just check
```

Integration tests launch an isolated `herdr-core` session with temporary `XDG_*` directories and
never touch the default `hc` session.
