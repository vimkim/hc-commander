<p><strong>English</strong> · <a href="./workflows.ko.md">한국어</a> · <a href="../README.md">Back to README</a></p>

# Workflows

`hc-commander` supports four complementary ways of working with `herdr-core` (`hc`): direct CLI orchestration, zero-token delta checks, background daemon supervision with auto-decisions, and sticky human decision queues.

> Moving from `herdr-commander` (`hcmd`)? See [Migrating from herdr-commander (hcmd)](./migration-from-hcmd.md) for architecture differences, how to dispatch additional work without `/hcmd-init`, and a 1:1 command mapping.

## Core concepts

### Terminal identity, labels, and deduplication

Every terminal returned by `hc` is identified internally by `terminal_key` (`<core_id>:<address>`). When you run `hcc spawn --group <name>`, `hc-commander` attaches structured labels:

- `hcc.managed = "1"`
- `hcc.group = <group>`
- `hcc.role = <role>` (defaults to `lead`)
- `hcc.owner = <actor>` (defaults to `user`)
- `hcc.launcher = <template_or_launcher>`
- `herdr.space = <group>` and `herdr.tab = <role>` for placement metadata

Before launching a new process, `spawn` checks for live `hcc.managed=1` terminals matching the same `group` (and `--cwd` when `--cwd` is given):

- `--on-existing fail` (default): raises `TARGET_EXISTS` and lists matching terminals.
- `--on-existing reuse`: returns the existing terminal without launching a duplicate.
- `--on-existing new`: launches another terminal in the same group.

For non-shell AI launchers, `spawn` also counts live AI agents (`is_managed` or `reported`, excluding `shell`) and rejects new spawns once `core.max_session_agents` (default `50`) is reached.

When you pass `--prompt` to a non-shell launcher without `--template`, `spawn` waits up to 30 seconds for the agent to report `idle` or `done` before it sends the prompt. The JSON field `prompt_ready` is `true` when the agent reported ready, and `false` when the wait timed out and `spawn` sent the prompt anyway. If the agent exits, or is still `blocked` or in `error` after 30 seconds (for example, on a folder-trust dialog), `spawn` fails with `PROMPT_NOT_DELIVERED` and leaves the terminal in place.

### Attention rank

`hcc status` sorts terminals by attention rank so problems appear at the top:

| Rank | Effective status | Meaning |
| --- | --- | --- |
| `0` | `blocked`, `error`, `first_message_unsent` | Needs immediate attention or template delivery failed |
| `1` | `done` | Finished its current task and waiting for follow-up |
| `2` | `idle` | Ready for a prompt |
| `3` | `working` | Currently executing a turn |
| `4` | `unreported` | Live terminal without OSC 7501 status reporting |
| `5` | `finished` | Process exited (shown with `--all`) |

## Workflow 1: Direct CLI orchestration

Use direct commands when you or a coordinator agent drives terminals explicitly:

```sh
hcc status --managed
hcc find --group auth-fix --role worker
hcc spawn --group auth-fix --role worker --cwd /path/to/repo --launcher codex \
  --prompt "Add regression tests for token refresh."
hcc send p2 --text "Run pytest tests/unit -v" --if idle --wait --timeout 180
hcc wait p2 --output "passed" --timeout 120
hcc close p2
```

Key options for safe automation:

- `--if idle`: compares status atomically inside `hc` so a prompt is never injected mid-turn.
- `--via-daemon`: instead of calling `hc` directly, enqueues a `send` row in `operator_commands` with `expected_group` and `--actor` provenance for the daemon to dispatch after `PolicyGuard` evaluation.
- `--json`: prints `{ "ok": true, "schema_version": 1, "data": ... }` on stdout (or `{ "ok": false, "schema_version": 1, "error": ... }` on stderr).
- `--plain`: prints tab-delimited rows for `status` and `find`.

Exit codes are stable across commands: `0` ok, `1` domain/health error, `2` usage error, `75` transient `hc`/LLM failure, `78` config or missing executable error, and `130` interrupt.

### Session handoffs

Persist structured handoff context inside `hc doc` and atomically update `hcc.commander` with optimistic CAS:

```sh
hcc handoff write --summary "Refactored auth middleware" \
  --next "Run integration suite" \
  --next "Update changelog"
hcc handoff read
```

`handoff write` stores `hcc.handoff.<id>` and updates `hcc.commander.latest_handoff_id`. Passing `--id` updates or creates a specific record ID; `handoff read` without arguments reads `latest_handoff_id`.

## Workflow 2: Two-phase delta checks

When supervising many terminals, use `digest` and `check` to inspect only what changed since the last committed cursor stored in `state.db`.

