"""HTTP status server and authenticated operator command queue for hc-commander."""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import re
import signal
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from hc_commander import __version__
from hc_commander.config import (
    BUILTIN_INTERACTIVE_LAUNCHERS,
    CommanderConfig,
    default_state_dir,
    load_config,
)
from hc_commander.domain.keys import (
    normalize_key_delay_ms,
    normalize_key_sequence,
    normalize_keys_if_status,
)
from hc_commander.domain.models import EXIT_OK, EXIT_SIGINT, CommanderError
from hc_commander.plugins.api import PluginRegistry
from hc_commander.plugins.loader import load_plugins
from hc_commander.runtime.daemon import wake_daemon
from hc_commander.store.repo import StateRepo
from hc_commander.web.auth import (
    SESSION_COOKIE_NAME,
    AuthResult,
    authenticate_request,
    default_token_path,
    ensure_web_token,
    format_display_token_path,
    format_token_read_command,
    resolve_tailscale_owner_login,
    sign_session_cookie,
    verify_token,
)
from hc_commander.web.events import WebEventHub
from hc_commander.web.openapi import build_openapi_spec
from hc_commander.web.pty_ws import handle_terminal_ws, is_same_origin
from hc_commander.web.push import (
    default_vapid_path,
    ensure_vapid_keys,
    push_available,
    send_webpush,
)
from hc_commander.web.skills import discover_skills
from hc_commander.web.snapshot import (
    load_web_audit,
    load_web_commands,
    load_web_decisions,
    load_web_plugins,
    load_web_status,
    load_web_terminal_screen,
    load_web_terminals,
    load_web_view_data,
    load_web_views,
)
from hc_commander.web.spawn_options import (
    discover_agy_models,
    list_directory_entries,
    load_spawn_options,
)

__all__ = ["WebServerContext", "create_server", "create_servers", "main"]

_ASSETS_DIR = Path(__file__).parent / "assets"
_DECISION_ACT_RE = re.compile(r"^/api/decisions/(\d+)/act$")
_VIEW_DATA_RE = re.compile(r"^/api/views/([a-z0-9][a-z0-9-]*)$")
_PLUGIN_ACTION_RE = re.compile(
    r"^/api/plugins/([a-z0-9][a-z0-9_-]*)/actions/([a-z0-9][a-z0-9_-]*)$"
)
_TERMINAL_SCREEN_RE = re.compile(r"^/api/terminals/([^/]+)/screen$")
_TERMINAL_SEND_RE = re.compile(r"^/api/terminals/([^/]+)/send$")
_TERMINAL_KEYS_RE = re.compile(r"^/api/terminals/([^/]+)/keys$")
_TERMINAL_PAUSE_RE = re.compile(r"^/api/terminals/([^/]+)/pause$")
_TERMINAL_RESUME_RE = re.compile(r"^/api/terminals/([^/]+)/resume$")
_TERMINAL_CLOSE_RE = re.compile(r"^/api/terminals/([^/]+)/close$")
_TERMINAL_INTERRUPT_RE = re.compile(r"^/api/terminals/([^/]+)/interrupt$")
_TERMINAL_PUT_RE = re.compile(r"^/api/terminals/([^/]+)/put$")
_TERMINAL_WS_RE = re.compile(r"^/api/terminals/([^/]+)/ws$")
_COMMAND_CANCEL_RE = re.compile(r"^/api/commands/(\d+)/cancel$")
_MAX_BODY_BYTES = 64 * 1024
_MAX_PUT_BODY_BYTES = 12 * 1024 * 1024
_GZIP_MIN_BYTES = 1024
_SERVE_POLL_INTERVAL = 0.2
_WS_DRAIN_TIMEOUT = 2.0
_EXIT_GRACE_SECONDS = 2.0
_COMPRESSIBLE_PREFIXES = (
    "text/",
    "application/javascript",
    "application/json",
    "application/manifest+json",
    "image/svg+xml",
)

_STATIC_FILES: dict[str, tuple[str, str, str, dict[str, str]]] = {
    "/manifest.webmanifest": (
        "manifest.webmanifest",
        "application/manifest+json; charset=utf-8",
        "no-cache",
        {},
    ),
    "/sw.js": (
        "sw.js",
        "application/javascript; charset=utf-8",
        "no-cache",
        {"Service-Worker-Allowed": "/"},
    ),
    "/icon.svg": ("icon.svg", "image/svg+xml; charset=utf-8", "public, max-age=86400", {}),
    "/icon-192.png": ("icon-192.png", "image/png", "public, max-age=86400", {}),
    "/icon-512.png": ("icon-512.png", "image/png", "public, max-age=86400", {}),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png", "public, max-age=86400", {}),
    "/vendor/xterm.js": (
        "vendor/xterm.js",
        "application/javascript; charset=utf-8",
        "public, max-age=86400",
        {},
    ),
    "/vendor/addon-fit.js": (
        "vendor/addon-fit.js",
        "application/javascript; charset=utf-8",
        "public, max-age=86400",
        {},
    ),
    "/vendor/xterm.css": (
        "vendor/xterm.css",
        "text/css; charset=utf-8",
        "public, max-age=86400",
        {},
    ),
    "/screen-renderer.js": (
        "screen-renderer.js",
        "application/javascript; charset=utf-8",
        "no-cache",
        {},
    ),
    "/screen-renderer.css": (
        "screen-renderer.css",
        "text/css; charset=utf-8",
        "no-cache",
        {},
    ),
}


