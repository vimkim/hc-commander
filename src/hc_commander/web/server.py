"""HTTP status server and authenticated operator command queue for hc-commander."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from hc_commander import __version__
from hc_commander.config import CommanderConfig, default_state_dir, load_config
from hc_commander.domain.models import EXIT_OK, EXIT_SIGINT, CommanderError
from hc_commander.plugins.api import PluginRegistry
from hc_commander.plugins.loader import load_plugins
from hc_commander.store.repo import StateRepo
from hc_commander.web.auth import (
    SESSION_COOKIE_NAME,
    default_token_path,
    ensure_web_token,
    format_display_token_path,
    format_token_read_command,
    is_authorized,
    sign_session_cookie,
    verify_token,
)
from hc_commander.web.openapi import build_openapi_spec
from hc_commander.web.snapshot import (
    load_web_audit,
    load_web_commands,
    load_web_decisions,
    load_web_plugins,
    load_web_status,
    load_web_terminal_screen,
    load_web_terminals,
)

__all__ = ["WebServerContext", "create_server", "main"]

_ASSETS_DIR = Path(__file__).parent / "assets"
_DECISION_ACT_RE = re.compile(r"^/api/decisions/(\d+)/act$")
_TERMINAL_SCREEN_RE = re.compile(r"^/api/terminals/([^/]+)/screen$")
_TERMINAL_SEND_RE = re.compile(r"^/api/terminals/([^/]+)/send$")
_TERMINAL_KEYS_RE = re.compile(r"^/api/terminals/([^/]+)/keys$")
_TERMINAL_PAUSE_RE = re.compile(r"^/api/terminals/([^/]+)/pause$")
_TERMINAL_RESUME_RE = re.compile(r"^/api/terminals/([^/]+)/resume$")
_COMMAND_CANCEL_RE = re.compile(r"^/api/commands/(\d+)/cancel$")
_MAX_BODY_BYTES = 64 * 1024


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


def _make_handler(ctx: WebServerContext) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(
            self,
            status: int,
            payload: Any,
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, path: Path) -> None:
            body = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError:
                return {}
            if length <= 0:
                return {}
            if length > _MAX_BODY_BYTES:
                raise ValueError("request body too large")
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("request body must be a JSON object")
            return parsed

        def _require_auth(self) -> bool:
            if is_authorized(self.headers, ctx.token):
                return True
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "valid token required"}},
            )
            return False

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
            if path == "/openapi.json":
                self._send_json(HTTPStatus.OK, build_openapi_spec(__version__))
                return
            if path == "/healthz":
                self._send_json(HTTPStatus.OK, {"ok": True, "version": __version__})
                return
            if path == "/api/auth/status":
                display_path = format_display_token_path(ctx.token_path)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "authenticated": is_authorized(self.headers, ctx.token),
                        "token_path": display_path,
                        "token_command": format_token_read_command(display_path),
                        "auth_methods": ["cookie", "bearer"],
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
                try:
                    payload = load_web_terminal_screen(
                        tkey,
                        session=ctx.session,
                        socket_path=ctx.socket_path,
                        lines=lines,
                    )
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
                self._send_json(HTTPStatus.OK, payload)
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

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": {"code": "NOT_FOUND", "message": f"unknown route: {path}"}},
            )

        def do_POST(self) -> None:  # noqa: N802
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

            if not self._require_auth():
                return

            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": {"code": "BAD_REQUEST", "message": str(exc)}},
                )
                return

            db_path = ctx.state_dir / "state.db"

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
                            actor="web",
                            terminal_key=target_dec.terminal_key,
                            expected_group=target_dec.group_key,
                            action="decision_resolve",
                            payload={"decision_id": dec_id, "note": message or "resolved via web"},
                        )
                    else:
                        text = message or target_dec.recommendation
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
                        cmd = repo.enqueue_command(
                            actor="web",
                            terminal_key=target_dec.terminal_key,
                            expected_group=target_dec.group_key,
                            action=queue_action,
                            payload={"decision_id": dec_id, "text": text},
                        )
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
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor="web",
                        terminal_key=tkey,
                        expected_group=expected_group,
                        action="send",
                        payload={"text": text, "force": force},
                    )
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status},
                )
                return

            m_keys = _TERMINAL_KEYS_RE.match(path)
            if m_keys:
                tkey = unquote(m_keys.group(1))
                raw_keys = body.get("keys")
                cleaned_keys: list[str] = []
                valid_keys = isinstance(raw_keys, list) and (1 <= len(raw_keys) <= 20)
                if valid_keys:
                    for item in raw_keys:
                        if not isinstance(item, str):
                            valid_keys = False
                            break
                        cleaned = item.strip()
                        if not cleaned or len(cleaned) > 32 or any(ch.isspace() for ch in cleaned):
                            valid_keys = False
                            break
                        cleaned_keys.append(cleaned)
                if not valid_keys:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": {
                                "code": "INVALID_KEYS",
                                "message": (
                                    "keys must be a list of 1 to 20 non-whitespace key names"
                                ),
                            },
                        },
                    )
                    return
                raw_group = body.get("expected_group")
                expected_group = raw_group if isinstance(raw_group, str) and raw_group else None
                with StateRepo(db_path) as repo:
                    cmd = repo.enqueue_command(
                        actor="web",
                        terminal_key=tkey,
                        expected_group=expected_group,
                        action="keys",
                        payload={"keys": cleaned_keys},
                    )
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
                        actor="web",
                        terminal_key=tkey,
                        action="pause",
                        payload={"reason": reason},
                    )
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
                        actor="web",
                        terminal_key=tkey,
                        action="resume",
                        payload={},
                    )
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "command_id": cmd.id, "status": cmd.status},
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
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer ready to serve forever."""
    bind_host = host if host is not None else config.web.host
    bind_port = port if port is not None else config.web.port
    resolved_state = state_dir if state_dir is not None else default_state_dir()
    resolved_token_path = token_path if token_path is not None else default_token_path()
    token = ensure_web_token(resolved_token_path)
    ctx = WebServerContext(
        config=config,
        registry=registry,
        state_dir=resolved_state,
        session=session,
        socket_path=socket_path,
        token=token,
        token_path=resolved_token_path,
    )
    server = ThreadingHTTPServer((bind_host, bind_port), _make_handler(ctx))
    server.daemon_threads = True
    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="hcc-web", description="hc-commander status web server")
    parser.add_argument("--host", default=None, help="Bind address (default from config: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: 8779)")
    parser.add_argument("--session", default=None, help="herdr-core session name")
    parser.add_argument("--socket", dest="socket_path", default=None, help="hc socket path")
    parser.add_argument("--config", dest="config_path", default=None, help="config.toml path")
    parser.add_argument("--token-path", default=None, help="write-token file path")
    args = parser.parse_args(argv)

    cfg_path = Path(args.config_path).expanduser() if args.config_path else None
    config = load_config(cfg_path)
    registry = load_plugins(config)
    tok_path = Path(args.token_path).expanduser() if args.token_path else default_token_path()
    server = create_server(
        config,
        registry,
        host=args.host,
        port=args.port,
        session=args.session,
        socket_path=args.socket_path,
        token_path=tok_path,
    )

    stopped = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stopped
        if stopped:
            return
        stopped = True
        os.write(2, f"hcc-web received signal {signum}, shutting down\n".encode())
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    bind_host, bind_port = server.server_address[:2]
    sys.stderr.write(f"hcc-web listening on http://{bind_host}:{bind_port}/\n")
    sys.stderr.write(f"hcc-web write token: {format_display_token_path(tok_path)}\n")
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        raise SystemExit(EXIT_SIGINT) from None
    finally:
        server.server_close()
    raise SystemExit(EXIT_OK)


if __name__ == "__main__":
    main()
