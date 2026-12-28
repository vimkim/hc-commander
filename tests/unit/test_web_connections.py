"""Unit tests for hcc-web connection handling, change events, and terminal control access."""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hc_commander.config import CommanderConfig
from hc_commander.domain.models import CommanderError
from hc_commander.plugins.api import PluginRegistry
from hc_commander.store.repo import StateRepo
from hc_commander.web import pty_ws
from hc_commander.web import server as web_server
from hc_commander.web.events import WebEventHub, _is_visible_event, _visible_state_signature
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


def test_writes_reject_other_origins(web) -> None:
    conn, headers, state_dir = web
    for origin, status in (
        ("http://127.0.0.1:9999", 403),
        (f"http://{conn.host}:{conn.port}", 200),
    ):
        conn.request(
            "POST",
            "/api/terminals/core1%3At1/send",
            body=json.dumps({"text": "hello"}),
            headers={**headers, "Origin": origin},
        )
        response = conn.getresponse()
        response.read()
        assert response.status == status
    with StateRepo(state_dir / "state.db", readonly=True) as repo:
        assert len(repo.list_commands(status=None)) == 1


def test_port_conflict_names_the_address_and_the_fix(web, tmp_path: Path) -> None:
    conn, _, state_dir = web
    with pytest.raises(CommanderError) as err:
        create_server(
            CommanderConfig(),
            PluginRegistry(),
            host="127.0.0.1",
            port=conn.port,
            state_dir=state_dir,
            token_path=tmp_path / "web-token",
        )
    assert err.value.code == "WEB_BIND_FAILED"
    assert f"127.0.0.1:{conn.port}" in err.value.message
    assert "tailscale serve" in err.value.fix


def test_web_commands_are_marked_operator_direct(web) -> None:
    conn, headers, state_dir = web
    # Client-supplied provenance spoofing keys must be ignored and overwritten by server auth.
    body = json.dumps(
        {
            "text": "hello",
            "operator_direct": False,
            "source": "cli",
            "auth_method": "tailscale",
            "confirmed": True,
            "override_mutex": True,
        }
    )
    conn.request("POST", "/api/terminals/core1%3At1/send", body=body, headers=headers)
    response = conn.getresponse()
    response.read()
    assert response.status == 200
    with StateRepo(state_dir / "state.db") as repo:
        payload = json.loads(repo.list_commands(status=None)[0].payload_json)
        dec = repo.upsert_decision(
            dedupe_key="d1",
            terminal_key="core1:t1",
            group_key=None,
            summary="s",
            recommendation="Check status",
            reply_prompt="go",
        )
    assert payload == {
        "text": "hello",
        "force": False,
        "operator_direct": True,
        "source": "web",
        "auth_method": "bearer",
        "operator_confirmed": True,
        "override_mutex": True,
    }

    for path, body in (
        (f"/api/decisions/{dec.id}/act", {"action": "accept_recommended", "confirmed": True}),
        ("/api/terminals/core1%3At1/put", {"name": "a.txt", "data_base64": "aGk="}),
    ):
        conn.request("POST", path, body=json.dumps(body), headers=headers)
        response = conn.getresponse()
        response.read()
        assert response.status == 200
    with StateRepo(state_dir / "state.db", readonly=True) as repo:
        payloads = [json.loads(c.payload_json) for c in repo.list_commands(status=None)]
    assert len(payloads) == 3
    assert all(p["operator_direct"] is True for p in payloads)
    assert all(p["source"] == "web" for p in payloads)
    assert all(p["auth_method"] == "bearer" for p in payloads)
    accept_payload = next(p for p in payloads if p.get("decision_id") == dec.id)
    assert accept_payload["operator_confirmed"] is True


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


def test_only_hc_events_that_change_the_page_are_visible() -> None:
    states: dict[str, str | None] = {"t1": "working"}

    def visible(kind: str, state: str = "", title: str = "") -> bool:
        data = {"status": {"state": state, "title": title}} if state else {}
        return _is_visible_event({"type": kind, "terminal": "t1", "data": data}, states)

    assert not visible("status", "working", "a new job title")
    assert visible("status", "blocked")
    assert not visible("status", "blocked", "another title")
    assert visible("status", "working")
    assert visible("created") and visible("finished") and visible("labels")
    assert not any(visible(kind) for kind in ("heartbeat", "foreground", "title", "doc", "size"))