@dataclass(frozen=True)
class WebServerContext:
    """Shared read-only config and state handles bound to a web server instance."""

    config: CommanderConfig
    registry: PluginRegistry
    state_dir: Path
    session: str | None
    socket_path: str | None
    token: str
    token_path: Path = field(default_factory=default_token_path)
    vapid_path: Path = field(default_factory=default_vapid_path)
    tailscale_auth: bool = False
    tailscale_allowed_users: tuple[str, ...] = ()
    trusted_proxy_ips: tuple[str, ...] = ("127.0.0.1", "::1")
    shutdown_event: threading.Event = field(default_factory=threading.Event)
    event_hub: WebEventHub | None = None
    _active_ws_cond: threading.Condition = field(default_factory=threading.Condition)
    _active_ws_count: int = 0

    def enter_ws(self) -> None:
        with self._active_ws_cond:
            object.__setattr__(self, "_active_ws_count", self._active_ws_count + 1)

    def leave_ws(self) -> None:
        with self._active_ws_cond:
            next_count = max(0, self._active_ws_count - 1)
            object.__setattr__(self, "_active_ws_count", next_count)
            if next_count == 0:
                self._active_ws_cond.notify_all()

    def wait_ws_drained(self, timeout: float = _WS_DRAIN_TIMEOUT) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._active_ws_cond:
            while self._active_ws_count > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._active_ws_cond.wait(timeout=remaining)
            return True


