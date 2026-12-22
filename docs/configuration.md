<p><strong>English</strong> · <a href="./configuration.ko.md">한국어</a> · <a href="../README.md">Back to README</a></p>

# Configuration

`hc-commander` reads a single TOML configuration file at `~/.config/hc-commander/config.toml` (override with `HCC_CONFIG_PATH` or `--config`). When no file exists, built-in defaults apply automatically. Run `hcc config init` to write a starter file and `hcc config show` to print the resolved settings.

## File locations

| File | Default path | Override |
| --- | --- | --- |
| Configuration | `~/.config/hc-commander/config.toml` | `HCC_CONFIG_PATH`, `--config`, `XDG_CONFIG_HOME` |
| State database | `~/.local/state/hc-commander/state.db` | `HCC_STATE_DIR`, `XDG_STATE_HOME` |
| Daemon lock | `~/.local/state/hc-commander/daemon.lock` | `HCC_STATE_DIR`, `XDG_STATE_HOME` |
| Web write token | `~/.config/hc-commander/web-token` | `HCC_WEB_TOKEN_PATH`, `--token-path`, `XDG_CONFIG_HOME` |
| Systemd daemon env | `~/.config/hc-commander/daemon.env` | Optional `EnvironmentFile` read by `hc-commander-daemon.service` |

## Full `config.toml` reference

### `[core]`

```toml
[core]
max_session_agents = 50
default_launcher = "claude"
user_cooldown_seconds = 300
max_consecutive_auto = 5
decide_interval_seconds = 600
trusted_cwd_prefixes = []
```

| Key | Default | Description |
| --- | --- | --- |
| `max_session_agents` | `50` | Maximum live non-shell AI agents allowed when `hcc spawn` runs (`0` disables the cap) |
| `default_launcher` | `"claude"` | Interactive launcher used by `hcc spawn` when `--launcher` and `--template` are omitted |
| `user_cooldown_seconds` | `300` | Seconds to skip auto-decider triage after recorded user activity |
| `max_consecutive_auto` | `5` | Consecutive `auto_send` actions per terminal before the circuit breaker pauses it |
| `decide_interval_seconds` | `600` | Seconds between scheduled auto-decider cycles in `hcc daemon run` |
| `trusted_cwd_prefixes` | `[]` | Directory prefixes under which `cwd` is trusted for non-shell launchers: `hcc spawn` sets `HCC_TRUSTED_CWD` for plugins, passes session-only `--settings '{"trustedWorkspaces":[...]}'` to `agy`, injects `-c projects."...".trust_level="trusted"` for `codex`, and updates `.claude.json` (`hasTrustDialogAccepted`) for `claude`; `hcc` auto-decider also auto-accepts matching folder-trust TUI prompts with 0 LLM tokens |

Built-in interactive launchers available to `hcc spawn --launcher`:

- `claude` -> `claude` (supports `--model` and `--effort`)
- `codex` -> `codex --no-daemon` (`--no-daemon` is always enforced so `hc` commands run inside the terminal; supports `--model`)
- `pi` -> `pi` (supports `--model`)
- `agy` -> `agy` (supports `--model`)
- `shell` -> `/bin/sh`

### `[llm]`

Controls the non-interactive script-mode LLM used by `hcc check` and `hcc auto decide`.

```toml
[llm]
# "auto" tries claude -> codex -> agy on PATH
check_launcher = "auto"
decider_launcher = "auto"
decider_timeout_seconds = 120
# default_model = "sonnet"
# default_effort = "medium"

[llm.launchers.custom]
protocol = "argv_json"
executable = "my-llm-cli"
command = ["my-llm-cli", "-p", "{prompt}", "--json-schema", "{schema_path}"]
extra_args = []
stdin_prompt = false
```

| Key | Default | Description |
| --- | --- | --- |
| `check_launcher` | `"auto"` | Script-mode launcher for `hcc check` (`"auto"` probes `claude`, `codex`, `agy`) |
| `decider_launcher` | `"auto"` | Script-mode launcher for `hcc auto decide` and the daemon decider |
| `decider_timeout_seconds` | `120` | Subprocess timeout in seconds for 1-shot LLM calls |
| `default_model` | unset | Default `--model` passed to script-mode launchers unless overridden on CLI |
| `default_effort` | unset | Default `--effort` passed to `claude_print` or custom `{effort}` templates |

Supported `protocol` values under `[llm.launchers.<name>]`:

