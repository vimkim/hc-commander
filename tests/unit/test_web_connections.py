"""Unit tests for hcc-web connection handling, change events, and terminal control access."""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from hc_commander.config import CommanderConfig
from hc_commander.plugins.api import PluginRegistry
from hc_commander.store.repo import StateRepo
from hc_commander.web.events import _visible_state_signature
from hc_commander.web.pty_ws import is_same_origin
from hc_commander.web.server import create_server

ASSETS = Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets"
JSON_HEADERS = {"Content-Type": "application/json"}


@pytest.fixture()
def web(tmp_path: Path) -> Iterator[tuple[http.client.HTTPConnection, dict[str, str], Path]]:
    """Yield (keep-alive connection, auth headers, state dir) for a server without hc."""
    state_dir = tmp_path / "state"
    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tmp_path / "web-token",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    token = (tmp_path / "web-token").read_text(encoding="utf-8").strip()
    try:
        yield conn, {**JSON_HEADERS, "Authorization": f"Bearer {token}"}, state_dir
    finally:
        conn.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(
    ("path", "status"),
    [("/api/terminals/core1%3At1/send", 401), ("/api/auth/logout", 200)],
)
def test_connection_survives_post_whose_body_was_not_read(web, path: str, status: int) -> None:
    conn, _, _ = web
    conn.request("POST", path, body=json.dumps({"text": "hello"}), headers=JSON_HEADERS)
    first = conn.getresponse()
    first.read()
    assert first.status == status
    sock = conn.sock

    conn.request("GET", "/healthz")
    second = conn.getresponse()
    second.read()
    assert second.status == 200
    assert sock is not None and conn.sock is sock


def test_dropped_connections_are_not_reported_as_errors(web, capsys) -> None:
    conn, _, _ = web
    conn.request("GET", "/healthz")
    conn.getresponse().read()
    server = create_server.__globals__["_HccHTTPServer"]
    for exc, reported in ((BrokenPipeError(), False), (ValueError("real bug"), True)):
        try:
            raise exc
        except type(exc):
            server.handle_error(object.__new__(server), None, ("127.0.0.1", 1))
        assert ("Traceback" in capsys.readouterr().err) is reported


def test_control_rejects_other_origins(web) -> None:
    conn, headers, _ = web
    conn.request(
        "GET",
        "/api/terminals/core1%3At1/ws",
        headers={**headers, "Origin": "http://127.0.0.1:9999"},
    )
    response = conn.getresponse()
    assert response.status == 403
    assert json.loads(response.read())["error"]["code"] == "CROSS_ORIGIN"


@pytest.mark.parametrize(
    ("origin", "host", "allowed"),
    [
        ("", "dev:8776", True),
        ("http://dev:8776", "dev:8776", True),
        ("https://box.example.ts.net", "Box.example.ts.net", True),
        ("http://dev:9999", "dev:8776", False),
        ("null", "dev:8776", False),
        ("http://dev:8776", "", False),
    ],
)
def test_is_same_origin(origin: str, host: str, allowed: bool) -> None:
    assert is_same_origin({"Origin": origin, "Host": host}) is allowed


def test_only_web_sends_are_marked_operator_direct(web) -> None:
    conn, headers, state_dir = web
    body = json.dumps({"text": "hello", "operator_direct": False})
    conn.request("POST", "/api/terminals/core1%3At1/send", body=body, headers=headers)
    assert conn.getresponse().status == 200
    with StateRepo(state_dir / "state.db", readonly=True) as repo:
        payload = json.loads(repo.list_commands(status=None)[0].payload_json)
    assert payload == {"text": "hello", "force": False, "operator_direct": True}


def test_change_signature_ignores_heartbeat_but_sees_visible_changes(tmp_path: Path) -> None:
    with StateRepo(tmp_path / "state.db") as repo:
        repo.set_meta("daemon_heartbeat_at", "1")
        idle = _visible_state_signature(tmp_path)
        repo.set_meta("daemon_heartbeat_at", "2")
        assert idle is not None and _visible_state_signature(tmp_path) == idle

        cmd = repo.enqueue_command(actor="web", terminal_key="c:t1", action="send", payload={})
        queued = _visible_state_signature(tmp_path)
        assert queued != idle
        repo.mark_command(cmd.id, "failed", error="blocked")
        assert _visible_state_signature(tmp_path) != queued


def test_control_assets_are_served_locally(web) -> None:
    conn, _, _ = web
    index = (ASSETS / "index.html").read_text(encoding="utf-8")
    assert "cdn.jsdelivr.net" not in index
    for path in ("/vendor/xterm.js", "/vendor/addon-fit.js", "/vendor/xterm.css"):
        assert path in index
        conn.request("GET", path)
        response = conn.getresponse()
        assert response.status == 200 and response.read()