class _HccHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that notifies active SSE streams on shutdown."""

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        ctx: WebServerContext,
    ) -> None:
        self.ctx = ctx
        super().__init__(server_address, handler_cls)

    def shutdown(self) -> None:
        self.ctx.shutdown_event.set()
        if self.ctx.event_hub is not None:
            self.ctx.event_hub.stop()
        super().shutdown()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Browsers routinely drop requests on reload or navigation; that is not a server fault.
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def _make_handler(ctx: WebServerContext) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _accepts_gzip(self) -> bool:
            raw = str(self.headers.get("Accept-Encoding") or "")
            for item in raw.split(","):
                parts = [p.strip() for p in item.split(";")]
                if not parts or parts[0].lower() != "gzip":
                    continue
                q_val = 1.0
                for param in parts[1:]:
                    if param.lower().startswith("q="):
                        try:
                            q_val = float(param[2:].strip())
                        except ValueError:
                            q_val = 0.0
                        break
                if q_val > 0.0:
                    return True
            return False

        def _maybe_compress(
            self,
            body: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> tuple[bytes, dict[str, str]]:
            headers = dict(extra_headers) if extra_headers else {}
            if (
                len(body) >= _GZIP_MIN_BYTES
                and content_type.startswith(_COMPRESSIBLE_PREFIXES)
                and self._accepts_gzip()
            ):
                body = gzip.compress(body, compresslevel=1)
                headers["Content-Encoding"] = "gzip"
                existing_vary = headers.get("Vary")
                if existing_vary:
                    if "accept-encoding" not in existing_vary.lower():
                        headers["Vary"] = f"{existing_vary}, Accept-Encoding"
                else:
                    headers["Vary"] = "Accept-Encoding"
            return body, headers

        def _send_json(
            self,
            status: int,
            payload: Any,
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            content_type = "application/json; charset=utf-8"
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            body, headers = self._maybe_compress(raw, content_type, extra_headers)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_asset(
            self,
            filename: str,
            content_type: str,
            cache_control: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            raw = (_ASSETS_DIR / filename).read_bytes()
            body, headers = self._maybe_compress(raw, content_type, extra_headers)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, path: Path) -> None:
            content_type = "text/html; charset=utf-8"
            raw = path.read_bytes()
            body, headers = self._maybe_compress(raw, content_type)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _notify_change(self, reason: str = "command", *, wake: bool = False) -> None:
            if wake:
                wake_daemon(ctx.state_dir)
            if ctx.event_hub is not None:
                ctx.event_hub.notify(reason)

        def _current_auth(self) -> AuthResult:
            client_ip = str(self.client_address[0]) if self.client_address else ""
            return authenticate_request(
                self.headers,
                ctx.token,
                client_ip=client_ip,
                tailscale_auth=ctx.tailscale_auth,
                tailscale_allowed_users=ctx.tailscale_allowed_users,
                trusted_proxy_ips=ctx.trusted_proxy_ips,
            )

        def _read_json_body(self, *, max_bytes: int = _MAX_BODY_BYTES) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError:
                return {}
            if length <= 0:
                return {}
            if length > max_bytes:
                raise ValueError("request body too large")
            raw = self.rfile.read(length)
            self._body_consumed = True
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("request body must be a JSON object")
            return parsed

        def _discard_unread_body(self) -> None:
            """Drop a request body no route read, so keep-alive does not parse it as a request."""
            if self._body_consumed:
                return
            try:
                remaining = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.close_connection = True
                return
            if remaining > _MAX_PUT_BODY_BYTES:
                self.close_connection = True
                return
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 64 * 1024))
                if not chunk:
                    self.close_connection = True
                    return
                remaining -= len(chunk)

        def _require_same_origin(self) -> bool:
            """Reject other sites' pages, which could otherwise use the browser's session."""
            if is_same_origin(self.headers):
                return True
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "error": {
                        "code": "CROSS_ORIGIN",
                        "message": "this action is limited to hcc-web's own pages",
                    },
                },
            )
            return False

        def _require_auth(self) -> AuthResult | None:
            auth = self._current_auth()
            if auth.authenticated:
                return auth
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "valid token required"}},
            )
            return None

        def _handle_sse(self) -> None:
            hub = ctx.event_hub
            if hub is None:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "error": {"code": "SSE_UNAVAILABLE", "message": "event hub off"}},
                )
                return
            hub.ensure_started()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True

            seq = hub.current_seq
            try:
                first_payload = json.dumps({"seq": seq})
                self.wfile.write(f"event: connected\ndata: {first_payload}\n\n".encode())
                self.wfile.flush()
                while not ctx.shutdown_event.is_set():
                    next_seq, reason, changed = hub.wait_for_change(seq, timeout=15.0)
                    if ctx.shutdown_event.is_set():
                        break
                    if changed:
                        seq = next_seq
                        ev_payload = json.dumps({"seq": seq, "reason": reason})
                        self.wfile.write(f"event: change\ndata: {ev_payload}\n\n".encode())
                    else:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/":
                self._send_html(_ASSETS_DIR / "index.html")
                return
            if path == "/api-docs":
                self._send_html(_ASSETS_DIR / "api-docs.html")
                return
            static_spec = _STATIC_FILES.get(path)
            if static_spec is not None:
                filename, content_type, cache_control, extra_hdrs = static_spec
                self._send_asset(filename, content_type, cache_control, extra_hdrs)
                return
            if path == "/openapi.json":
                self._send_json(HTTPStatus.OK, build_openapi_spec(__version__))
                return
            if path == "/healthz":
                self._send_json(HTTPStatus.OK, {"ok": True, "version": __version__})
                return
            if path == "/api/events":
                self._handle_sse()
                return
            if path == "/api/push/vapid-public-key":
                sub_count = 0
                db_path = ctx.state_dir / "state.db"
                if db_path.exists():
                    with StateRepo(db_path, readonly=True) as ro:
                        sub_count = len(ro.list_push_subscriptions())
                if not push_available():
                    self._send_json(
                        HTTPStatus.OK,
                        {"available": False, "public_key": None, "subscribed_count": sub_count},
                    )
                    return
                try:
                    vapid = ensure_vapid_keys(ctx.vapid_path)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "available": True,
                            "public_key": vapid.public_key_b64url,
                            "subscribed_count": sub_count,
                        },
                    )
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "available": False,
                            "public_key": None,
                            "subscribed_count": sub_count,
                            "error": str(exc),
                        },
                    )
                return
            m_ws = _TERMINAL_WS_RE.match(path)
            if m_ws:
                tkey = unquote(m_ws.group(1))
                observe = qs.get("observe", ["0"])[0].lower() in ("1", "true", "yes")
                if not self._require_same_origin():
                    return
                if not observe:
                    auth = self._require_auth()
                    if auth is None:
                        return
                    db_path = ctx.state_dir / "state.db"
                    if db_path.exists():
                        with StateRepo(db_path) as repo:
                            repo.append_audit(
                                actor=auth.actor,
                                action="pty_attach",
                                outcome="ok",
                                terminal_key=tkey,
                            )
                ctx.enter_ws()
                try:
                    handle_terminal_ws(
                        self,
                        terminal_key=tkey,
                        session=ctx.session,
                        socket_path=ctx.socket_path,
                        observe=observe,
                        shutdown_event=ctx.shutdown_event,
                    )
                finally:
                    ctx.leave_ws()
                return
            if path == "/api/skills":
                raw_cwd = qs.get("cwd", [""])[0].strip() or None
                raw_tkey = qs.get("terminal_key", [""])[0].strip() or None
                self._send_json(
                    HTTPStatus.OK,
                    discover_skills(
                        cwd=raw_cwd,
                        terminal_key=raw_tkey,
                        session=ctx.session,
                        socket_path=ctx.socket_path,
                    ),
                )
                return
            if path == "/api/launchers":
                names = set(BUILTIN_INTERACTIVE_LAUNCHERS.keys())
                names.update(ctx.registry.launchers.keys())
                if ctx.config.core.default_launcher:
                    names.add(ctx.config.core.default_launcher)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "default": ctx.config.core.default_launcher,
                        "launchers": sorted(names),
                    },
                )
                return
            if path == "/api/spawn/options":
                auth = self._require_auth()
                if auth is None:
                    return
                self._send_json(
                    HTTPStatus.OK,
                    load_spawn_options(
                        ctx.config,
                        ctx.registry,
                        state_dir=ctx.state_dir,
                        session=ctx.session,
                        socket_path=ctx.socket_path,
                    ),
                )
                return
            if path == "/api/fs/list":
                auth = self._require_auth()
                if auth is None:
                    return
                raw_path = qs.get("path", [""])[0].strip() or None
                include_hidden = qs.get("hidden", ["0"])[0].lower() in ("1", "true", "yes")
                try:
                    payload = list_directory_entries(raw_path, include_hidden=include_hidden)
                except CommanderError as exc:
                    if exc.code == "NOT_FOUND":
                        status = HTTPStatus.NOT_FOUND
                    elif exc.code == "PERMISSION_DENIED":
                        status = HTTPStatus.FORBIDDEN
                    else:
                        status = HTTPStatus.BAD_REQUEST
                    self._send_json(
                        status,
                        {"ok": False, "error": {"code": exc.code, "message": exc.message}},
                    )
                    return
                self._send_json(HTTPStatus.OK, payload)
                return
            if path == "/api/auth/status":
                display_path = format_display_token_path(ctx.token_path)
                auth = self._current_auth()
                methods = ["cookie", "bearer"]
                if ctx.tailscale_auth:
                    methods.append("tailscale")
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "authenticated": auth.authenticated,
                        "auth_method": auth.method or None,
                        "user": (
                            {"login": auth.user_login, "name": auth.user_name}
                            if auth.method == "tailscale"
                            else None
                        ),
                        "tailscale_auth_enabled": ctx.tailscale_auth,
                        "token_path": display_path,
                        "token_command": format_token_read_command(display_path),
                        "auth_methods": methods,
                        "cookie_name": SESSION_COOKIE_NAME,
                    },
                )
                return
            if path == "/api/status":
                self._send_json(
                    HTTPStatus.OK,
                    load_web_status(
                        ctx.config,
                        ctx.registry,
                        state_dir=ctx.state_dir,
                        session=ctx.session,
                        socket_path=ctx.socket_path,
                    ),
                )
                return
            m_screen = _TERMINAL_SCREEN_RE.match(path)
            if m_screen:
                tkey = unquote(m_screen.group(1))
                raw_lines = qs.get("lines", ["120"])[0]
                render = qs.get("render", ["raw"])[0]
                raw_max_turns = qs.get("max_turns", ["80"])[0]
                try:
                    lines = int(raw_lines)
                except ValueError:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "BAD_REQUEST",
                                "message": "lines must be an integer",
                            },
                        },
                    )
                    return
                if render not in {"raw", "auto", "screen"}:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "BAD_REQUEST",
                                "message": "render must be raw, auto, or screen",
                            },
                        },
                    )
                    return
                try:
                    max_turns = int(raw_max_turns)
                except ValueError:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "BAD_REQUEST",
                                "message": "max_turns must be an integer",
                            },
                        },
                    )
                    return
                try:
                    screen_kwargs: dict[str, Any] = {
                        "session": ctx.session,
                        "socket_path": ctx.socket_path,
                        "lines": lines,
                    }
                    if render != "raw":
                        screen_kwargs["render"] = render
                    if max_turns != 80:
                        screen_kwargs["max_turns"] = max_turns
                    inm = (self.headers.get("If-None-Match") or "").strip()
                    if inm:
                        screen_kwargs["if_none_match"] = inm
                    payload = load_web_terminal_screen(tkey, **screen_kwargs)
                except CommanderError as exc:
                    if exc.code == "HC_NOT_FOUND":
                        status = HTTPStatus.NOT_FOUND
                    elif exc.transient:
                        status = HTTPStatus.SERVICE_UNAVAILABLE
                    else:
                        status = HTTPStatus.BAD_REQUEST
                    self._send_json(
                        status,
                        {"ok": False, "error": {"code": exc.code, "message": exc.message}},
                    )
                    return
                etag = payload.pop("etag", None)
                if payload.get("not_modified"):
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self.send_header("Cache-Control", "no-store")
                    if etag:
                        self.send_header("ETag", str(etag))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_json(
                    HTTPStatus.OK,
                    payload,
                    extra_headers={"ETag": str(etag)} if etag else None,
                )
                return
            if path == "/api/terminals":
                self._send_json(
                    HTTPStatus.OK,
                    load_web_terminals(
                        ctx.config,
                        ctx.registry,
                        state_dir=ctx.state_dir,
                        session=ctx.session,
                        socket_path=ctx.socket_path,
                    ),
                )
                return
            if path == "/api/decisions":
                status_filter = qs.get("status", ["open"])[0]
                self._send_json(
                    HTTPStatus.OK,
                    load_web_decisions(state_dir=ctx.state_dir, status=status_filter),
                )
                return
            if path == "/api/commands":
                status_filter = qs.get("status", [None])[0]
                self._send_json(
                    HTTPStatus.OK,
                    load_web_commands(state_dir=ctx.state_dir, status=status_filter),
                )
                return
            if path == "/api/audit":
                self._send_json(HTTPStatus.OK, load_web_audit(state_dir=ctx.state_dir))
                return
            if path == "/api/plugins":
                self._send_json(HTTPStatus.OK, load_web_plugins(ctx.registry))
                return
            if path == "/api/views":
                self._send_json(HTTPStatus.OK, {"views": load_web_views(ctx.registry)})
                return
            m_view = _VIEW_DATA_RE.match(path)
            if m_view:
                view_id = m_view.group(1)
                params = {k: vals[0] for k, vals in qs.items() if vals}
                payload = load_web_view_data(
                    view_id,
                    ctx.config,
                    ctx.registry,
                    state_dir=ctx.state_dir,
                    session=ctx.session,
                    socket_path=ctx.socket_path,
                    params=params,
                )
                if payload is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {
                            "ok": False,
                            "error": {"code": "NOT_FOUND", "message": f"unknown view: {view_id}"},
                        },
                    )
                    return
                self._send_json(HTTPStatus.OK, payload)
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": {"code": "NOT_FOUND", "message": f"unknown route: {path}"}},
            )

        def do_POST(self) -> None:  # noqa: N802
            self._body_consumed = False
            if self._require_same_origin():
                self._route_post()
            self._discard_unread_body()

        def _route_post(self) -> None:
            path = urlparse(self.path).path
            if path == "/api/auth/login":
                try:
                    body = self._read_json_body()
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": {"code": "BAD_REQUEST", "message": str(exc)}},
                    )
                    return
                candidate = str(body.get("token", ""))
                if not candidate.strip():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "EMPTY_TOKEN",
                                "message": "write token is required",
                            },
                        },
                    )
                    return
                if not verify_token(candidate, ctx.token):
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED,
                        {
                            "ok": False,
                            "error": {"code": "UNAUTHORIZED", "message": "invalid write token"},
                        },
                    )
                    return
                sig = sign_session_cookie(ctx.token)
                cookie = f"{SESSION_COOKIE_NAME}={sig}; Path=/; HttpOnly; SameSite=Lax"
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "authenticated": True},
                    extra_headers={"Set-Cookie": cookie},
                )
                return

            if path == "/api/auth/logout":
                cookie = f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "authenticated": False},
                    extra_headers={"Set-Cookie": cookie},
                )
                return

            auth = self._require_auth()
            if auth is None:
                return

            max_bytes = _MAX_PUT_BODY_BYTES if _TERMINAL_PUT_RE.match(path) else _MAX_BODY_BYTES
            try:
                body = self._read_json_body(max_bytes=max_bytes)
            except Exception as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": {"code": "BAD_REQUEST", "message": str(exc)}},
                )
                return

            db_path = ctx.state_dir / "state.db"

            if path == "/api/push/subscribe":
                if not push_available():
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {
                            "ok": False,
                            "error": {
                                "code": "PUSH_UNAVAILABLE",
                                "message": "cryptography is not installed",
                            },
                        },
                    )
                    return
                endpoint = str(body.get("endpoint", "")).strip()
                keys = body.get("keys")
                p256dh = str(keys.get("p256dh", "")).strip() if isinstance(keys, dict) else ""
                auth_secret = str(keys.get("auth", "")).strip() if isinstance(keys, dict) else ""
                valid_ep = endpoint.startswith("https://") or endpoint.startswith(
                    ("http://localhost", "http://127.0.0.1")
                )
                if not valid_ep or not p256dh or not auth_secret:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "INVALID_SUBSCRIPTION",
                                "message": "valid push endpoint, p256dh, and auth keys required",
                            },
                        },
                    )
                    return
                ensure_vapid_keys(ctx.vapid_path)
                ua = str(self.headers.get("User-Agent", ""))[:200]
                with StateRepo(db_path) as repo:
                    repo.upsert_push_subscription(
                        endpoint, p256dh, auth_secret, actor=auth.actor, user_agent=ua
                    )
                    count = len(repo.list_push_subscriptions())
                self._send_json(HTTPStatus.OK, {"ok": True, "subscribed_count": count})
                return

            if path == "/api/push/unsubscribe":
                endpoint = str(body.get("endpoint", "")).strip()
                if not endpoint:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {"code": "EMPTY_ENDPOINT", "message": "endpoint is required"},
                        },
                    )
                    return
                with StateRepo(db_path) as repo:
                    removed = repo.delete_push_subscription(endpoint)
                    count = len(repo.list_push_subscriptions())
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "removed": removed, "subscribed_count": count},
                )
                return

            if path == "/api/push/test":
                if not push_available():
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {
                            "ok": False,
                            "error": {
                                "code": "PUSH_UNAVAILABLE",
                                "message": "cryptography is not installed",
                            },
                        },
                    )
                    return
                vapid = ensure_vapid_keys(ctx.vapid_path)
                with StateRepo(db_path) as repo:
                    subs = repo.list_push_subscriptions()
                    sent = 0
                    failed = 0
                    results: list[dict[str, Any]] = []
                    for sub in subs:
                        ep = str(sub["endpoint"])
                        ok, code, err = send_webpush(
                            ep,
                            str(sub["p256dh"]),
                            str(sub["auth"]),
                            {
                                "title": "hc-commander test notification",
                                "body": "Web Push delivery is working.",
                                "tag": "hcc-test",
                                "url": "/",
                            },
                            vapid,
                        )
                        if ok:
                            sent += 1
                            results.append({"ok": True, "status": code})
                        else:
                            failed += 1
                            if code in (404, 410):
                                repo.delete_push_subscription(ep)
                            else:
                                repo.mark_push_error(ep, err or f"HTTP {code}")
                            results.append({"ok": False, "status": code, "error": err})
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "sent": sent, "failed": failed, "results": results},
                )
                return

            if path == "/api/auto/mode":
                mode = str(body.get("mode", "")).strip()
                if mode not in ("auto", "watch_only", "off"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "INVALID_MODE",
                                "message": "mode must be one of: auto, watch_only, off",
                            },
                        },
                    )
                    return
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor=auth.actor,
                        terminal_key="__daemon__",
                        action="auto_mode",
                        payload={"mode": mode},
                    )
                self._notify_change("command", wake=True)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status, "mode": mode},
                )
                return

            if path == "/api/terminals/spawn":
                group = str(body.get("group", "")).strip()
                if not group:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "EMPTY_GROUP",
                                "message": "group is required",
                            },
                        },
                    )
                    return
                on_existing = str(body.get("on_existing") or "fail").strip()
                if on_existing not in ("fail", "reuse", "new"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "INVALID_ON_EXISTING",
                                "message": "on_existing must be fail, reuse, or new",
                            },
                        },
                    )
                    return
                spawn_payload: dict[str, Any] = {
                    "group": group,
                    "role": str(body.get("role") or "lead").strip() or "lead",
                    "on_existing": on_existing,
                }
                if bool(body.get("create_cwd", False)):
                    spawn_payload["create_cwd"] = True
                for opt_key in ("cwd", "name", "launcher", "template", "model", "effort", "prompt"):
                    val = body.get(opt_key)
                    if isinstance(val, str) and val.strip():
                        spawn_payload[opt_key] = val.strip() if opt_key != "prompt" else val
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor=auth.actor,
                        terminal_key=f"group:{group}",
                        expected_group=group,
                        action="spawn",
                        payload=spawn_payload,
                    )
                self._notify_change("command", wake=True)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status},
                )
                return

            m_plugin_act = _PLUGIN_ACTION_RE.match(path)
            if m_plugin_act:
                plugin_id = m_plugin_act.group(1)
                action_id = m_plugin_act.group(2)
                if (plugin_id, action_id) not in ctx.registry.action_handlers:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {
                            "ok": False,
                            "error": {
                                "code": "UNKNOWN_PLUGIN_ACTION",
                                "message": f"unknown plugin action: {plugin_id}:{action_id}",
                            },
                        },
                    )
                    return
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor=auth.actor,
                        terminal_key=f"plugin:{plugin_id}:{action_id}",
                        action="plugin_action",
                        payload={
                            "plugin_id": plugin_id,
                            "action_id": action_id,
                            "params": body,
                        },
                    )
                self._notify_change("command", wake=True)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status},
                )
                return

            m_dec = _DECISION_ACT_RE.match(path)
            if m_dec:
                dec_id = int(m_dec.group(1))
                raw_action = str(body.get("action", ""))
                message = str(body.get("message", "")).strip()
                if raw_action not in ("accept_recommended", "custom_reply", "resolve_only"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "INVALID_ACTION",
                                "message": f"unsupported action: {raw_action}",
                            },
                        },
                    )
                    return
                with StateRepo(db_path) as repo:
                    decisions = repo.list_decisions(status=None)
                    target_dec = next((d for d in decisions if d.id == dec_id), None)
                    if target_dec is None:
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {
                                "ok": False,
                                "error": {"code": "NOT_FOUND", "message": "decision not found"},
                            },
                        )
                        return
                    if raw_action == "resolve_only":
                        cmd = repo.enqueue_command(
                            actor=auth.actor,
                            terminal_key=target_dec.terminal_key,
                            expected_group=target_dec.group_key,
                            action="decision_resolve",
                            payload={"decision_id": dec_id, "note": message or "resolved via web"},
                        )
                    else:
                        if not target_dec.terminal_key.strip():
                            self._send_json(
                                HTTPStatus.BAD_REQUEST,
                                {
                                    "ok": False,
                                    "error": {
                                        "code": "NO_TARGET_TERMINAL",
                                        "message": "decision is not linked to a terminal; "
                                        "use resolve_only",
                                    },
                                },
                            )
                            return
                        if raw_action == "accept_recommended":
                            text = message or target_dec.reply_prompt.strip()
                            if not text:
                                self._send_json(
                                    HTTPStatus.BAD_REQUEST,
                                    {
                                        "ok": False,
                                        "error": {
                                            "code": "NO_REPLY_PROMPT",
                                            "message": "decision has no suggested agent reply "
                                            "(reply_prompt); use custom_reply with message or "
                                            "resolve_only",
                                        },
                                    },
                                )
                                return
                        else:
                            text = message
                            if not text:
                                self._send_json(
                                    HTTPStatus.BAD_REQUEST,
                                    {
                                        "ok": False,
                                        "error": {
                                            "code": "EMPTY_MESSAGE",
                                            "message": "reply message is required",
                                        },
                                    },
                                )
                                return
                        queue_action = (
                            "decision_accept"
                            if raw_action == "accept_recommended"
                            else "decision_reply"
                        )
                        dec_payload: dict[str, Any] = {
                            "decision_id": dec_id,
                            "text": text,
                            "operator_direct": True,
                            "source": "web",
                            "auth_method": auth.method,
                        }
                        if body.get("confirmed") is True or body.get("confirm_merge") is True:
                            dec_payload["operator_confirmed"] = True
                        if body.get("force") is True:
                            dec_payload["force"] = True
                        if (
                            body.get("override_mutex") is True
                            or body.get("override_pr_flow") is True
                        ):
                            dec_payload["override_mutex"] = True
                        cmd = repo.enqueue_command(
                            actor=auth.actor,
                            terminal_key=target_dec.terminal_key,
                            expected_group=target_dec.group_key,
                            action=queue_action,
                            payload=dec_payload,
                        )
                self._notify_change("command", wake=True)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status},
                )
                return

            m_send = _TERMINAL_SEND_RE.match(path)
            if m_send:
                tkey = unquote(m_send.group(1))
                text = str(body.get("text", "")).strip()
                if not text:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "EMPTY_MESSAGE",
                                "message": "text is required",
                            },
                        },
                    )
                    return
                raw_group = body.get("expected_group")
                expected_group = raw_group if isinstance(raw_group, str) and raw_group else None
                force = bool(body.get("force", False))
                send_payload: dict[str, Any] = {
                    "text": text,
                    "force": force,
                    "operator_direct": True,
                    "source": "web",
                    "auth_method": auth.method,
                }
                if body.get("confirmed") is True or body.get("confirm_merge") is True:
                    send_payload["operator_confirmed"] = True
                if body.get("override_mutex") is True or body.get("override_pr_flow") is True:
                    send_payload["override_mutex"] = True
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor=auth.actor,
                        terminal_key=tkey,
                        expected_group=expected_group,
                        action="send",
                        payload=send_payload,
                    )
                self._notify_change("command", wake=True)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status},
                )
                return

            m_keys = _TERMINAL_KEYS_RE.match(path)
            if m_keys:
                tkey = unquote(m_keys.group(1))
                try:
                    cleaned_keys = normalize_key_sequence(body.get("keys"))
                    delay_ms = normalize_key_delay_ms(body.get("delay_ms"))
                    if_status = normalize_keys_if_status(body.get("if_status"))
                except CommanderError as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": exc.code,
                                "message": exc.message,
                            },
                        },
                    )
                    return
                raw_group = body.get("expected_group")
                expected_group = raw_group if isinstance(raw_group, str) and raw_group else None
                force = bool(body.get("force", False))
                keys_payload: dict[str, Any] = {
                    "keys": cleaned_keys,
                    "operator_direct": True,
                    "source": "web",
                    "auth_method": auth.method,
                }
                if delay_ms > 0:
                    keys_payload["delay_ms"] = delay_ms
                if if_status is not None:
                    keys_payload["if_status"] = if_status
                if force:
                    keys_payload["force"] = True
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor=auth.actor,
                        terminal_key=tkey,
                        expected_group=expected_group,
                        action="keys",
                        payload=keys_payload,
                    )
                self._notify_change("command", wake=True)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status},
                )
                return

            m_pause = _TERMINAL_PAUSE_RE.match(path)
            if m_pause:
                tkey = unquote(m_pause.group(1))
                reason = str(body.get("reason", "paused via web"))
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor=auth.actor,
                        terminal_key=tkey,
                        action="pause",
                        payload={"reason": reason},
                    )
                self._notify_change("command", wake=True)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status},
                )
                return

            m_resume = _TERMINAL_RESUME_RE.match(path)
            if m_resume:
                tkey = unquote(m_resume.group(1))
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor=auth.actor,
                        terminal_key=tkey,
                        action="resume",
                        payload={},
                    )
                self._notify_change("command", wake=True)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status},
                )
                return

            m_close = _TERMINAL_CLOSE_RE.match(path)
            if m_close:
                tkey = unquote(m_close.group(1))
                raw_group = body.get("expected_group")
                expected_group = raw_group if isinstance(raw_group, str) and raw_group else None
                force = bool(body.get("force", False))
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor=auth.actor,
                        terminal_key=tkey,
                        expected_group=expected_group,
                        action="close",
                        payload={"force": force},
                    )
                self._notify_change("command", wake=True)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status},
                )
                return

            m_interrupt = _TERMINAL_INTERRUPT_RE.match(path)
            if m_interrupt:
                tkey = unquote(m_interrupt.group(1))
                raw_group = body.get("expected_group")
                expected_group = raw_group if isinstance(raw_group, str) and raw_group else None
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor=auth.actor,
                        terminal_key=tkey,
                        expected_group=expected_group,
                        action="interrupt",
                        payload={},
                    )
                self._notify_change("command", wake=True)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status},
                )
                return

            m_put = _TERMINAL_PUT_RE.match(path)
            if m_put:
                tkey = unquote(m_put.group(1))
                raw_name = str(body.get("name", "")).strip()
                safe_name = Path(raw_name).name if raw_name else ""
                if (
                    not safe_name
                    or safe_name != raw_name
                    or safe_name in (".", "..")
                    or "/" in raw_name
                    or "\\" in raw_name
                    or len(safe_name) > 128
                ):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "INVALID_FILENAME",
                                "message": "valid base filename is required",
                            },
                        },
                    )
                    return
                raw_b64 = str(body.get("data_base64", "")).strip()
                try:
                    raw_bytes = base64.b64decode(raw_b64, validate=True)
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "INVALID_DATA",
                                "message": "data_base64 must be valid base64",
                            },
                        },
                    )
                    return
                if not raw_bytes or len(raw_bytes) > 8 * 1024 * 1024:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "INVALID_SIZE",
                                "message": "file size must be between 1 byte and 8 MiB",
                            },
                        },
                    )
                    return
                uploads_dir = ctx.state_dir / "uploads"
                uploads_dir.mkdir(parents=True, exist_ok=True)
                staged_path = uploads_dir / f"{uuid.uuid4().hex}-{safe_name}"
                fd = os.open(str(staged_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    os.write(fd, raw_bytes)
                finally:
                    os.close(fd)
                raw_group = body.get("expected_group")
                expected_group = raw_group if isinstance(raw_group, str) and raw_group else None
                send_prompt = str(body.get("send_prompt", "") or "").strip()
                put_payload: dict[str, Any] = {
                    "file_path": str(staged_path),
                    "name": safe_name,
                    "send_prompt": send_prompt,
                    "operator_direct": True,
                    "source": "web",
                    "auth_method": auth.method,
                }
                if body.get("confirmed") is True or body.get("confirm_merge") is True:
                    put_payload["operator_confirmed"] = True
                if body.get("override_mutex") is True or body.get("override_pr_flow") is True:
                    put_payload["override_mutex"] = True
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor=auth.actor,
                        terminal_key=tkey,
                        expected_group=expected_group,
                        action="put",
                        payload=put_payload,
                    )
                self._notify_change("command", wake=True)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "command_id": cmd.id,
                        "status": cmd.status,
                        "name": safe_name,
                        "bytes": len(raw_bytes),
                    },
                )
                return

            m_cancel = _COMMAND_CANCEL_RE.match(path)
            if m_cancel:
                cmd_id = int(m_cancel.group(1))
                with StateRepo(db_path) as repo:
                    pending = repo.list_commands(status="pending", limit=200)
                    match = next((c for c in pending if c.id == cmd_id), None)
                    if match is None:
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {
                                "ok": False,
                                "error": {
                                    "code": "NOT_FOUND",
                                    "message": "pending command not found",
                                },
                            },
                        )
                        return
                    updated = repo.mark_command(cmd_id, "cancelled", error="cancelled via web")
                self._notify_change("command")
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": updated.id, "status": updated.status},
                )
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": {"code": "NOT_FOUND", "message": f"unknown route: {path}"}},
            )

    return Handler


def _parse_bind_hosts(raw_host: str) -> list[str]:
    hosts: list[str] = []
    seen: set[str] = set()
    for part in raw_host.split(","):
        cleaned = part.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            hosts.append(cleaned)
    return hosts or ["0.0.0.0"]


def create_servers(
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    host: str | None = None,
    port: int | None = None,
    session: str | None = None,
    socket_path: str | None = None,
    state_dir: Path | None = None,
    token_path: Path | None = None,
    vapid_path: Path | None = None,
    tailscale_auth: bool | None = None,
    tailscale_allowed_users: Sequence[str] | None = None,
    trusted_proxy_ips: Sequence[str] | None = None,
) -> list[ThreadingHTTPServer]:
    """Create one or more ThreadingHTTPServer listeners sharing one WebServerContext."""
    raw_host = host if host is not None else config.web.host
    bind_hosts = _parse_bind_hosts(raw_host)
    bind_port = port if port is not None else config.web.port
    resolved_state = state_dir if state_dir is not None else default_state_dir()
    resolved_token_path = token_path if token_path is not None else default_token_path()
    resolved_vapid_path = vapid_path if vapid_path is not None else default_vapid_path()
    token = ensure_web_token(resolved_token_path)

    ts_auth = config.web.tailscale_auth if tailscale_auth is None else tailscale_auth
    if tailscale_allowed_users is not None:
        allowed = tuple(u.strip().lower() for u in tailscale_allowed_users if u.strip())
    else:
        allowed = tuple(u.strip().lower() for u in config.web.tailscale_allowed_users if u.strip())
    if ts_auth and not allowed:
        owner = resolve_tailscale_owner_login()
        allowed = (owner,) if owner else ()

    proxies = (
        tuple(trusted_proxy_ips)
        if trusted_proxy_ips is not None
        else tuple(config.web.trusted_proxy_ips)
    )
    event_hub = WebEventHub(resolved_state, session=session, socket_path=socket_path)
    ctx = WebServerContext(
        config=config,
        registry=registry,
        state_dir=resolved_state,
        session=session,
        socket_path=socket_path,
        token=token,
        token_path=resolved_token_path,
        vapid_path=resolved_vapid_path,
        tailscale_auth=ts_auth,
        tailscale_allowed_users=allowed,
        trusted_proxy_ips=proxies,
        event_hub=event_hub,
    )
    handler_cls = _make_handler(ctx)
    servers: list[ThreadingHTTPServer] = []
    try:
        for bind_host in bind_hosts:
            try:
                srv = _HccHTTPServer((bind_host, bind_port), handler_cls, ctx)
            except OSError as exc:
                raise CommanderError(
                    "WEB_BIND_FAILED",
                    f"cannot listen on {bind_host}:{bind_port}: {exc.strerror or exc}",
                    fix="Stop the program using that port or pick another one. `tailscale serve` "
                    "on the same port also blocks 0.0.0.0; bind specific addresses instead, "
                    "for example --host 127.0.0.1,192.168.4.2.",
                ) from exc
            srv.daemon_threads = True
            servers.append(srv)
    except Exception:
        for srv in servers:
            srv.server_close()
        raise
    return servers


def create_server(
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    host: str | None = None,
    port: int | None = None,
    session: str | None = None,
    socket_path: str | None = None,
    state_dir: Path | None = None,
    token_path: Path | None = None,
    vapid_path: Path | None = None,
    tailscale_auth: bool | None = None,
    tailscale_allowed_users: Sequence[str] | None = None,
    trusted_proxy_ips: Sequence[str] | None = None,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer ready to serve forever."""
    return create_servers(
        config,
        registry,
        host=host,
        port=port,
        session=session,
        socket_path=socket_path,
        state_dir=state_dir,
        token_path=token_path,
        vapid_path=vapid_path,
        tailscale_auth=tailscale_auth,
        tailscale_allowed_users=tailscale_allowed_users,
        trusted_proxy_ips=trusted_proxy_ips,
    )[0]


