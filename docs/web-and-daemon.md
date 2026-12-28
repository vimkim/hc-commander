<p><strong>English</strong> · <a href="./web-and-daemon.ko.md">한국어</a> · <a href="../README.md">Back to README</a></p>

# Web UI and daemon

`hc-commander` separates reading state from mutating terminals. The background daemon owns all queued writes to `herdr-core` (`hc`), while `hcc-web` opens `state.db` read-only and queues operator actions into `operator_commands` after token authentication.

## Background daemon (`hcc daemon run`)

Run a single pass for debugging or start the persistent supervision loop:

```sh
hcc daemon run --once
hcc daemon run --poll-interval 2.0
```

Inside `run_daemon_loop`:

1. Acquires an exclusive non-blocking `flock` on `~/.local/state/hc-commander/daemon.lock` so two daemon instances never race on the same state directory.
2. Starts a background subscriber thread (`events.subscribe` for `docs=["hcc.*"]`) with exponential backoff (`0.5s` to `10s`) to wake the loop immediately on document changes, backed by `--poll-interval` fallback polling (default `2.0s`).
3. On each pass (`run_daemon_once`):
   - Updates `daemon_heartbeat_at` in `meta`.
   - Drains pending rows from `operator_commands` (`send`, `keys`, `pause`, `resume`, `decision_accept`, `decision_reply`, `decision_resolve`). Before dispatching `send`, `keys`, `decision_accept`, or `decision_reply`, it verifies `expected_group` against the live terminal and runs fail-closed `PolicyGuard` evaluation.
   - Ticks any `Watcher` plugin whose `interval_seconds` elapsed, executing `spawn`, `send`, `notify`, or `decision` intents.
   - When `auto_decide_enabled = "1"` and `watch_only != "1"`, runs `run_decide_cycle` every `core.decide_interval_seconds` (default `600s`).
4. Handles `SIGTERM` and `SIGINT` cleanly (`SuccessExitStatus=143` in systemd).

## Running with `systemd --user`

The repository provides thin `just` commands backed by `scripts/setup-systemd.sh` and `scripts/service-ctl.sh`:

```sh
just setup     # renders hc-commander-daemon.service and hc-commander-web.service
just up        # starts both units
just status    # shows systemctl --user status
just logs      # tails recent journalctl logs
just restart   # restarts both units
just down      # stops both units
```

`hc-commander-daemon.service` loads `~/.config/hc-commander/daemon.env` if present (`EnvironmentFile=-%h/.config/hc-commander/daemon.env`), making it the right place for `HCC_CONFIG_PATH` or `HC_SESSION` overrides.

To customize the systemd web bind address or port during setup (when `HOST`/`PORT` are omitted, `just setup` reads `[web].host` and `[web].port` from `config.toml`):

```sh
HOST=127.0.0.1,192.168.4.2 PORT=8776 just setup
just restart
```

## Web dashboard (`hcc-web`)

Start the server manually with `just serve`, `hcc web`, or `hcc-web` (comma-separated `--host` values such as `127.0.0.1,192.168.4.2` share one server context across multiple listeners so Tailscale Serve on loopback and LAN access can coexist on the same port):

```sh
just serve                     # http://0.0.0.0:8776/ (override via HOST/PORT)
hcc web --host 127.0.0.1,192.168.4.2 --port 8776
```

Key design choices:

- **Theme**: opens in a light theme by default regardless of OS `prefers-color-scheme`, with an opt-in Atom One Dark (`#282c34`, `data-theme="dark"`) toggle.
- **Mobile-first PWA & VAPID Web Push**: installable via `/manifest.webmanifest` and `/sw.js` (Add to Home Screen on iOS/Android), with a touch-friendly terminal card layout, sticky bottom navigation bar, foreground alerts, and RFC 8291/8292 VAPID Web Push (`~/.config/hc-commander/vapid.json`, override with `HCC_VAPID_PATH`) for lock-screen notifications when escalations or policy blocks fire.
- **Realtime SSE**: subscribes to `/api/events` (`text/event-stream`), which reports visible `state.db` changes and `herdr-core` terminal events. The daemon heartbeat alone does not redraw pages.
- **View and Control**: the terminal drawer has two modes. **View** reads the output, and its text and keys are queued through the daemon and policy guards. **Control** types directly into the terminal through `hc attach` (`/api/terminals/{key}/ws`, bundled `xterm.js`), so guards do not apply; it needs sign-in and logs each connection as `pty_attach`. Opening Control keeps the terminal's real size; only **Fit to window** resizes it, for everyone attached.
- **Same-origin writes**: `POST` routes and the Control WebSocket reject requests from other sites' pages (`CROSS_ORIGIN`). Clients that send no `Origin` header, such as `curl`, still work with a token.
- **File & image attachment**: upload screenshots or files from desktop/mobile via `/api/terminals/{key}/put` (`terminal.put`) with optional guarded prompt delivery.
- **Read-only snapshots**: status, terminals, decisions, commands, audit logs, and plugins are queried from `state.db` with `mode=ro`.
- **Interactive controls**: inspect live terminal screen and scrollback (`/api/terminals/{key}/screen`), queue prompts, named key presses, interrupts, or `CloseGate`-checked closes, spawn new terminals, switch auto-decider mode, pause/resume terminals, cancel pending commands, and accept/reply/resolve sticky decisions.
- **OpenAPI and Scalar UI**: browse interactive API docs at `/api-docs` or download the OpenAPI 3.1.0 schema at `/openapi.json`.