- `claude_print`: runs `<executable> -p --output-format json --json-schema <schema_text>` with prompt on stdin.
- `codex_exec`: runs `<executable> exec --output-schema <schema_path>` with prompt on stdin (or as final arg if `stdin_prompt = false`).
- `argv_json`: substitutes `{prompt}`, `{schema_path}`, `{model}`, and `{effort}` inside `command` (or passes `extra_args` and `prompt` directly).

### `[policy]`

```toml
[policy]
locale = "en"
files = ["~/.config/hc-commander/policies/*.md"]
forbid_send_patterns = ["rm\\s+-rf\\s+/", "git\\s+push\\s+--force"]
forbid_verdict = "deny"
```

| Key | Default | Description |
| --- | --- | --- |
| `locale` | `"en"` | Language hint injected into `check` and `auto decide` prompts (for example `"ko"` or `"en"`) |
| `files` | `[]` | Sorted list of glob patterns whose Markdown/text contents are injected as standing policy into 1-shot prompts |
| `forbid_send_patterns` | `[]` | Regex patterns checked by the built-in `RegexForbidGuard` on every outgoing send |
| `forbid_verdict` | `"deny"` | Action when a regex matches: `"deny"` blocks immediately; `"escalate"` pauses and creates a sticky decision |

### `[notifiers.<name>]`

Declare zero or more notifiers fired when escalations or circuit breakers trigger:

```toml
[notifiers.desktop]
kind = "desktop"

[notifiers.webhook]
kind = "webhook"
url = "https://example.invalid/hooks/hcc"
headers = { Authorization = "Bearer example-token" }

[notifiers.local_script]
kind = "command"
command = ["/path/to/notify-script.sh"]
```

- `desktop`: executes `notify-send <title> <summary>`.
- `webhook`: `POST`s JSON `NotificationEvent` to `url` with `headers` (10s timeout).
- `command`: executes `command` with JSON `NotificationEvent` on stdin (15s timeout).

### `[plugins]`

```toml
[plugins]
paths = ["/path/to/dir:my_plugin_module:create_plugin"]
enabled = []
disabled = []

[plugins.settings.my_plugin]
flag = true
```

- `paths`: local `<directory>:<module>[:<factory>]` specs (factory defaults to `create_plugin`).
- `enabled`: optional allowlist of plugin IDs. When non-empty, only listed plugins load.
- `disabled`: blocklist of plugin IDs (takes precedence over `enabled`).

### `[web]`

```toml
[web]
host = "0.0.0.0"
port = 8779
tailscale_auth = false
tailscale_allowed_users = []
trusted_proxy_ips = ["127.0.0.1", "::1"]
```

| Key | Default | Description |
| --- | --- | --- |
| `host` | `"0.0.0.0"` | Bind address or comma-separated addresses such as `"127.0.0.1,192.168.4.2"` (`--host` overrides) |
| `port` | `8779` | Bind port (`--port` overrides) |
| `tailscale_auth` | `false` | Trust `Tailscale-User-Login` headers from `trusted_proxy_ips` |
| `tailscale_allowed_users` | `[]` | Allowed Tailscale login names (defaults to local `tailscale status --self` owner when empty; fails closed if unknown) |
| `trusted_proxy_ips` | `["127.0.0.1", "::1"]` | Peer proxy IPs allowed to supply `Tailscale-User-Login` |

Direct `hcc web` and `hcc-web` invocations bind `[web].host` and `[web].port` (default `0.0.0.0:8779`) unless `--host` or `--port` is passed. `just setup` reads `[web].host` and `[web].port` from `config.toml` when `HOST`/`PORT` are unset (falling back to `0.0.0.0` and `8776`). When `tailscale serve` uses the same port, `0.0.0.0` fails with `Address already in use`; list specific addresses instead.

## Environment variables

| Variable | Effect |
| --- | --- |
| `HCC_CONFIG_PATH` | Override path to `config.toml` |
| `HCC_STATE_DIR` | Override state directory holding `state.db` and `daemon.lock` |
| `HCC_WEB_TOKEN_PATH` | Override path to the `0600` web write token |
| `HCC_VAPID_PATH` | Override path to the `0600` VAPID Web Push keypair JSON (`~/.config/hc-commander/vapid.json`) |
| `HC_SESSION` | Default `herdr-core` session name when `--session` is omitted |
| `HC_SOCKET` | Explicit `herdr-core` Unix socket path when `--socket` is omitted |
| `HC_TERMINAL_ID` | Fallback `from_terminal` ID used by `hcc handoff write` |
| `HOST` / `PORT` | Override bind address and port in `just serve` and `scripts/setup-systemd.sh` |
| `XDG_CONFIG_HOME` / `XDG_STATE_HOME` / `XDG_RUNTIME_DIR` | Standard XDG base directories |
