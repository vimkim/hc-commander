<p><strong>English</strong> · <a href="./getting-started.ko.md">한국어</a> · <a href="../README.md">Back to README</a></p>

# Getting started

`hc-commander` (`hcc`, `hcc-web`) sits on top of a running `herdr-core` (`hc`) terminal server. It uses only the Python 3.11+ standard library at runtime, so installation and startup stay self-contained.

## Prerequisites

1. **Python 3.11 or newer** and [`uv`](https://docs.astral.sh/uv/).
2. **`herdr-core` (`hc`)** installed and running. Verify the default socket before running `hcc`:

   ```sh
   hc server status
   ```

3. **Optional script-mode LLM CLI** (`claude`, `codex`, or `agy` on `PATH`) if you plan to run `hcc check` or `hcc auto` with LLM triage. Direct terminal operations (`status`, `spawn`, `send`, `read`, `wait`, `close`, `digest`, `handoff`) and `--watch-only` mode work without an LLM CLI.

## Install

Clone the repository and install dependencies with `uv`, or install the CLI tools globally from the checkout:

```sh
uv sync
uv tool install .
```

To update an existing installation later, `just sync` runs `uv sync --locked`, reinstalls the `hcc`, `hc-commander`, and `hcc-web` entry points, refreshes skills, and restarts any active `systemd --user` services.

## Initialize config and run doctor

Create a starter configuration at `~/.config/hc-commander/config.toml` and verify your environment:

```sh
hcc config init
hcc config show
hcc auto doctor
```

`hcc auto doctor` runs read-only checks for:

- `hc_socket`: connects to `herdr-core` and verifies the protocol generation 1 handshake.
- `state_db`: verifies `~/.local/state/hc-commander/state.db` is readable (or reports that it is not initialized yet).
- `plugins`: confirms all configured entry-point and path plugins loaded without errors.
- `llm_launcher`: verifies the configured script-mode launcher (`auto` probes `claude`, `codex`, then `agy` on `PATH`).
- `systemd_user` (optional): checks whether `systemctl` is on `PATH`.

If you target a non-default `hc` session or socket path, pass `--session <name>` or `--socket <path>` to any command, or export `HC_SESSION` or `HC_SOCKET`. Socket resolution order is:

1. `--socket` CLI flag
2. `HC_SOCKET` environment variable
3. `$XDG_RUNTIME_DIR/herdr-core/<session>.sock` (or `/tmp/herdr-core-<uid>/<session>.sock` when `XDG_RUNTIME_DIR` is unset), where `<session>` comes from `--session`, `HC_SESSION`, or `default`

## First 5-minute walkthrough

Walk through the core lifecycle on a test repository using a group label `demo-task`:

```sh
# 1. Spawn a managed terminal (fails if a live terminal already owns demo-task in this cwd)
hcc spawn --group demo-task --cwd /path/to/repo --launcher shell \
  --prompt "echo hello from hc-commander"

# 2. List managed terminals sorted by attention rank
hcc status --managed

# 3. Find terminals by group and read recent screen output
hcc find --group demo-task
hcc read <target> --lines 40

# 4. Send a follow-up line through PolicyGuard
hcc send <target> --text "git status -sb"

# 5. Record and read a handoff note stored in hc doc
hcc handoff write --summary "Checked demo repository status" --next "Run test suite"
hcc handoff read

# 6. Run CloseGate checks and remove the terminal
hcc close <target>
```

Replace `<target>` with the terminal address (such as `p1`) or terminal name returned by `hcc spawn` or `hcc status`.

If you spawn an AI agent launcher such as `claude`, `codex`, `pi`, or `agy`, pass `--if idle` to `hcc send` so `herdr-core` rejects the send if the agent is still in the middle of a turn.

## Install agent skills

To make `hcc` workflows available to coding agents (Claude Code, Codex, and Antigravity), run:

```sh
just install-skills
```

This copies `hcc-commander`, `hcc-check`, and `hcc-auto` into `~/.agents/skills/` and links them into `~/.claude/skills`, `~/.codex/skills`, and `~/.gemini/config/skills`.

## Next steps

- Learn grouping, attention sorting, delta checks, and auto-decisions in [Workflows](./workflows.md).
- Customize policies, launchers, and notifiers in [Configuration](./configuration.md).
- Set up the persistent daemon and browser dashboard in [Web UI and daemon](./web-and-daemon.md).
- Moving from `herdr-commander` (`hcmd`)? Read [Migrating from herdr-commander (hcmd)](./migration-from-hcmd.md).