def _arm_exit_watchdog(
    exit_code: int,
    *,
    grace_seconds: float = _EXIT_GRACE_SECONDS,
    exit_fn: Callable[[int], Any] = os._exit,
) -> threading.Timer:
    """Force-exit if interpreter atexit hooks (e.g. plugin ThreadPoolExecutor) stall."""

    def _force_exit() -> None:
        try:
            os.write(2, b"hcc-web: forced exit after shutdown grace period\n")
        except OSError:
            pass
        exit_fn(exit_code)

    timer = threading.Timer(max(0.0, grace_seconds), _force_exit)
    timer.daemon = True
    timer.name = "hcc-web-exit-watchdog"
    timer.start()
    return timer


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="hcc-web", description="hc-commander status web server")
    parser.add_argument(
        "--host",
        default=None,
        help="Bind address or comma-separated addresses (e.g., 127.0.0.1,192.168.4.2)",
    )
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: 8779)")
    parser.add_argument("--session", default=None, help="herdr-core session name")
    parser.add_argument("--socket", dest="socket_path", default=None, help="hc socket path")
    parser.add_argument("--config", dest="config_path", default=None, help="config.toml path")
    parser.add_argument("--token-path", default=None, help="write-token file path")
    parser.add_argument(
        "--tailscale-auth",
        action="store_true",
        default=None,
        help="Trust Tailscale-User-Login from configured trusted proxies",
    )
    args = parser.parse_args(argv)

    cfg_path = Path(args.config_path).expanduser() if args.config_path else None
    config = load_config(cfg_path)
    registry = load_plugins(config)
    tok_path = Path(args.token_path).expanduser() if args.token_path else default_token_path()
    try:
        servers = create_servers(
            config,
            registry,
            host=args.host,
            port=args.port,
            session=args.session,
            socket_path=args.socket_path,
            token_path=tok_path,
            tailscale_auth=args.tailscale_auth,
        )
    except CommanderError as exc:
        sys.stderr.write(f"hcc-web: {exc.message}\n{exc.fix}\n")
        raise SystemExit(exc.exit_code) from None

    shutdown_lock = threading.Lock()
    shut_down_servers: set[int] = set()
    stopped = False

    def _shutdown_all() -> None:
        for srv in servers:
            srv.ctx.shutdown_event.set()
            if srv.ctx.event_hub is not None:
                srv.ctx.event_hub.stop()
        with shutdown_lock:
            pending = [srv for srv in servers if id(srv) not in shut_down_servers]
            for srv in pending:
                shut_down_servers.add(id(srv))
        threads: list[threading.Thread] = []
        for srv in pending:
            t = threading.Thread(target=srv.shutdown, daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join(timeout=2.0)

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stopped
        if stopped:
            return
        stopped = True
        os.write(2, f"hcc-web received signal {signum}, shutting down\n".encode())
        threading.Thread(target=_shutdown_all, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    for srv in servers:
        bind_host, bind_port = srv.server_address[:2]
        sys.stderr.write(f"hcc-web listening on http://{bind_host}:{bind_port}/\n")
    sys.stderr.write(f"hcc-web write token: {format_display_token_path(tok_path)}\n")
    sys.stderr.flush()

    threading.Thread(
        target=discover_agy_models,
        daemon=True,
        name="hcc-web-warm-models",
    ).start()

    extra_threads: list[threading.Thread] = []
    for srv in servers[1:]:
        t = threading.Thread(
            target=srv.serve_forever,
            kwargs={"poll_interval": _SERVE_POLL_INTERVAL},
            daemon=True,
        )
        t.start()
        extra_threads.append(t)

    exit_code = EXIT_OK
    try:
        servers[0].serve_forever(poll_interval=_SERVE_POLL_INTERVAL)
    except KeyboardInterrupt:
        exit_code = EXIT_SIGINT
    finally:
        _shutdown_all()
        for t in extra_threads:
            t.join(timeout=2.0)
        for srv in servers:
            srv.server_close()
        servers[0].ctx.wait_ws_drained(timeout=_WS_DRAIN_TIMEOUT)
        sys.stdout.flush()
        sys.stderr.flush()
    _arm_exit_watchdog(exit_code, grace_seconds=_EXIT_GRACE_SECONDS)
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