def test_control_assets_are_served_locally(web) -> None:
    conn, _, _ = web
    index = (ASSETS / "index.html").read_text(encoding="utf-8")
    assert "cdn.jsdelivr.net" not in index
    for path in ("/vendor/xterm.js", "/vendor/addon-fit.js", "/vendor/xterm.css"):
        assert path in index
        conn.request("GET", path)
        response = conn.getresponse()
        assert response.status == 200 and response.read()


def _bridge_sizes(monkeypatch, live_sizes: list[tuple[int, int]], messages: list[dict]) -> list:
    """Run the Control bridge against `cat` with scripted live sizes; return reported sizes."""
    monkeypatch.setattr(pty_ws, "_SIZE_POLL_SECONDS", 0.05)
    stop = threading.Event()
    remaining = list(live_sizes)
    server_side, browser = socket.socketpair()

    def live_size() -> tuple[int, int]:
        if len(remaining) == 1:
            stop.set()
            return remaining[0]
        return remaining.pop(0)

    for msg in messages:
        data = json.dumps(msg).encode()
        browser.sendall(pty_ws.encode_ws_frame(0x1, data))
    pty_ws._bridge(
        server_side,
        ["cat"],
        dict(os.environ),
        size=(200, 120),
        live_size=live_size,
        observe=False,
        shutdown_event=stop,
    )
    server_side.close()
    sizes = []
    while (frame := pty_ws.read_ws_frame(browser)) is not None:
        if frame[0] == 0x1:
            msg = json.loads(frame[1])
            sizes.append((msg["cols"], msg["rows"]))
    browser.close()
    return sizes


def test_original_size_survives_a_size_check_that_still_sees_the_old_size(monkeypatch) -> None:
    fitted, original = (90, 30), (200, 120)
    sizes = _bridge_sizes(
        monkeypatch,
        [fitted, original, original],
        [{"type": "resize", "cols": 90, "rows": 30}, {"type": "original"}],
    )
    assert sizes == [original, fitted, original]


def test_control_follows_a_resize_made_by_another_client(monkeypatch) -> None:
    other = (101, 52)
    assert _bridge_sizes(monkeypatch, [other, other, other], []) == [(200, 120), other]


