<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/hero-light.svg">
    <img src="./assets/readme/hero-light.svg" width="100%" alt="hc-commander orchestration CLI, background daemon, status web UI, and plugin host for herdr-core">
  </picture>
</p>

<p align="center"><strong>English</strong> · <a href="./README.ko.md">한국어</a></p>

<p align="center"><a href="https://vimkim.github.io/hc-commander/">Try the live demo</a>: the real web UI with made-up data, nothing to install.</p>

`hc-commander` (`hcc`, `hcc-web`) is an orchestration CLI, background supervision daemon, read-only status web UI, and plugin host built on top of `herdr-core` (`hc`). While `hc` runs individual agent terminals (`claude`, `codex`, `pi`, `agy`, `shell`) over a Unix socket, `hc-commander` adds group deduplication, fail-closed safety guards, zero-token delta checks, background auto-decisions, and human escalation queues.

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/how-it-works-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/how-it-works-light.svg">
    <img src="./assets/readme/how-it-works-light.svg" width="100%" alt="hc-commander architecture diagram showing CLI, hcc-web, SQLite state.db, hcc daemon, Triage and Auto-Decider, PolicyGuard and CloseGate, Plugin Host v1, and herdr-core">
  </picture>
</p>

Operators and parent agents drive terminals with `hcc`, or inspect status and queue actions from `hcc-web` into the `operator_commands` table of SQLite `state.db`. Every direct send, queued command, and auto-decider reply passes through fail-closed `PolicyGuard` rules (and `CloseGate` checks on close) before reaching `herdr-core` (`hc`). When no terminal state, turn, signal, or policy changed since the committed cursor, `digest` and `check` skip LLM calls completely.

| Concept | What it does |
| --- | --- |
| Group and role (`hcc.group`, `hcc.role`) | `hcc spawn --group <name>` labels each terminal and defaults to `--on-existing fail` so one group does not spawn duplicates. |
| Attention rank | `hcc status` sorts `blocked`, `error`, and `first_message_unsent` terminals first, followed by `done`, `idle`, `working`, `unreported`, and `finished`. |
| Two-phase cursor (`digest` / `check`) | Stores snapshots in `state.db` and calls a 1-shot LLM only when a terminal changed or needs attention. |
| Auto-decider and sticky decisions | The daemon checks eligible idle terminals every 600s, trips a circuit breaker after 5 consecutive auto-sends, and pauses escalations as sticky decisions. |
| Web UI and command queue | `hcc-web` opens `state.db` read-only and queues mutating actions into `operator_commands` after `0600` token login for the daemon to run. |

## Quickstart

