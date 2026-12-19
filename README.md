# hc-commander

`hc-commander` (`hcc`) is a general-purpose orchestration CLI and plugin host for
[`herdr-core`](https://github.com/herdr/herdr-core) (`hc`). It keeps core small and
standard-library only while delegating domain rules, custom launchers, external signals, and
workflow watchers to versioned plugins (`PLUGIN_API_VERSION = 1`).

## Quickstart

Requires Python 3.11+, [`uv`](https://docs.astral.sh/uv/), and a running or installed `hc` binary.

```sh
just check
hcc config init
hcc status
```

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
  handoffs, and two-phase `digest` / `check`.
- **`cli/`**: Thin CLI returning `{ "ok": true, "schema_version": 1, "data": ... }` under
  `--json`.

## Plugin API (v1)

Plugins register any subset of eight typed protocols against `PluginRegistry`:

- `LauncherPlugin`: resolve interactive command lines, check capacity, and run `pre_launch`.
- `SignalProvider`: attach read-only facts, badges, links, and banners (fail-open).
- `PolicyGuard`: inject prompt policy fragments and inspect outgoing sends (fail-closed).
- `Watcher`: emit background intents on a schedule.
- `Provisioner`: prepare working directories, labels, and environment before spawn (fail-closed).
- `CloseGate`: audit terminal closure with `ALLOW` / `RECORD` / `HOLD` (fail-closed).
- `Notifier`: deliver escalation events.
- `WebContributor`: supply structured UI enrichments.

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
| `hcc plugin list/doctor/signals` | Inspect loaded plugins, diagnostics, and collected signals |
| `hcc config init/show` | Initialize or inspect `~/.config/hc-commander/config.toml` |

## Development

```sh
just --list
just check
```

Integration tests launch an isolated `herdr-core` session with temporary `XDG_*` directories and
never touch the default `hc` session.