def test_event_hub_fast_polls_db_after_command_notify(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    with StateRepo(state_dir / "state.db"):
        pass

    hub = WebEventHub(
        state_dir,
        idle_poll_interval=10.0,
        fast_poll_interval=0.05,
        fast_poll_window=2.0,
    )
    hub._started = True
    watcher = threading.Thread(target=hub._db_watcher, daemon=True)
    watcher.start()
    try:
        seq0 = hub.notify("command")
        with StateRepo(state_dir / "state.db") as repo:
            repo.enqueue_command(actor="web", terminal_key="core1:t1", action="pause")
        started = time.monotonic()
        _seq1, reason, changed = hub.wait_for_change(seq0, timeout=1.0)
        elapsed = time.monotonic() - started
        assert changed is True
        assert reason == "state"
        assert elapsed < 0.6
    finally:
        hub.stop()
        watcher.join(timeout=2.0)


def test_server_wakes_daemon_on_enqueue_not_on_cancel(web, monkeypatch) -> None:
    conn, headers, state_dir = web
    woken: list[Path | None] = []
    monkeypatch.setattr(web_server, "wake_daemon", lambda sd=None: woken.append(sd) or False)

    with StateRepo(state_dir / "state.db") as repo:
        dec = repo.upsert_decision(
            dedupe_key="wake:dec:1",
            terminal_key="core1:t1",
            group_key="grp",
            summary="Need reply",
            recommendation="Review before continuing",
            reply_prompt="Continue",
        )

    conn.request("POST", "/api/terminals/core1%3At1/pause", body="{}", headers=headers)
    resp_pause = conn.getresponse()
    pause_body = json.loads(resp_pause.read().decode("utf-8"))
    assert resp_pause.status == 200
    assert pause_body["ok"] is True

    conn.request(
        "POST",
        f"/api/decisions/{dec.id}/act",
        body=json.dumps({"action": "accept_recommended"}),
        headers=headers,
    )
    resp_dec = conn.getresponse()
    dec_body = json.loads(resp_dec.read().decode("utf-8"))
    assert resp_dec.status == 200
    assert dec_body["ok"] is True
    assert woken == [state_dir, state_dir]

    conn.request(
        "POST",
        f"/api/commands/{pause_body['command_id']}/cancel",
        body="{}",
        headers=headers,
    )
    resp_cancel = conn.getresponse()
    cancel_body = json.loads(resp_cancel.read().decode("utf-8"))
    assert resp_cancel.status == 200
    assert cancel_body["ok"] is True
    assert woken == [state_dir, state_dir]


def test_web_context_ws_drain_tracks_active_sessions(tmp_path: Path) -> None:
    ctx = web_server.WebServerContext(
        config=CommanderConfig(),
        registry=PluginRegistry(),
        state_dir=tmp_path,
        session=None,
        socket_path=None,
        token="tok",
    )
    assert ctx.wait_ws_drained(timeout=0.05) is True

    ctx.enter_ws()
    assert ctx.wait_ws_drained(timeout=0.05) is False

    def _leave_soon() -> None:
        time.sleep(0.05)
        ctx.leave_ws()

    t = threading.Thread(target=_leave_soon, daemon=True)
    t.start()
    assert ctx.wait_ws_drained(timeout=1.0) is True
    t.join(timeout=1.0)


def test_arm_exit_watchdog_triggers_and_cancels() -> None:
    fired: list[int] = []
    done = threading.Event()

    def _exit(code: int) -> None:
        fired.append(code)
        done.set()

    cancelled: list[int] = []
    t_cancel = web_server._arm_exit_watchdog(0, grace_seconds=0.2, exit_fn=cancelled.append)
    t_cancel.cancel()
    time.sleep(0.25)
    assert cancelled == []

    t_fire = web_server._arm_exit_watchdog(0, grace_seconds=0.05, exit_fn=_exit)
    assert done.wait(timeout=1.0)
    assert fired == [0]
    t_fire.cancel()


def test_hcc_web_exits_promptly_on_sigterm_with_busy_thread_pool(tmp_path: Path) -> None:
    import signal
    import subprocess
    import sys

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]

    env = dict(os.environ)
    env.pop("HC_SOCKET", None)
    env.pop("HC_SESSION", None)
    env["XDG_CONFIG_HOME"] = str(tmp_path / "cfg")
    env["XDG_STATE_HOME"] = str(tmp_path / "state")
    env["XDG_RUNTIME_DIR"] = str(tmp_path / "run")

    script = (
        "import concurrent.futures, time\n"
        "from hc_commander.web import server as server_mod\n"
        "pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)\n"
        "pool.submit(time.sleep, 30)\n"
        "server_mod._EXIT_GRACE_SECONDS = 0.2\n"
        f"server_mod.main(['--host', '127.0.0.1', '--port', '{free_port}'])\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stderr is not None
        deadline = time.monotonic() + 5.0
        ready = False
        lines: list[str] = []
        while time.monotonic() < deadline:
            line = proc.stderr.readline()
            if not line:
                break
            lines.append(line)
            if "hcc-web listening on" in line:
                ready = True
                break
        assert ready, f"hcc-web did not start: {''.join(lines)}"

        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=5.0)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)


def test_web_keys_commands_are_marked_operator_direct(web) -> None:
    conn, headers, state_dir = web
    body = json.dumps(
        {
            "keys": ["down", "submit"],
            "delay_ms": 25,
            "operator_direct": False,
            "source": "cli",
            "auth_method": "tailscale",
        }
    )
    conn.request("POST", "/api/terminals/core1%3At1/keys", body=body, headers=headers)
    response = conn.getresponse()
    response.read()
    assert response.status == 200
    with StateRepo(state_dir / "state.db", readonly=True) as repo:
        payload = json.loads(repo.list_commands(status=None)[0].payload_json)
    assert payload == {
        "keys": ["down", "enter"],
        "delay_ms": 25,
        "operator_direct": True,
        "source": "web",
        "auth_method": "bearer",
    }