## Authentication (write token and optional Tailscale Serve)

Read routes are open without authentication so dashboards and health probes work immediately. All mutating `POST` routes (except `/api/auth/login` and `/api/auth/logout`) require one of:

- `Authorization: Bearer <token>`,
- An `HttpOnly; SameSite=Lax` HMAC-SHA256 `hcc_session` cookie issued by `POST /api/auth/login`, or
- **Optional Tailscale identity authentication** (`[web].tailscale_auth = true` or `--tailscale-auth`): trusts `Tailscale-User-Login` only when the peer IP is in `[web].trusted_proxy_ips` (default `127.0.0.1`, `::1`) and the login matches `[web].tailscale_allowed_users` (defaults to the local `tailscale status --self` owner when omitted, failing closed if unknown). When binding `hcc-web` to `0.0.0.0`, point `tailscale serve` at loopback (`http://127.0.0.1:<port>`) so LAN clients cannot spoof `Tailscale-User-Login`.

On startup, `hcc-web` reads or generates a `0600` token at `~/.config/hc-commander/web-token` (override with `HCC_WEB_TOKEN_PATH` or `--token-path`). Retrieve it on the host running `hcc-web`:

```sh
cat ~/.config/hc-commander/web-token
```

## REST API routes

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| `GET` | `/` | Open | Web status UI (PWA) |
| `GET` | `/manifest.webmanifest` | Open | PWA web app manifest |
| `GET` | `/sw.js` | Open | PWA service worker |
| `GET` | `/api-docs` | Open | Scalar OpenAPI documentation UI |
| `GET` | `/openapi.json` | Open | OpenAPI 3.1.0 JSON specification |
| `GET` | `/healthz` | Open | Server health check (`{ "ok": true, "version": ... }`) |
| `GET` | `/api/events` | Open | Server-Sent Events stream (`connected`, `change`) |
| `GET` | `/api/status` | Open | Daemon, core, and summary counts |
| `GET` | `/api/launchers` | Open | Available interactive launchers for spawn |
| `GET` | `/api/terminals` | Open | Live terminals with state overlays and plugin badges |
| `GET` | `/api/terminals/{key}/screen` | Open | Current screen and scrollback (`?lines=120`) |
| `GET` | `/api/terminals/{key}/ws` | Auth (`observe=1` open) | Control WebSocket wrapping `hc attach` (same origin only) |
| `GET` | `/api/push/vapid-public-key` | Open | VAPID public key and subscription count |
| `POST` | `/api/push/subscribe` | Auth | Save a browser Web Push subscription |
| `POST` | `/api/push/unsubscribe` | Auth | Remove a browser Web Push subscription |
| `POST` | `/api/push/test` | Auth | Send a test Web Push notification |
| `GET` | `/api/decisions` | Open | Sticky decisions (`?status=open\|resolved\|dismissed\|all`) |
| `GET` | `/api/commands` | Open | Operator command queue (`?status=...`) |
| `GET` | `/api/audit` | Open | Recent audit log entries |
| `GET` | `/api/plugins` | Open | Loaded plugins and load diagnostics |
| `GET` | `/api/auth/status` | Open | Authentication status, auth method, and token lookup hint |
| `POST` | `/api/auth/login` | Open | Verify `{ "token": "..." }` and set `hcc_session` cookie |
| `POST` | `/api/auth/logout` | Open | Clear `hcc_session` cookie |
| `POST` | `/api/auto/mode` | Auth | Queue daemon auto-decider mode change (`auto\|watch_only\|off`) |
| `POST` | `/api/terminals/spawn` | Auth | Queue spawning a new managed terminal |
| `POST` | `/api/decisions/{id}/act` | Auth | Queue `accept_recommended` (sends `reply_prompt`), `custom_reply`, or `resolve_only` |
| `POST` | `/api/terminals/{key}/send` | Auth | Queue text send (`{ "text": "...", "expected_group": ..., "force": false }`) |
| `POST` | `/api/terminals/{key}/keys` | Auth | Queue 1 to 20 key names (`{ "keys": ["enter"], "delay_ms": 50, "if_status": "blocked" }`) |
| `POST` | `/api/terminals/{key}/put` | Auth | Stage and upload a file via `terminal.put` with optional guarded prompt |
| `POST` | `/api/terminals/{key}/pause` | Auth | Queue terminal pause (`{ "reason": "..." }`) |
| `POST` | `/api/terminals/{key}/resume` | Auth | Queue terminal resume and reset circuit breaker |
| `POST` | `/api/terminals/{key}/interrupt` | Auth | Queue `PolicyGuard`-checked terminal interrupt |
| `POST` | `/api/terminals/{key}/close` | Auth | Queue `CloseGate`-checked terminal close |
| `POST` | `/api/commands/{id}/cancel` | Auth | Cancel a `pending` command in `operator_commands` |