Requires Python 3.11+, [`uv`](https://docs.astral.sh/uv/), and a running `herdr-core` session (`hc server status`). LLM-backed `hcc check` and `hcc auto` require `claude`, `codex`, or `agy` on `PATH`.

```sh
uv sync
uv run hcc config init
uv run hcc auto doctor
uv run hcc status
```

To run the background daemon and web status UI under `systemd --user`, install agent skills, or pick any `just` task interactively:

```sh
just install-skills
just setup && just up
just status
just --choose
```

Port defaults differ by entry point: `just serve` and `just setup` bind `http://0.0.0.0:8776/` (override with `PORT`), whereas direct `hcc web` or `hcc-web` reads `[web].port` from `config.toml` (default `8779`, override with `--port`).

## Common workflows

### 1. Direct terminal orchestration

Spawn a grouped agent terminal, inspect it in attention order, send a guarded prompt only while `idle`, wait for completion, hand off context, and close it through `CloseGate`.

```sh
hcc spawn --group auth-fix --cwd /path/to/repo --launcher claude \
  --prompt "Run unit tests and summarize failures."
hcc status --managed
hcc find --group auth-fix
hcc read <target> --lines 60
hcc send <target> --text "Apply the fix and re-run tests." --if idle
hcc keys <target> down enter --if blocked --delay-ms 50
hcc wait <target> --timeout 180
hcc handoff write --summary "auth-fix tests passing" --next "Open PR"
hcc close <target>
```

### 2. Zero-token delta checks

Check what changed across many terminals without reading every screen by hand or calling an LLM when nothing changed.

```sh
hcc digest --since-last
hcc check
hcc check --dry-run --no-advance
```

### 3. Background supervision and sticky decisions

Enable the daemon's periodic 1-shot decider, or run watchers and the command queue without LLM calls (`--watch-only`). Note that `hcc auto off` disables the periodic LLM decider while a running daemon keeps draining `operator_commands` and ticking `Watcher` plugins.

```sh
hcc auto on
hcc auto on --watch-only
hcc auto decide --dry-run
hcc decision list --status open
hcc decision act 12 --action accept
hcc auto pause <target> --reason "manual debugging"
hcc auto resume <target>
```

In the web UI (`/`) or OpenAPI docs (`/api-docs`), sign in with the `0600` token generated at `~/.config/hc-commander/web-token` (override with `HCC_WEB_TOKEN_PATH`) before sending terminal input or acting on decisions.

### 4. Policy configuration and plugins

Configure policies, custom LLM launchers, and webhook/command/desktop notifiers in `~/.config/hc-commander/config.toml`, or attach Python plugins implementing `PLUGIN_API_VERSION = 1`.

```sh
hcc config show
hcc plugin list
hcc plugin doctor
hcc plugin signals
```

## Command reference

Pass `--json` to any command for `{ "ok": true, "schema_version": 1, "data": ... }` output, `--plain` for tab-separated rows on `status` and `find`, and `--session` or `--socket` to target a non-default `hc` server.

| Command | Purpose |
| --- | --- |
| `hcc status` | List live terminals ordered by attention rank, with optional plugin signals |
| `hcc find` | Query terminals by `--group`, `--role`, `--cwd`, or `--label key=value` |
| `hcc spawn` | Deduplicated launch with `max_session_agents` cap and `hcc.*` labels |
| `hcc send` | `PolicyGuard`-checked send, direct or queued via `--via-daemon` |
| `hcc keys` | `PolicyGuard`-checked named key presses (works on `blocked` TUIs, supports `--if`, `--delay-ms`, `--via-daemon`, `submit` -> `enter`) |
| `hcc read` | Read terminal screen and scrollback history (`--lines`) |
| `hcc wait` | Wait for one terminal, output pattern, or `--children any\|all` |
| `hcc close` | Run `CloseGate` checks, then kill and remove a terminal |
| `hcc handoff write\|read` | Persist and read structured handoffs via `hc doc` |
| `hcc digest` | Show terminal changes since the last committed cursor without LLM calls |
| `hcc check` | Two-phase delta brief (`0-token` fast path + 1-shot LLM) |
| `hcc auto on\|off\|status\|decide\|pause\|resume\|doctor` | Control auto-decider mode, per-terminal pauses, and health checks |
| `hcc daemon run [--once]` | Run the event-driven daemon loop or execute a single pass |
| `hcc decision list\|act\|resolve\|reopen` | Inspect and resolve sticky human decisions |
| `hcc web` / `hcc-web` | Serve the status web UI, OpenAPI spec (`/openapi.json`), and Scalar docs (`/api-docs`) |
| `hcc plugin list\|doctor\|signals` | Inspect loaded plugins, diagnostics, and collected signals |
| `hcc config init\|show` | Create or print resolved `~/.config/hc-commander/config.toml` |

## Documentation

| Guide | Covers |
| --- | --- |
| [Getting started](./docs/getting-started.md) | Prerequisites, install, `config init`, `doctor`, and a first 5-minute walkthrough |
| [Workflows](./docs/workflows.md) | Grouping, attention rank, delta checks, auto-decider, circuit breaker, and decisions |
| [Configuration](./docs/configuration.md) | Full `config.toml` reference, policy files, launchers, notifiers, and environment variables |
| [Web UI and daemon](./docs/web-and-daemon.md) | `systemd --user` setup, `operator_commands` queue, token auth, and REST API routes |
| [Plugin API v1](./docs/plugins.md) | All 8 plugin protocols, entry points, fail-closed vs fail-open rules, and a working example |
| [Migrating from hcmd](./docs/migration-from-hcmd.md) | Differences from `herdr-commander`, daily usage, work dispatch, and 1:1 command mapping |

## Development

Runtime dependencies stay empty (Python 3.11+ standard library only). Integration tests spawn an isolated `herdr-core` session in temporary `XDG_*` directories and never modify the default `hc` session.

```sh
just --list
just check
just test-unit
just test-integration
just readme-diagrams
```
