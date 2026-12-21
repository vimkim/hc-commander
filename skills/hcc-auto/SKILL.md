---
name: hcc-auto
description: Enable, inspect, preview, or disable the hc-commander background supervision daemon and web status UI. Use when turning auto mode on or off, checking daemon health, or reviewing sticky decisions.
---

# hcc-auto

The background daemon runs `events.subscribe`, drains `operator_commands`, ticks registered `Watcher` plugins, and runs the 1-shot auto-decider when enabled.

## Commands

```sh
hcc auto status --json
hcc auto on --json               # full auto mode (watchers + 1-shot LLM decider)
hcc auto on --watch-only --json  # watchers and command queue only, no LLM calls
hcc auto off --json              # disable periodic LLM decider (daemon keeps running commands and watchers)
hcc auto decide --dry-run --json # preview 0-token filters and prompt
hcc auto doctor --json           # check hc socket, state.db, plugins, LLM launcher
hcc decision list --status open --json
hcc decision act <id> --action accept|reply|resolve
```

## Notes

- Pausing a single terminal (`hcc auto pause <terminal>`) preserves other supervised terminals.
- `hcc auto resume <terminal>` clears the pause flag and resets its consecutive auto-send circuit breaker.
- Run `just setup && just up` from the `hc-commander` checkout to supervise `hc-commander-daemon.service` and `hc-commander-web.service` with `systemd --user`.
