---
name: hcc-commander
description: Coordinate persistent herdr-core (hc) agent terminals asynchronously with hc-commander (hcc). Use when spawning, inspecting, sending guarded prompts to, handing off, or closing managed terminals.
---

# hc-commander

Use `hcc` to manage persistent `herdr-core` (`hc`) terminals by logical group (`hcc.group`) and role (`hcc.role`).

## Core commands

```sh
hcc status --managed --json
hcc find --group my-task --json
hcc spawn --group my-task --cwd /path/to/repo --launcher claude --on-existing fail --json
hcc send <target> --text "Run unit tests and report results." --if idle --json
hcc read <target> --lines 60
hcc wait <target> --timeout 180
hcc handoff write --summary "Current state" --next "Follow-up task"
hcc close <target>
```

## Rules

- Prefer `--on-existing fail` or `--on-existing reuse` when spawning to avoid duplicate terminals for the same group and directory.
- Never bypass `POLICY_BLOCKED` or `CLOSE_GATE_HOLD` errors without resolving the underlying policy finding or confirming explicitly with the user.
- Use `--via-daemon` when sending from a sub-agent or automation that should attribute actor provenance and pass through the background command queue.
- Inspect `hcc plugin doctor --json` when plugin hooks fail to load.
