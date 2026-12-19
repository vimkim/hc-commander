# AGENTS.md

Repository guidance for `hc-commander` (`hcc`, `hc-commander`).

## Scope

`hc-commander` is a general-purpose, open-source orchestration CLI and plugin host built on
`herdr-core` (`hc`). Keep core completely free of personal workflows, host-specific URLs,
internal scripts, or hardcoded non-English UI strings. Workflow optimizations belong in external
plugins implementing `PLUGIN_API_VERSION = 1`.

## Layout

- `src/hc_commander/domain/`: Pure domain dataclasses (`models.py`), zero-token triage and prompt
  building (`triage.py`), deterministic guard evaluation (`policy.py`), and circuit-breaker /
  decision transitions (`state_machine.py`). No socket, file, SQLite, or subprocess I/O.
- `src/hc_commander/config.py`: Pure TOML config parsing and file loading for
  `~/.config/hc-commander/config.toml` (override with `HCC_CONFIG_PATH`).
- `src/hc_commander/transport/`: `herdr-core` JSON-RPC 2.0 Unix socket client (`hc_client.py`) and
  read-only `herdr-app` document parser (`herdr_app.py`).
- `src/hc_commander/store/`: Unified SQLite WAL state database (`db.py`, `repo.py`) with
  `PRAGMA user_version` migrations.
- `src/hc_commander/plugins/`: Typed plugin API (`api.py`), entry-point and path loader
  (`loader.py`), and generic built-in launchers and notifiers (`builtins.py`).
- `src/hc_commander/runtime/`: Core orchestration (`ops.py`) and two-phase cursor digest/check
  pipeline (`check.py`).
- `src/hc_commander/cli/`: Thin argparse entry point and formatters. Only `cli/` writes to
  stdout/stderr or exits.

## Rules

- Runtime dependencies stay empty (Python 3.11+ standard library only) unless a dependency clearly
  improves maintainability.
- Keep `codex` built-in interactive launcher passing `--no-daemon` unconditionally.
- Never write to the `herdr-app` document; treat it as read-only metadata.
- Never stop or restart the user's default `herdr-core` session in tests. Integration tests must
  use a unique `HC_SESSION`, scratch `XDG_RUNTIME_DIR`/`XDG_STATE_HOME`/`XDG_CONFIG_HOME`, remove
  `HC_SOCKET`, and always stop their isolated server in cleanup.
- Safety hooks (`PolicyGuard`, `CloseGate`) fail closed; enrichment hooks (`SignalProvider`) fail
  open with warnings.
- Verify changes with `just check`.
