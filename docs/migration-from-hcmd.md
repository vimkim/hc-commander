<p><strong>English</strong> · <a href="./migration-from-hcmd.ko.md">한국어</a> · <a href="../README.md">Back to README</a></p>

# Migrating from herdr-commander (hcmd)

`herdr-commander` (`hcmd`) coordinated Herdr workspaces through a dedicated Commander pane initialized with `/hcmd-init`. `hc-commander` (`hcc`) replaces that layout-bound model with flat/parented `herdr-core` (`hc`) terminals and a background daemon backed by SQLite `state.db`, so you can dispatch, inspect, and supervise terminals from any shell or coordinator session without an initialization step.

## What changed (`hcmd` vs `hcc`)

| Aspect | `herdr-commander` (`hcmd`) | `hc-commander` (`hcc`) |
| --- | --- | --- |
| **Topology** | Coupled to Herdr's 4-tier layout hierarchy (`Workspace -> Tab 1 -> Pane 1` for `Commander` / `Space Lead` / `Tab Lead` / `Pane Worker`). | Flat or parented `herdr-core` (`hc`) terminals organized by `hcc.group`, `hcc.role` (`lead` / `worker` / `review`), and `--parent` (`herdr.space` and `herdr.tab` are attached automatically as placement metadata). |
| **Commander session & init** | Required a dedicated top-workspace Commander session initialized via `/hcmd-init` (`hcmd commander claim`) and replaced via `hcmd rotate`. | No dedicated Commander slot or init command. Cursors, triage snapshots, sticky decisions, and `operator_commands` live in `state.db` and the daemon, so any shell or agent can run `hcc`. |
| **Spawning & sub-workers** | Separate commands per tier: `hcmd ensure`, `hcmd tab`, and `hcmd pane`. | Unified under `hcc spawn` with `--group`, `--role`, `--parent`, `--on-existing fail|reuse|new`, and optional `--provisioner`. |
| **Guardrails & extensions** | Domain-specific rules and launchers hardcoded in the core package. | Core `PolicyGuard` and `CloseGate` engine extended via `PLUGIN_API_VERSION = 1` protocols (`LauncherPlugin`, `SignalProvider`, `PolicyGuard`, `Watcher`, `Provisioner`, `CloseGate`, `Notifier`, `WebContributor`). |
| **Web UI (`hcc-web`)** | Primarily status inspection and decision actions. | Read-only `state.db` overview, live screen/scrollback viewer, and `0600` token-authenticated queued actions (`send`, `keys`, `pause`, `resume`, and decision `accept`/`reply`/`resolve`). |
| **Meaning of `auto off`** | `hcmd auto down` / `off` stopped the `systemd` daemon unit itself. | `hcc auto off` disables only the periodic 1-shot LLM decider; the daemon keeps draining `operator_commands` and ticking `Watcher` plugins. |

## How to dispatch additional work

Because state no longer lives inside a single Commander session, you can start or follow up on tasks in three ways.

### 1. Direct CLI (`hcc spawn` / `hcc send`)

Run `hcc` from any shell:

```sh
# Spawn a new grouped terminal (defaults to --on-existing fail to prevent duplicates)
hcc spawn --group auth-fix --cwd /path/to/repo --launcher claude \
  --prompt "Reproduce the token refresh failure and summarize the root cause."

# Add a worker terminal in the same group under an existing lead
hcc spawn --group auth-fix --cwd /path/to/repo --launcher codex \
  --role worker --parent <target> --on-existing new \
  --prompt "Add regression tests for the fix."

# Reuse an existing terminal in the group, or prepare a workspace via a Provisioner plugin
hcc spawn --group auth-fix --cwd /path/to/repo --launcher claude --on-existing reuse
hcc spawn --group auth-fix --provisioner my-provisioner --launcher claude --prompt "..."

# Send a follow-up prompt only when the agent is idle
hcc send <target> --text "Run the unit test suite and report results." --if idle
```

### 2. Optional coordinator agent session

If you still like keeping a coordinator agent open in a top workspace, launch any coding agent (`claude`, `codex`, `agy`) and give instructions in plain language. No `/hcmd-init` or `commander claim` step is needed; the installed skills (`hcc-commander`, `hcc-check`, `hcc-auto`) guide the agent to run `hcc` commands.

When that coordinator session's context grows large, replace `hcmd rotate` with `hc doc` handoffs before opening a fresh session:

```sh
hcc handoff write --summary "auth-fix root cause identified; tests running" \
  --next "Review diff and open PR"

# In the new session
hcc handoff read
```

### 3. Web UI (`hcc-web`)

Sign in to `hcc-web` with the `0600` token from `~/.config/hc-commander/web-token` (override with `HCC_WEB_TOKEN_PATH`) to read terminal screens/scrollback, queue follow-up text or keystrokes, pause/resume terminals, and act on open sticky decisions. Spawning brand-new terminals stays in the CLI or coordinator agent.

## Typical daily workflow

1. **Let the background daemon supervise (`hcc auto on`)**: Start the daemon (`just setup && just up`) and enable auto mode (`hcc auto on`). Every `decide_interval_seconds` (default `600s`), the daemon checks idle terminals, sends routine follow-ups, trips a circuit breaker after 5 consecutive auto-sends, and pauses escalations as sticky decisions with `Notifier` alerts. Review and act on escalations via CLI or web UI:
   ```sh
   hcc decision list --status open
   hcc decision act 12 --action accept
   hcc decision act 12 --action reply --message "Proceed with option B."
   ```