```sh
hcc digest --since-last
hcc check
hcc check --scope review-loop --managed
hcc check --dry-run --no-advance
```

How `hcc check` saves tokens:

1. Compares current live terminals against the committed cursor for `--scope` (default `"default"`).
2. If no terminal is new, changed in `effective_status` or `turn`, at attention rank `0`, and no open decisions exist, `check` advances the cursor and returns `skipped_llm: true` with zero LLM tokens spent.
3. For changed or attention-rank-`0` terminals, it reads the last 40 lines (60 for rank `0`), normalizes ANSI codes and whitespace, and hashes a `handled_key` from screen tail, status, turn, policy fingerprint, and plugin signals digest. Unchanged non-rank-`0` terminals (or paused, excluded, breaker-tripped, or working terminals) are skipped.
4. Before invoking the 1-shot script-mode LLM, `check` stages the cursor snapshot in `pending_json`, runs the LLM against `CHECK_RESPONSE_SCHEMA` (`decision`, `routine`, `wait_external`, `noop`), persists verdicts to `terminal_state`, and commits the cursor only after success.

## Workflow 3: Background supervision and auto-decider

Run the daemon with `just setup && just up` (or `hcc daemon run` in the foreground), then choose an auto mode:

```sh
hcc auto on                # watchers + command queue + periodic 1-shot LLM decider
hcc auto on --watch-only   # watchers + command queue only, zero LLM calls
hcc auto off               # disable periodic LLM decider
hcc auto status
hcc auto decide --dry-run  # preview 0-token filters and decider prompt
```

Important distinction: `hcc auto off` and `hcc auto on --watch-only` both disable the periodic 1-shot LLM decider (`run_decide_cycle`). As long as the daemon process is running, it continues draining `operator_commands` and ticking due `Watcher` plugins.

In full `auto` mode, each `core.decide_interval_seconds` (default `600`) cycle:

1. Marks vanished terminals as `finished_at` in `state.db` and archives open decisions whose terminals finished more than 24 hours ago.
2. Applies zero-token filters: skips unmanaged/unreported terminals, `working` or non-live terminals, `paused` or `excluded` terminals, `breaker_tripped` terminals, terminals within `core.user_cooldown_seconds` (default `300`), and terminals whose `handled_key` matches the previous cycle.
3. Calls the 1-shot LLM (`llm.decider_launcher`) with `DECIDE_RESPONSE_SCHEMA` (`send`, `wait_external`, `escalate`, `noop`).
4. For `send`, evaluates all `PolicyGuard` rules with `action="auto_send"`, re-queries `hc` to verify the terminal is still live and not `working`, sends with `if_status="idle"` when `reported` is true, and increments `consecutive_auto`.
5. If `consecutive_auto` reaches `core.max_consecutive_auto` (default `5`), the **circuit breaker** pauses the terminal, sets `breaker_tripped`, creates a `circuit_breaker` sticky decision, and emits notifications. `wait_external` and `noop` reset `consecutive_auto` to `0`.

Pause or resume individual terminals without affecting other terminals:

```sh
hcc auto pause <target> --reason "debugging locally"
hcc auto resume <target>
```

`hcc auto resume` clears `paused`, resets `consecutive_auto` to `0`, and clears `breaker_tripped`.

## Workflow 4: Sticky decisions

When the auto-decider chooses `escalate`, a `PolicyGuard` returns `escalate`, the circuit breaker trips, or a `Watcher` emits a `decision` intent, `hc-commander` pauses the terminal and persists a deduplicated row in `decisions`.

```sh
hcc decision list --status open
hcc decision act 12 --action accept
hcc decision act 12 --action reply --message "Proceed with option B."
hcc decision act 12 --action resolve --message "Handled out of band"
hcc decision resolve 12 --note "No longer needed"
hcc decision reopen 12
```

- `decision act ... --action accept|reply` queues a `decision_accept` (sending the decision's `reply_prompt`, distinct from human-facing `recommendation`) or `decision_reply` command into `operator_commands`. When the daemon dispatches it, the daemon runs `PolicyGuard`, verifies `expected_group`, sends the text to `hc`, marks the decision `resolved`, and clears `paused` and the circuit breaker on the terminal.
- Direct terminal replies (a `turn` advance or transition into `working` observed by the daemon) automatically resolve superseded open decisions (excluding `circuit_breaker`) with `"auto-resolved: answered directly in terminal"`, clear auto-escalation pauses while preserving manual pauses and circuit breakers, and update `last_user_activity_at` for `core.user_cooldown_seconds`.
- `decision resolve` and `decision reopen` update `state.db` directly without sending text to any terminal.
- You can inspect and act on decisions in the web UI as well. See [Web UI and daemon](./web-and-daemon.md).