2. **Check status and deltas on demand (`hcc status` / `hcc check`)**:
   - `hcc status --managed` lists live terminals sorted by attention rank (`blocked`/`error`/`first_message_unsent` first).
   - `hcc digest --since-last` prints what changed since the last cursor with zero LLM tokens.
   - `hcc check` runs the 2-phase delta brief (skipping the LLM when nothing changed).
3. **Inspect, dispatch, and debug (`hcc spawn` / `hcc read` / `hcc send`)**: Spawn new tasks with `hcc spawn`, inspect screens with `hcc read <target> --lines 60`, and send guarded follow-ups with `hcc send <target> --text "..." --if idle`. While debugging a terminal manually, pause supervision with `hcc auto pause <target>` and re-enable it with `hcc auto resume <target>`.
4. **Close cleanly through `CloseGate` (`hcc close`)**: Close finished terminals with `hcc close <target>` so registered `CloseGate` plugins can verify preconditions before terminating the process.

## 1:1 Migration reference

### Commands

| `herdr-commander` (`hcmd`) | `hc-commander` (`hcc`) | Notes |
| --- | --- | --- |
| `/hcmd-init`, `hcmd commander claim` | *(none)* | Run `hcc` directly from any shell or agent |
| `hcmd status --workers-only` | `hcc status --managed` | Sorted by attention rank |
| `hcmd find --label X --cwd Y` | `hcc find --group X --cwd Y` | Also supports `--role` and `--label k=v` |
| `hcmd ensure --label X --cwd Y --launcher L` | `hcc spawn --group X --cwd Y --launcher L` | Defaults to `--on-existing fail` (`reuse`, `new`) |
| `hcmd tab spawn --label R ...` / `hcmd pane spawn ...` | `hcc spawn --group X --role R --parent <target> --on-existing new` | Unified under `spawn` |
| `hcmd send <ws> --prompt "..."` | `hcc send <target> --text "..." --if idle` | `--prompt` became `--text` (`--text -` for stdin) |
| `hcmd peek <ws> --lines 60` | `hcc read <target> --lines 60` | Reads screen and scrollback |
| `hcmd wait <ws> --timeout 180` | `hcc wait <target> --timeout 180` | Supports `--output` and `--children any\|all` |
| `hcmd digest --since-last` | `hcc digest --since-last` | Zero-token delta output |
| `hcmd check` | `hcc check` | Two-phase delta brief |
| `hcmd auto on` / `on --watch-only` | `hcc auto on` / `on --watch-only` | Toggles full auto or watchers-only mode |
| `hcmd auto down` / `off` | `hcc auto off` *(LLM only)* / `just down` *(daemon)* | `auto off` leaves daemon queue and watchers running |
| `hcmd auto status` | `hcc auto status` | Shows mode, daemon state, open decisions, paused count |
| `hcmd auto pause <ws>` / `resume <ws>` | `hcc auto pause <target>` / `resume <target>` | `resume` also resets the circuit breaker |
| `hcmd auto decision list` / `resolve <id>` | `hcc decision list --status open` / `act <id>` / `resolve <id>` | Promoted to top-level `hcc decision` |
| `hcmd rotate` | `hcc handoff write` / `hcc handoff read` | Structured `hc doc` handoffs instead of pane replacement |
| `hcmd auto serve` | *(removed)* | Replaced by background daemon + `hcc-web` + `hcc check` |
| Manual close + close-gate skill | `hcc close <target>` | Runs `CloseGate` hooks before closing |

### Skills

| `herdr-commander` skill | `hc-commander` skill |
| --- | --- |
| `hcmd-init`, `hcmd-role`, `herdr-commander` | `hcc-commander` |
| `hcmd-check` | `hcc-check` |
| `hcmd-auto-on`, `hcmd-auto-off`, `hcmd-auto-status`, `hcmd-auto-serve` | `hcc-auto` |

### Configuration, state, and systemd units

| Item | `herdr-commander` | `hc-commander` |
| --- | --- | --- |
| Config file | `~/.config/herdr-commander/config.toml` | `~/.config/hc-commander/config.toml` |
| Policy file | `~/.config/herdr-commander/decider-policy.md` | Referenced via `[policy].files` (for example `~/.config/hc-commander/decider-policy.md`) |
| Web token | `~/.config/herdr-commander/web-token` | `~/.config/hc-commander/web-token` |
| SQLite DB | `~/.local/state/herdr-commander/auto.db` | `~/.local/state/hc-commander/state.db` |
| systemd user units | `herdr-commander-auto.service`, `herdr-commander-web.service` | `hc-commander-daemon.service`, `hc-commander-web.service` |

### Key gotchas

1. **`--prompt` vs `--text`**: `hcc spawn` takes `--prompt` for the initial prompt, whereas `hcc send` takes `--text` (always pair AI agent sends with `--if idle`).
2. **`hcc auto off` does not stop the daemon**: It only stops the periodic LLM auto-decider; `operator_commands` and `Watcher` plugins continue running. Run `just down` (or `systemctl --user stop hc-commander-daemon.service`) to stop the daemon process.
3. **Pass `--via-daemon` from sub-agents and automation**: Routing sends through `--via-daemon` records `--actor` provenance and runs `PolicyGuard` inside the daemon's `operator_commands` queue.
4. **Stop legacy `herdr-commander` units first**: Both tools default to port `8776` under `just setup`. Stop and disable `herdr-commander-auto.service` and `herdr-commander-web.service` before starting `hc-commander` services so ports and auto-deciders do not conflict.
5. **Move custom policy and domain extensions into config and plugins**: Configure policy files in `~/.config/hc-commander/config.toml` (see [Configuration](./configuration.md)) and move custom launchers, watchers, gates, or notifiers into a `PLUGIN_API_VERSION = 1` plugin (see [Plugin API v1](./plugins.md)).
