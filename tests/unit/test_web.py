"""Unit tests for hcc-web auth, routes, OpenAPI completeness, and light/One-Dark theme."""

from __future__ import annotations

import argparse
import gzip
import http.cookiejar
import json
import stat
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

import pytest

from hc_commander.cli.cmd_decision import dispatch_decision
from hc_commander.config import CommanderConfig, parse_config_text
from hc_commander.domain.models import (
    AgentStatus,
    CommanderError,
    SignalBatch,
    SignalEntry,
    Target,
    WaitState,
    WebEnrichment,
)
from hc_commander.plugins.api import PluginRegistry
from hc_commander.store.repo import StateRepo
from hc_commander.web import server as web_server
from hc_commander.web import snapshot as web_snapshot
from hc_commander.web.auth import (
    authenticate_request,
    ensure_web_token,
    format_display_token_path,
    format_token_read_command,
    is_authorized,
    normalize_client_ip,
    sign_session_cookie,
)
from hc_commander.web.openapi import PUBLIC_API_ROUTES, build_openapi_spec
from hc_commander.web.server import create_server, create_servers


def test_web_token_permissions_and_auth(tmp_path: Path) -> None:
    tok_path = tmp_path / "web-token"
    token = ensure_web_token(tok_path)
    assert len(token) >= 20
    mode = stat.S_IMODE(tok_path.stat().st_mode)
    assert mode == 0o600
    assert ensure_web_token(tok_path) == token

    assert is_authorized({"Authorization": f"Bearer {token}"}, token) is True
    assert is_authorized({"Authorization": "Bearer wrong"}, token) is False
    cookie = f"hcc_session={sign_session_cookie(token)}"
    assert is_authorized({"Cookie": cookie}, token) is True
    assert is_authorized({"Cookie": "hcc_session=bad"}, token) is False


def test_openapi_covers_all_public_routes() -> None:
    spec = build_openapi_spec("0.1.0")
    assert spec["openapi"] == "3.1.0"
    for method, route, _summary in PUBLIC_API_ROUTES:
        assert route in spec["paths"], f"missing route {route}"
        assert method.lower() in spec["paths"][route], f"missing {method} {route}"


def test_html_assets_light_default_and_one_dark_tokens() -> None:
    assets_dir = Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets"
    for name in ("index.html", "api-docs.html"):
        html = (assets_dir / name).read_text(encoding="utf-8")
        assert "prefers-color-scheme" not in html
        assert ':root[data-theme="dark"]' in html
        assert "#282c34" in html
        assert 'localStorage.getItem("hcc-theme")' in html
    api_docs = (assets_dir / "api-docs.html").read_text(encoding="utf-8")
    assert "darkMode: false" in api_docs
    index = (assets_dir / "index.html").read_text(encoding="utf-8")
    assert 'href="/api-docs"' in index
    for marker in (
        'id="auth-panel"',
        'id="login-form"',
        'id="auth-token-cmd"',
        'id="copy-token-cmd-btn"',
        'id="toggle-token-btn"',
        'id="auth-feedback"',
        'id="auth-pill"',
        'id="screen-panel"',
        'id="screen-wide-btn"',
        'id="terminal-search"',
        'href="/manifest.webmanifest"',
        'navigator.serviceWorker.register("/sw.js")',
        'id="live-dot"',
        'id="open-spawn-btn"',
        'id="spawn-group-select"',
        'id="spawn-cwd-select"',
        'id="spawn-cwd-browse-btn"',
        'id="spawn-cwd-nav"',
        'id="spawn-create-cwd"',
        'id="spawn-role-select"',
        'id="spawn-role-custom"',
        'id="auto-mode-select"',
        'id="mobile-nav"',
        'id="screen-tab-pty"',
        'id="screen-attach-btn"',
        'id="screen-file-input"',
        'id="action-hero"',
        'id="st-waiting"',
        'data-term-filter="waiting_external"',
        "pushManager",
    ):
        assert marker in index
    assert "max-width: none;" in index
    assert "--kanban-cols" in index
    assert "minmax(260px, 1fr)" in index
    assert "max-width: 1240px" not in index
    for marker in (
        'id="graph-zoom-out"',
        'id="graph-zoom-in"',
        'id="graph-zoom-fit"',
        'id="graph-zoom-reset"',
        'id="graph-viewport"',
        'id="graph-guide-toggle"',
        'id="graph-state-guide"',
        'id="graph-label-mode"',
        'id="graph-edge-tooltip"',
        'id="arrow-done"',
        "data-inspector-tab",
        "data-focus-node",
        "data-edge-kind-toggle",
        "graph-edge-hit",
        "graph-edge-label",
        "routeGraphEdges",
        "guard_descriptions",
        "state-guide-panel",
        "queue-pill",
        "btn-spinner",
        "inline-cmd-error",
        "data-inline-cancel",
        "startScopedCommand",
        "pruneResolvedPending",
    ):
        assert marker in index
    assert "—" not in index
    assert index.index('id="decisions-section"') < index.index('id="terminals-section"')


def test_format_display_token_path_and_command(monkeypatch, tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    default_like = fake_home / ".config" / "hc-commander" / "web-token"
    disp_default = format_display_token_path(default_like)
    assert disp_default == "~/.config/hc-commander/web-token"
    assert format_token_read_command(disp_default) == "cat ~/.config/hc-commander/web-token"

    spaced_home = fake_home / "my dir" / "web token"
    disp_spaced = format_display_token_path(spaced_home)
    assert disp_spaced == "~/my dir/web token"
    assert format_token_read_command(disp_spaced) == "cat ~/'my dir/web token'"

    outside = tmp_path / "etc" / "my token"
    disp_outside = format_display_token_path(outside)
    assert disp_outside == str(outside)
    assert format_token_read_command(disp_outside) == f"cat '{outside}'"


def test_web_server_read_and_authenticated_write_queue(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    with StateRepo(state_dir / "state.db") as repo:
        dec = repo.upsert_decision(
            dedupe_key="d-web",
            terminal_key="core1:t1",
            group_key="grp",
            summary="Approve step",
            recommendation="Review carefully",
            reply_prompt="proceed",
        )

    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        for path in (
            "/",
            "/api-docs",
            "/openapi.json",
            "/healthz",
            "/api/status",
            "/api/terminals",
            "/api/decisions",
            "/api/commands",
            "/api/audit",
            "/api/plugins",
            "/api/auth/status",
        ):
            with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
                assert resp.status == 200

        # Unauthenticated POST must return 401.
        req_unauth = urllib.request.Request(
            f"{base}/api/decisions/{dec.id}/act",
            data=json.dumps({"action": "accept_recommended"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req_unauth, timeout=5)
            raise AssertionError("expected HTTP 401")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401

        # Authenticated POST queues into operator_commands.
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        }
        req_act = urllib.request.Request(
            f"{base}/api/decisions/{dec.id}/act",
            data=json.dumps({"action": "accept_recommended"}).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_act, timeout=5) as resp:
            body = json.loads(resp.read().decode())
            assert body["ok"] is True
            cmd_id = body["command_id"]

        with StateRepo(state_dir / "state.db", readonly=True) as ro:
            queued_cmds = ro.list_commands(status="pending")
            assert len(queued_cmds) == 1
            assert json.loads(queued_cmds[0].payload_json)["text"] == "proceed"

        # Authenticated pause queues cleanly even with ':' in terminal key.
        encoded_key = quote("core1:t1", safe="")
        req_pause = urllib.request.Request(
            f"{base}/api/terminals/{encoded_key}/pause",
            data=json.dumps({"reason": "maintenance"}).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_pause, timeout=5) as resp:
            assert json.loads(resp.read().decode())["ok"] is True

        # Cancel queued decision command.
        req_cancel = urllib.request.Request(
            f"{base}/api/commands/{cmd_id}/cancel",
            data=b"{}",
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_cancel, timeout=5) as resp:
            assert json.loads(resp.read().decode())["status"] == "cancelled"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_web_signals_cached_across_status_and_terminals(tmp_path: Path, monkeypatch) -> None:
    class _CountingSignals:
        plugin_id = "sig_web"

        def __init__(self) -> None:
            self.calls = 0

        def collect(self, targets) -> SignalBatch:
            self.calls += 1
            return SignalBatch(plugin_id=self.plugin_id, banners=({"label": "ok"},))

    target = Target(
        core_id="core1",
        address="t1",
        name="t1",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.role": "lead"},
        status=AgentStatus(state="idle"),
        reported=True,
    )
    row = {
        "terminal_key": target.terminal_key,
        "address": target.address,
        "name": target.name,
        "group": target.group,
        "role": target.role,
        "owner": target.owner,
        "launcher": target.launcher,
        "managed": target.is_managed,
        "state": target.state,
        "effective_status": target.effective_status,
        "attention_rank": target.attention_rank,
        "reported": target.reported,
        "turn": target.turn,
        "cwd": target.cwd,
        "where": target.where,
    }
    monkeypatch.setattr(
        web_snapshot,
        "_fetch_live_terminals",
        lambda _session, _sock: ([row], [target], ""),
    )
    web_snapshot._SIGNAL_CACHE.clear()

    reg = PluginRegistry()
    provider = _CountingSignals()
    reg.register_signal_provider(provider)
    cfg = CommanderConfig()
    state_dir = tmp_path / "state"

    status = web_snapshot.load_web_status(cfg, reg, state_dir=state_dir)
    terms = web_snapshot.load_web_terminals(cfg, reg, state_dir=state_dir)
    assert status["banners"] == [{"label": "ok"}]
    assert terms["banners"] == [{"label": "ok"}]
    assert provider.calls == 1


def test_web_signals_singleflight_and_stale_while_revalidate(tmp_path: Path, monkeypatch) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor

    from hc_commander.domain.models import SignalBatch, SignalEntry, Target
    from hc_commander.web import snapshot as web_snapshot

    gate = threading.Event()
    started = threading.Event()

    class _SlowSignals:
        plugin_id = "slow"

        def __init__(self) -> None:
            self.calls = 0

        def collect(self, targets):
            self.calls += 1
            started.set()
            gate.wait(timeout=2.0)
            return SignalBatch(
                plugin_id="slow",
                entries={t.terminal_key: SignalEntry(target_key=t.terminal_key) for t in targets},
                banners=({"label": f"run-{self.calls}"},),
            )

    target = Target(
        core_id="c1",
        address="t1",
        name=None,
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "grp"},
    )
    row = {
        "terminal_key": target.terminal_key,
        "address": target.address,
        "name": target.name,
        "group": target.group,
        "role": target.role,
        "owner": target.owner,
        "launcher": target.launcher,
        "managed": target.is_managed,
        "state": target.state,
        "effective_status": target.effective_status,
        "attention_rank": target.attention_rank,
        "reported": target.reported,
        "turn": target.turn,
        "cwd": target.cwd,
        "where": target.where,
    }
    monkeypatch.setattr(
        web_snapshot,
        "_fetch_live_terminals",
        lambda _session, _sock: ([row], [target], ""),
    )
    web_snapshot._SIGNAL_CACHE.clear()
    web_snapshot._SIGNAL_INFLIGHT.clear()
    web_snapshot._SIGNAL_REFRESHING.clear()

    reg = PluginRegistry()
    provider = _SlowSignals()
    reg.register_signal_provider(provider)
    cfg = CommanderConfig()
    state_dir = tmp_path / "state"

    # Concurrent cold requests coalesce into a single collect() call.
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(web_snapshot.load_web_status, cfg, reg, state_dir=state_dir)
        assert started.wait(timeout=2.0)
        f2 = pool.submit(web_snapshot.load_web_terminals, cfg, reg, state_dir=state_dir)
        time.sleep(0.05)
        gate.set()
        s_res = f1.result(timeout=2.0)
        t_res = f2.result(timeout=2.0)
    assert provider.calls == 1
    assert s_res["banners"] == [{"label": "run-1"}]
    assert t_res["banners"] == [{"label": "run-1"}]

    # Age cache past fresh TTL (60s) but inside stale TTL (300s):
    # returns stale run-1 immediately without blocking, while background refreshes to run-2.
    key = (id(reg), (target.terminal_key,))
    cached = web_snapshot._SIGNAL_CACHE[key]
    web_snapshot._SIGNAL_CACHE[key] = (
        time.monotonic() - (web_snapshot._SIGNAL_CACHE_TTL + 5.0),
        cached[1],
        cached[2],
        cached[3],
    )
    gate.clear()
    started.clear()
    t0 = time.monotonic()
    stale_res = web_snapshot.load_web_status(cfg, reg, state_dir=state_dir)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2
    assert stale_res["banners"] == [{"label": "run-1"}]
    assert started.wait(timeout=2.0)
    gate.set()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if web_snapshot._SIGNAL_CACHE[key][2] == [{"label": "run-2"}]:
            break
        time.sleep(0.01)
    fresh_res = web_snapshot.load_web_status(cfg, reg, state_dir=state_dir)
    assert fresh_res["banners"] == [{"label": "run-2"}]
    assert provider.calls == 2


def test_web_screen_send_and_keys_routes(tmp_path: Path, monkeypatch) -> None:
    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    encoded_key = quote("core1:t1", safe="")

    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        }

        # OpenAPI includes screen/send/keys routes.
        route_set = {(m, r) for m, r, _ in PUBLIC_API_ROUTES}
        assert ("GET", "/api/terminals/{key}/screen") in route_set
        assert ("POST", "/api/terminals/{key}/send") in route_set
        assert ("POST", "/api/terminals/{key}/keys") in route_set
        spec = build_openapi_spec("0.1.0")
        screen_params = spec["paths"]["/api/terminals/{key}/screen"]["get"]["parameters"]
        assert {p["name"] for p in screen_params} == {"key", "lines", "render", "max_turns"}
        keys_props = spec["paths"]["/api/terminals/{key}/keys"]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]["properties"]
        assert {"keys", "expected_group", "delay_ms", "if_status", "force"}.issubset(keys_props)

        # Missing socket returns 503 HC_UNAVAILABLE.
        try:
            urllib.request.urlopen(f"{base}/api/terminals/{encoded_key}/screen", timeout=5)
            raise AssertionError("expected HTTP 503")
        except urllib.error.HTTPError as exc:
            assert exc.code == 503
            body = json.loads(exc.read().decode())
            assert body["error"]["code"] == "HC_UNAVAILABLE"

        # Invalid lines / render / max_turns return 400.
        for bad_qs in ("lines=abc", "render=bogus", "max_turns=xyz"):
            try:
                urllib.request.urlopen(
                    f"{base}/api/terminals/{encoded_key}/screen?{bad_qs}", timeout=5
                )
                raise AssertionError(f"expected HTTP 400 for {bad_qs}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 400

        # Static screen renderer assets load with expected content types.
        for asset_path, expected_ct in (
            ("/screen-renderer.js", "application/javascript"),
            ("/screen-renderer.css", "text/css"),
        ):
            with urllib.request.urlopen(f"{base}{asset_path}", timeout=5) as resp:
                assert resp.status == 200
                assert expected_ct in resp.headers.get("Content-Type", "")

        # Valid screen read delegates to load_web_terminal_screen with parsed lines.
        seen: dict[str, object] = {}

        def _fake_screen(
            tkey: str,
            *,
            session=None,
            socket_path=None,
            lines: int = 120,
            render: str = "raw",
            max_turns: int = 80,
        ):
            seen["tkey"] = tkey
            seen["lines"] = lines
            seen["render"] = render
            seen["max_turns"] = max_turns
            payload = {
                "ok": True,
                "terminal_key": tkey,
                "address": "t1",
                "text": "hello screen",
                "complete": True,
                "how": "screen",
                "why": None,
                "lines": lines,
            }
            if render != "raw":
                payload["view"] = {"source": "screen", "turns": []}
            return payload

        monkeypatch.setattr(web_server, "load_web_terminal_screen", _fake_screen)
        with urllib.request.urlopen(
            f"{base}/api/terminals/{encoded_key}/screen?lines=42", timeout=5
        ) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode())
            assert data["text"] == "hello screen"
            assert data["how"] == "screen"
            assert data["complete"] is True
            assert "view" not in data
        assert seen == {"tkey": "core1:t1", "lines": 42, "render": "raw", "max_turns": 80}

        with urllib.request.urlopen(
            f"{base}/api/terminals/{encoded_key}/screen?lines=80&render=auto&max_turns=50",
            timeout=5,
        ) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode())
            assert data["view"]["source"] == "screen"
        assert seen == {"tkey": "core1:t1", "lines": 80, "render": "auto", "max_turns": 50}

        # Unauthenticated send/keys return 401.
        for path, payload in (
            (f"{base}/api/terminals/{encoded_key}/send", {"text": "hi"}),
            (f"{base}/api/terminals/{encoded_key}/keys", {"keys": ["enter"]}),
        ):
            req = urllib.request.Request(
                path,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=5)
                raise AssertionError("expected HTTP 401")
            except urllib.error.HTTPError as exc:
                assert exc.code == 401

        # Authenticated invalid payloads return 400.
        for path, payload in (
            (f"{base}/api/terminals/{encoded_key}/send", {"text": "   "}),
            (f"{base}/api/terminals/{encoded_key}/keys", {"keys": []}),
            (f"{base}/api/terminals/{encoded_key}/keys", {"keys": ["bad key"]}),
            (f"{base}/api/terminals/{encoded_key}/keys", {"keys": ["enter"], "delay_ms": -1}),
            (f"{base}/api/terminals/{encoded_key}/keys", {"keys": ["enter"], "delay_ms": 5001}),
            (f"{base}/api/terminals/{encoded_key}/keys", {"keys": ["enter"], "if_status": "bad"}),
        ):
            req = urllib.request.Request(
                path,
                data=json.dumps(payload).encode(),
                headers=headers,
                method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=5)
                raise AssertionError("expected HTTP 400")
            except urllib.error.HTTPError as exc:
                assert exc.code == 400

        # Valid authenticated send and keys enqueue operator_commands rows.
        req_send = urllib.request.Request(
            f"{base}/api/terminals/{encoded_key}/send",
            data=json.dumps({"text": "echo hi", "expected_group": "grp"}).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_send, timeout=5) as resp:
            send_res = json.loads(resp.read().decode())
            assert send_res["ok"] is True

        req_keys = urllib.request.Request(
            f"{base}/api/terminals/{encoded_key}/keys",
            data=json.dumps(
                {
                    "keys": ["submit", "esc"],
                    "expected_group": "grp",
                    "delay_ms": 50,
                    "if_status": "blocked",
                    "force": True,
                }
            ).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_keys, timeout=5) as resp:
            keys_res = json.loads(resp.read().decode())
            assert keys_res["ok"] is True

        with StateRepo(state_dir / "state.db", readonly=True) as ro:
            cmds = {c.id: c for c in ro.list_commands(status=None)}
        assert cmds[send_res["command_id"]].action == "send"
        assert cmds[send_res["command_id"]].expected_group == "grp"
        assert json.loads(cmds[send_res["command_id"]].payload_json)["text"] == "echo hi"
        assert cmds[keys_res["command_id"]].action == "keys"
        keys_payload = json.loads(cmds[keys_res["command_id"]].payload_json)
        assert keys_payload["keys"] == ["enter", "esc"]
        assert keys_payload["delay_ms"] == 50
        assert keys_payload["if_status"] == "blocked"
        assert keys_payload["force"] is True
        assert keys_payload["operator_direct"] is True
        assert keys_payload["source"] == "web"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_web_auth_status_and_cookie_login(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

        with opener.open(f"{base}/api/auth/status", timeout=5) as resp:
            raw_status = resp.read().decode()
            status = json.loads(raw_status)
        assert token not in raw_status
        assert status["authenticated"] is False
        assert status["token_path"] == format_display_token_path(tok_path)
        assert status["token_command"] == format_token_read_command(status["token_path"])
        assert status["auth_methods"] == ["cookie", "bearer"]
        assert status["cookie_name"] == "hcc_session"

        # Empty token returns 400 EMPTY_TOKEN.
        req_empty = urllib.request.Request(
            f"{base}/api/auth/login",
            data=json.dumps({"token": "   "}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            opener.open(req_empty, timeout=5)
            raise AssertionError("expected HTTP 400")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            err_body = json.loads(exc.read().decode())
            assert err_body["error"]["code"] == "EMPTY_TOKEN"

        # Wrong token returns 401 UNAUTHORIZED.
        req_wrong = urllib.request.Request(
            f"{base}/api/auth/login",
            data=json.dumps({"token": "wrong-token"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            opener.open(req_wrong, timeout=5)
            raise AssertionError("expected HTTP 401")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401
            err_body = json.loads(exc.read().decode())
            assert err_body["error"]["code"] == "UNAUTHORIZED"

        # Valid token sets HttpOnly cookie and authenticates subsequent status requests.
        req_login = urllib.request.Request(
            f"{base}/api/auth/login",
            data=json.dumps({"token": token}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req_login, timeout=5) as resp:
            assert resp.status == 200
            set_cookie = resp.headers.get("Set-Cookie", "")
            assert "hcc_session=" in set_cookie
            assert "HttpOnly" in set_cookie
            login_body = json.loads(resp.read().decode())
            assert login_body == {"ok": True, "authenticated": True}

        with opener.open(f"{base}/api/auth/status", timeout=5) as resp:
            authed_status = json.loads(resp.read().decode())
            assert authed_status["authenticated"] is True

        # Logout clears cookie and returns authenticated: False.
        req_logout = urllib.request.Request(
            f"{base}/api/auth/logout",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req_logout, timeout=5) as resp:
            assert resp.status == 200
            logout_body = json.loads(resp.read().decode())
            assert logout_body == {"ok": True, "authenticated": False}

        with opener.open(f"{base}/api/auth/status", timeout=5) as resp:
            after_logout = json.loads(resp.read().decode())
            assert after_logout["authenticated"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_web_snapshot_deduplicates_badges_links_and_banners(tmp_path: Path, monkeypatch) -> None:
    target = Target(
        core_id="core1",
        address="t1",
        name="t1",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.role": "lead"},
        status=AgentStatus(state="blocked"),
        reported=True,
    )
    row = {
        "terminal_key": target.terminal_key,
        "address": target.address,
        "name": target.name,
        "group": target.group,
        "role": target.role,
        "owner": target.owner,
        "launcher": target.launcher,
        "managed": target.is_managed,
        "state": target.state,
        "effective_status": target.effective_status,
        "attention_rank": target.attention_rank,
        "reported": target.reported,
        "turn": target.turn,
        "cwd": target.cwd,
        "where": target.where,
    }
    monkeypatch.setattr(
        web_snapshot,
        "_fetch_live_terminals",
        lambda _session, _sock: ([row], [target], ""),
    )
    web_snapshot._SIGNAL_CACHE.clear()

    class _DupSignals:
        plugin_id = "sig_dup"

        def collect(self, targets) -> SignalBatch:
            tkey = targets[0].terminal_key
            return SignalBatch(
                plugin_id=self.plugin_id,
                entries={
                    tkey: SignalEntry(
                        target_key=tkey,
                        badges=({"label": "CBRD-28918"}, {"label": "PR #9290"}, {"label": ""}),
                        links=(
                            {"label": "JIRA", "url": "https://jira.cubrid.org/browse/CBRD-28918"},
                            {"label": "PR", "url": "https://github.com/CUBRID/cubrid/pull/9290"},
                        ),
                    )
                },
                banners=({"label": "Degraded unit"},),
            )

    class _DupContributor:
        plugin_id = "web_dup"

        def enrich(self, snapshot) -> WebEnrichment:
            tkey = snapshot["terminals"][0]["terminal_key"]
            return WebEnrichment(
                badges_by_terminal={
                    tkey: (
                        {"label": "cbrd-28918"},
                        {"label": "PR #9290"},
                        {"label": "impl"},
                    )
                },
                links_by_terminal={
                    tkey: (
                        {"label": "JIRA", "url": "https://jira.cubrid.org/browse/CBRD-28918"},
                        {"label": "Docs", "url": ""},
                    )
                },
                banners=({"label": "Degraded unit"}, {"label": "Notice"}),
            )

    reg = PluginRegistry()
    reg.register_signal_provider(_DupSignals())
    reg.register_web_contributor(_DupContributor())
    cfg = CommanderConfig()
    state_dir = tmp_path / "state"

    status = web_snapshot.load_web_status(cfg, reg, state_dir=state_dir)
    assert status["banners"] == [{"label": "Degraded unit"}, {"label": "Notice"}]

    terms = web_snapshot.load_web_terminals(cfg, reg, state_dir=state_dir)
    assert terms["banners"] == [{"label": "Degraded unit"}, {"label": "Notice"}]
    term = terms["terminals"][0]
    assert term["badges"] == [
        {"label": "CBRD-28918"},
        {"label": "PR #9290"},
        {"label": "impl"},
    ]
    assert term["links"] == [
        {"label": "JIRA", "url": "https://jira.cubrid.org/browse/CBRD-28918"},
        {"label": "PR", "url": "https://github.com/CUBRID/cubrid/pull/9290"},
        {"label": "Docs", "url": ""},
    ]


def test_web_terminals_exposes_status_kind(tmp_path: Path, monkeypatch) -> None:
    target = Target(
        core_id="core1",
        address="t8t",
        name="t8t",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "grp"},
        status=AgentStatus(state="blocked", kind="question", app="claude-code"),
        reported=True,
    )
    row = {
        "terminal_key": target.terminal_key,
        "address": target.address,
        "name": target.name,
        "group": target.group,
        "role": target.role,
        "owner": target.owner,
        "launcher": target.launcher,
        "managed": target.is_managed,
        "state": target.state,
        "effective_status": target.effective_status,
        "status_kind": "question",
        "attention_rank": target.attention_rank,
        "reported": target.reported,
        "turn": target.turn,
        "cwd": target.cwd,
        "where": target.where,
    }
    monkeypatch.setattr(
        web_snapshot,
        "_fetch_live_terminals",
        lambda _session, _sock: ([row], [target], ""),
    )
    web_snapshot._SIGNAL_CACHE.clear()
    terms = web_snapshot.load_web_terminals(
        CommanderConfig(), PluginRegistry(), state_dir=tmp_path / "state"
    )
    assert terms["terminals"][0]["status_kind"] == "question"


def test_tailscale_auth_unit_and_config_parsing() -> None:
    cfg = parse_config_text(
        """
[web]
host = "0.0.0.0"
port = 8776
tailscale_auth = true
tailscale_allowed_users = ["Alice@example.com"]
trusted_proxy_ips = ["127.0.0.1", "::1"]
"""
    )
    assert cfg.web.tailscale_auth is True
    assert cfg.web.tailscale_allowed_users == ("Alice@example.com",)
    assert cfg.web.trusted_proxy_ips == ("127.0.0.1", "::1")

    assert normalize_client_ip("::ffff:127.0.0.1") == "127.0.0.1"

    # Trusted proxy + allowed user authenticates with tailscale:<login> actor.
    ok = authenticate_request(
        {"Tailscale-User-Login": "alice@example.com", "Tailscale-User-Name": "Alice"},
        "tok",
        client_ip="::ffff:127.0.0.1",
        tailscale_auth=True,
        tailscale_allowed_users=("alice@example.com",),
    )
    assert ok.authenticated is True
    assert ok.method == "tailscale"
    assert ok.actor == "tailscale:alice@example.com"
    assert ok.user_login == "alice@example.com"
    assert ok.user_name == "Alice"

    # Untrusted peer IP is rejected (prevents LAN spoofing).
    spoof = authenticate_request(
        {"Tailscale-User-Login": "alice@example.com"},
        "tok",
        client_ip="192.168.4.99",
        tailscale_auth=True,
        tailscale_allowed_users=("alice@example.com",),
    )
    assert spoof.authenticated is False

    # Disallowed user is rejected.
    wrong_user = authenticate_request(
        {"Tailscale-User-Login": "mallory@example.com"},
        "tok",
        client_ip="127.0.0.1",
        tailscale_auth=True,
        tailscale_allowed_users=("alice@example.com",),
    )
    assert wrong_user.authenticated is False

    # Empty allowlist fails closed.
    empty_allow = authenticate_request(
        {"Tailscale-User-Login": "alice@example.com"},
        "tok",
        client_ip="127.0.0.1",
        tailscale_auth=True,
        tailscale_allowed_users=(),
    )
    assert empty_allow.authenticated is False


def test_web_tailscale_server_pwa_sse_and_control_routes(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    encoded_key = quote("core1:t1", safe="")
    cfg = CommanderConfig()
    server = create_server(
        cfg,
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
        tailscale_auth=True,
        tailscale_allowed_users=("owner@example.com",),
        trusted_proxy_ips=("127.0.0.1", "::1"),
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        # PWA assets and launchers endpoint.
        for path, expected_ct in (
            ("/manifest.webmanifest", "application/manifest+json"),
            ("/sw.js", "application/javascript"),
            ("/icon.svg", "image/svg+xml"),
            ("/icon-192.png", "image/png"),
            ("/icon-512.png", "image/png"),
            ("/apple-touch-icon.png", "image/png"),
        ):
            with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
                assert resp.status == 200
                assert expected_ct in resp.headers.get("Content-Type", "")
                assert len(resp.read()) > 0

        with urllib.request.urlopen(f"{base}/api/launchers", timeout=5) as resp:
            launchers_data = json.loads(resp.read().decode())
            assert launchers_data["default"] == "claude"
            assert "claude" in launchers_data["launchers"]
            assert "codex" in launchers_data["launchers"]

        # Unauthenticated request (no Tailscale header) fails auth.
        with urllib.request.urlopen(f"{base}/api/auth/status", timeout=5) as resp:
            unauth = json.loads(resp.read().decode())
            assert unauth["authenticated"] is False
            assert unauth["tailscale_auth_enabled"] is True
            assert "tailscale" in unauth["auth_methods"]

        # Request with allowed Tailscale-User-Login from trusted loopback proxy authenticates.
        ts_headers = {
            "Content-Type": "application/json",
            "Tailscale-User-Login": "owner@example.com",
            "Tailscale-User-Name": "Owner",
        }
        req_status = urllib.request.Request(
            f"{base}/api/auth/status",
            headers={"Tailscale-User-Login": "owner@example.com", "Tailscale-User-Name": "Owner"},
        )
        with urllib.request.urlopen(req_status, timeout=5) as resp:
            authed = json.loads(resp.read().decode())
            assert authed["authenticated"] is True
            assert authed["auth_method"] == "tailscale"
            assert authed["user"] == {"login": "owner@example.com", "name": "Owner"}

        # Connect SSE stream and verify connected + change events.
        with urllib.request.urlopen(f"{base}/api/events", timeout=5) as sse_resp:
            assert "text/event-stream" in sse_resp.headers.get("Content-Type", "")
            connected_lines = []
            while True:
                line = sse_resp.readline().decode("utf-8")
                if line == "\n" or not line:
                    break
                connected_lines.append(line.strip())
            assert "event: connected" in connected_lines

            # Queue auto_mode, spawn, interrupt, and close via Tailscale auth.
            for route, payload in (
                ("/api/auto/mode", {"mode": "watch_only"}),
                ("/api/terminals/spawn", {"group": "mobile-grp", "launcher": "claude"}),
                (f"/api/terminals/{encoded_key}/interrupt", {"expected_group": "grp"}),
                (f"/api/terminals/{encoded_key}/close", {"expected_group": "grp"}),
            ):
                req = urllib.request.Request(
                    f"{base}{route}",
                    data=json.dumps(payload).encode(),
                    headers=ts_headers,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    body = json.loads(resp.read().decode())
                    assert body["ok"] is True

            # Wait for at least one SSE change frame emitted by those commands.
            change_lines = []
            while True:
                line = sse_resp.readline().decode("utf-8")
                if not line:
                    break
                if line == "\n":
                    if "event: change" in change_lines:
                        break
                    change_lines = []
                    continue
                if not line.startswith(":"):
                    change_lines.append(line.strip())
            assert "event: change" in change_lines

        with StateRepo(state_dir / "state.db", readonly=True) as ro:
            cmds = ro.list_commands(status=None)
            actions = {c.action for c in cmds}
            assert {"auto_mode", "spawn", "interrupt", "close"}.issubset(actions)
            assert all(c.actor == "tailscale:owner@example.com" for c in cmds)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_web_create_servers_deduplicates_and_shares_context(tmp_path: Path) -> None:
    servers = create_servers(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1, 127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=tmp_path / "state",
        token_path=tmp_path / "web-token",
    )
    try:
        assert len(servers) == 1
        two = create_servers(
            CommanderConfig(),
            PluginRegistry(),
            host="127.0.0.1, localhost",
            port=0,
            socket_path=str(tmp_path / "missing.sock"),
            state_dir=tmp_path / "state",
            token_path=tmp_path / "web-token",
        )
        try:
            assert len(two) == 2
            assert two[0].ctx is two[1].ctx
            assert two[0].ctx.event_hub is two[1].ctx.event_hub
        finally:
            for srv in two:
                srv.server_close()
    finally:
        for srv in servers:
            srv.server_close()


def test_vapid_encryption_jwt_and_push_routes(tmp_path: Path) -> None:
    import base64
    import os
    import socket
    import struct

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    from hc_commander.web.pty_ws import compute_ws_accept, encode_ws_frame, read_ws_frame
    from hc_commander.web.push import (
        build_vapid_auth_header,
        encrypt_webpush_aes128gcm,
        ensure_vapid_keys,
    )

    vapid_path = tmp_path / "vapid.json"
    vapid = ensure_vapid_keys(vapid_path)
    assert stat.S_IMODE(vapid_path.stat().st_mode) == 0o600
    assert ensure_vapid_keys(vapid_path) == vapid

    # Full RFC 8291 / 8188 encrypt -> decrypt round-trip with an ephemeral UA key.
    ua_priv = ec.generate_private_key(ec.SECP256R1())
    ua_pub_bytes = ua_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    auth_secret = os.urandom(16)
    p256dh_b64 = base64.urlsafe_b64encode(ua_pub_bytes).rstrip(b"=").decode("ascii")
    auth_b64 = base64.urlsafe_b64encode(auth_secret).rstrip(b"=").decode("ascii")
    plaintext = b'{"title":"Alert","body":"Needs input"}'
    encrypted = encrypt_webpush_aes128gcm(plaintext, p256dh_b64, auth_b64)

    salt = encrypted[:16]
    _rs, idlen = struct.unpack("!IB", encrypted[16:21])
    as_pub_bytes = encrypted[21 : 21 + idlen]
    ct = encrypted[21 + idlen :]
    as_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub_bytes)
    shared = ua_priv.exchange(ec.ECDH(), as_pub)
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes,
    ).derive(shared)
    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)
    recovered = AESGCM(cek).decrypt(nonce, ct, None)
    assert recovered == plaintext + b"\x02"

    # VAPID ES256 JWT signature verification.
    auth_hdr = build_vapid_auth_header("https://push.example/sub/1", vapid)
    assert auth_hdr.startswith("vapid t=")
    jwt_part = auth_hdr.split("t=", 1)[1].split(",", 1)[0]
    h_b64, c_b64, s_b64 = jwt_part.split(".")
    pad = "=" * ((4 - len(s_b64) % 4) % 4)
    raw_sig = base64.urlsafe_b64decode(s_b64 + pad)
    der_sig = encode_dss_signature(
        int.from_bytes(raw_sig[:32], "big"),
        int.from_bytes(raw_sig[32:], "big"),
    )
    priv_loaded = serialization.load_pem_private_key(
        vapid.private_key_pem.encode("utf-8"), password=None
    )
    assert isinstance(priv_loaded, ec.EllipticCurvePrivateKey)
    priv_loaded.public_key().verify(
        der_sig, f"{h_b64}.{c_b64}".encode("ascii"), ec.ECDSA(hashes.SHA256())
    )

    # RFC 6455 frame encode/decode round-trip over socketpair.
    assert compute_ws_accept("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
    s_a, s_b = socket.socketpair()
    try:
        s_a.sendall(encode_ws_frame(0x2, b"hello pty"))
        assert read_ws_frame(s_b) == (0x2, b"hello pty")
    finally:
        s_a.close()
        s_b.close()

    # Live server routes: /api/push/*, /api/terminals/{key}/put, /api/terminals/{key}/ws.
    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    encoded_key = quote("core1:t1", safe="")
    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
        vapid_path=vapid_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}

        with urllib.request.urlopen(f"{base}/api/push/vapid-public-key", timeout=5) as resp:
            key_body = json.loads(resp.read().decode())
            assert key_body["available"] is True
            assert key_body["public_key"] == vapid.public_key_b64url

        req_sub = urllib.request.Request(
            f"{base}/api/push/subscribe",
            data=json.dumps(
                {
                    "endpoint": "https://push.example/1",
                    "keys": {"p256dh": p256dh_b64, "auth": auth_b64},
                }
            ).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_sub, timeout=5) as resp:
            assert json.loads(resp.read().decode())["subscribed_count"] == 1

        req_unsub = urllib.request.Request(
            f"{base}/api/push/unsubscribe",
            data=json.dumps({"endpoint": "https://push.example/1"}).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_unsub, timeout=5) as resp:
            sub_res = json.loads(resp.read().decode())
            assert sub_res["removed"] is True
            assert sub_res["subscribed_count"] == 0

        # /put stages file and enqueues put command.
        req_put = urllib.request.Request(
            f"{base}/api/terminals/{encoded_key}/put",
            data=json.dumps(
                {
                    "name": "shot.png",
                    "data_base64": base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii"),
                    "expected_group": "grp",
                    "send_prompt": "Inspect {path}",
                }
            ).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_put, timeout=5) as resp:
            put_res = json.loads(resp.read().decode())
            assert put_res["ok"] is True
            assert put_res["name"] == "shot.png"
        with StateRepo(state_dir / "state.db", readonly=True) as ro:
            cmds = ro.list_commands(status=None)
            put_cmd = next(c for c in cmds if c.action == "put")
            staged = Path(json.loads(put_cmd.payload_json)["file_path"])
            assert staged.exists()

        # Interactive /ws without auth returns 401; with auth and no WS headers returns 400.
        try:
            urllib.request.urlopen(f"{base}/api/terminals/{encoded_key}/ws", timeout=5)
            raise AssertionError("expected HTTP 401")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401

        req_ws_no_upgrade = urllib.request.Request(
            f"{base}/api/terminals/{encoded_key}/ws",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            urllib.request.urlopen(req_ws_no_upgrade, timeout=5)
            raise AssertionError("expected HTTP 400")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_decision_act_rejects_terminal_less_accept_and_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    state_dir = tmp_path / "state" / "hc-commander"
    tok_path = tmp_path / "web-token"
    with StateRepo(state_dir / "state.db") as repo:
        dec = repo.upsert_decision(
            dedupe_key="ops:unit-down",
            terminal_key="",
            group_key=None,
            category="ops_health",
            summary="Service inactive",
            recommendation="Run systemctl --user status unit",
        )

    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}

        for action, extra in (
            ("accept_recommended", {}),
            ("custom_reply", {"message": "hello"}),
        ):
            req = urllib.request.Request(
                f"{base}/api/decisions/{dec.id}/act",
                data=json.dumps({"action": action, **extra}).encode(),
                headers=headers,
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(req, timeout=5)
            assert exc_info.value.code == 400
            err_body = json.loads(exc_info.value.read().decode())
            assert err_body["error"]["code"] == "NO_TARGET_TERMINAL"

        req_res = urllib.request.Request(
            f"{base}/api/decisions/{dec.id}/act",
            data=json.dumps({"action": "resolve_only"}).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_res, timeout=5) as resp:
            res_body = json.loads(resp.read().decode())
            assert res_body["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    # CLI decision act must mirror the same guard.
    with pytest.raises(CommanderError) as cli_exc:
        dispatch_decision(
            argparse.Namespace(
                decision_cmd="act",
                decision_id=dec.id,
                action="accept",
                message="",
                actor="user",
            )
        )
    assert cli_exc.value.code == "NO_TARGET_TERMINAL"

    kind, payload = dispatch_decision(
        argparse.Namespace(
            decision_cmd="act",
            decision_id=dec.id,
            action="resolve",
            message="checked",
            actor="user",
        )
    )
    assert kind == "decision_act"
    assert payload["queued"] is True
    assert payload["command"]["action"] == "decision_resolve"


def test_decision_act_rejects_accept_without_reply_prompt_and_empty_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    state_dir = tmp_path / "state" / "hc-commander"
    tok_path = tmp_path / "web-token"
    with StateRepo(state_dir / "state.db") as repo:
        dec_human_only = repo.upsert_decision(
            dedupe_key="human:only",
            terminal_key="core1:t1",
            group_key="grp",
            category="approval",
            summary="Review plan before approving",
            recommendation="Open plan.md and decide between A and B.",
            reply_prompt="",
        )
        dec_with_reply = repo.upsert_decision(
            dedupe_key="with:reply",
            terminal_key="core1:t2",
            group_key="grp",
            category="approval",
            summary="Ready to proceed",
            recommendation="Review plan.md before approving.",
            reply_prompt="implement phase 2",
        )

    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}

        # accept_recommended must NEVER fall back to human-facing recommendation.
        req_no_prompt = urllib.request.Request(
            f"{base}/api/decisions/{dec_human_only.id}/act",
            data=json.dumps({"action": "accept_recommended"}).encode(),
            headers=headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_no_prompt, timeout=5)
        assert exc_info.value.code == 400
        assert json.loads(exc_info.value.read().decode())["error"]["code"] == "NO_REPLY_PROMPT"

        # custom_reply without message returns EMPTY_MESSAGE.
        req_empty_reply = urllib.request.Request(
            f"{base}/api/decisions/{dec_with_reply.id}/act",
            data=json.dumps({"action": "custom_reply", "message": "   "}).encode(),
            headers=headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as empty_exc:
            urllib.request.urlopen(req_empty_reply, timeout=5)
        assert empty_exc.value.code == 400
        assert json.loads(empty_exc.value.read().decode())["error"]["code"] == "EMPTY_MESSAGE"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    # CLI decision act must enforce the same separation.
    with pytest.raises(CommanderError) as cli_no_prompt:
        dispatch_decision(
            argparse.Namespace(
                decision_cmd="act",
                decision_id=dec_human_only.id,
                action="accept",
                message="",
                actor="user",
            )
        )
    assert cli_no_prompt.value.code == "NO_REPLY_PROMPT"

    kind, payload = dispatch_decision(
        argparse.Namespace(
            decision_cmd="act",
            decision_id=dec_with_reply.id,
            action="accept",
            message="",
            actor="user",
        )
    )
    assert kind == "decision_act"
    assert payload["command"]["action"] == "decision_accept"
    assert json.loads(payload["command"]["payload_json"])["text"] == "implement phase 2"


def test_web_plugin_views_and_plugin_action_routes(tmp_path: Path) -> None:
    from hc_commander.domain.models import PluginActionResult, WebViewData, WebViewSpec

    class _Provider:
        plugin_id = "demo"

        def views(self):
            return (
                WebViewSpec("board", "demo", "Board", "kanban", order=10),
                WebViewSpec("broken", "demo", "Broken", "state_graph", order=20),
            )

        def render_view(self, view_id, context, params):
            if view_id == "broken":
                raise RuntimeError("boom")
            return WebViewData(
                view_id=view_id,
                kind="kanban",
                title="Demo Board",
                data={"columns": [], "filter": params.get("filters", "")},
            )

    class _Action:
        plugin_id = "demo"
        action_ids = ("do_work",)

        def execute(self, action_id, payload, context):
            return PluginActionResult(ok=True)

    reg = PluginRegistry()
    reg.register_web_view_provider(_Provider())
    reg.register_action_handler(_Action())

    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    server = create_server(
        CommanderConfig(),
        reg,
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/api/views", timeout=5) as resp:
            views = json.loads(resp.read().decode())["views"]
            assert [v["view_id"] for v in views] == ["board", "broken"]

        with urllib.request.urlopen(f"{base}/api/views/board?filters=a,b", timeout=5) as resp:
            vdata = json.loads(resp.read().decode())
            assert vdata["data"]["filter"] == "a,b"

        # Fail-open plugin view error still returns HTTP 200 with warnings.
        with urllib.request.urlopen(f"{base}/api/views/broken", timeout=5) as resp:
            bdata = json.loads(resp.read().decode())
            assert any("boom" in w for w in bdata["warnings"])

        # Unknown view returns 404.
        with pytest.raises(urllib.error.HTTPError) as exc_404:
            urllib.request.urlopen(f"{base}/api/views/nope", timeout=5)
        assert exc_404.value.code == 404

        # Unauthenticated plugin action returns 401.
        req_unauth = urllib.request.Request(
            f"{base}/api/plugins/demo/actions/do_work",
            data=b'{"ticket":"T-1"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_401:
            urllib.request.urlopen(req_unauth, timeout=5)
        assert exc_401.value.code == 401

        # Authenticated plugin action queues operator_command.
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        req_ok = urllib.request.Request(
            f"{base}/api/plugins/demo/actions/do_work",
            data=b'{"ticket":"T-1"}',
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_ok, timeout=5) as resp:
            res = json.loads(resp.read().decode())
            assert res["ok"] is True
            assert res["command_id"] > 0

        # Unknown plugin action returns 404.
        req_unk = urllib.request.Request(
            f"{base}/api/plugins/demo/actions/nope",
            data=b"{}",
            headers=headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_act_404:
            urllib.request.urlopen(req_unk, timeout=5)
        assert exc_act_404.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    index_html = (
        Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"
    ).read_text(encoding="utf-8")
    for marker in (
        'id="view-nav"',
        'id="plugin-view-section"',
        'id="unreg-init-all-btn"',
        "buildUnregInitPayload",
        "renderKanbanView",
        "renderStateGraphView",
        'id="screen-render-mode"',
        'id="screen-rich"',
        'id="screen-prompt-slot"',
        "/screen-renderer.js",
        "/screen-renderer.css",
    ):
        assert marker in index_html


def test_index_html_close_terminal_modal_protection() -> None:
    index_html = (
        Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"
    ).read_text(encoding="utf-8")

    # Old in-place double-click arming pattern must not be present.
    assert "closeArmedKey" not in index_html

    # Drawer hide button is separated from terminal termination.
    assert 'id="screen-close-btn"' in index_html
    assert ">Hide</button>" in index_html
    assert 'id="screen-close-term-btn"' in index_html
    assert 'class="sm danger-btn" id="screen-close-term-btn"' in index_html
    assert ">Terminate</button>" in index_html

    # Tiered confirmation modal elements and helpers exist.
    for marker in (
        'id="close-term-modal"',
        'id="close-term-backdrop"',
        'id="close-term-form"',
        'id="close-term-confirm-input"',
        'id="close-term-confirm-btn"',
        'id="close-term-cancel-btn"',
        "function isHighRiskClose",
        "function openCloseModal",
        "function closeCloseModal",
    ):
        assert marker in index_html


def test_index_html_terminal_clarity_and_tooltips() -> None:
    index_html = (
        Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"
    ).read_text(encoding="utf-8")

    # Drawer mode tabs use clear names with hover tooltips and persist the selected tab.
    assert 'id="screen-tab-snapshot"' in index_html
    assert ">Transcript</button>" in index_html
    assert 'id="screen-tab-pty"' in index_html
    assert ">Live PTY</button>" in index_html
    assert "hcc-screen-mode" in index_html

    # Space cards use a single Open button instead of side-by-side Control + View buttons.
    assert "data-open-terminal=" in index_html
    assert ">Open</button>" in index_html
    spaces_fn_start = index_html.index("function renderSpacesBlock(")
    spaces_fn_end = index_html.index("function wireSpaceAndGraphTriggers(")
    spaces_fn = index_html[spaces_fn_start:spaces_fn_end]
    assert "data-open-terminal" in spaces_fn
    assert "data-open-pty" not in spaces_fn
    assert "data-open-screen" not in spaces_fn

    # Drawer action buttons clarify Pause auto / Resume auto / Interrupt / Terminate with data-tip.
    actions_fn_start = index_html.index("function renderScreenTerminalActions(")
    actions_fn_end = index_html.index("function renderScreenContext(")
    actions_fn = index_html[actions_fn_start:actions_fn_end]
    for marker in (
        ">Pause auto</button>",
        ">Resume auto</button>",
        ">Interrupt</button>",
        ">Terminate</button>",
        "data-tip=",
    ):
        assert marker in actions_fn

    # Floating tooltip element and controller exist, and no em-dash slips in.
    assert 'id="hcc-tooltip"' in index_html
    assert "function showTooltip(" in index_html
    assert "—" not in index_html


def test_index_html_decision_cards_open_button_and_closed_guard() -> None:
    index_html = (
        Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"
    ).read_text(encoding="utf-8")

    assert "TIP_TERMINAL_CLOSED" in index_html
    assert "—" not in index_html

    hero_start = index_html.index("function renderActionHero(")
    hero_end = index_html.index("function renderDecisions(")
    hero_fn = index_html[hero_start:hero_end]

    dec_start = hero_end
    dec_end = index_html.index("function matchesTerminalFilter(")
    dec_fn = index_html[dec_start:dec_end]

    for fn_body, accept_attr, reply_attr in (
        (hero_fn, "data-hero-accept=", "data-hero-dec-reply="),
        (dec_fn, "data-dec-accept=", "data-dec-reply="),
    ):
        assert "const canActOnTerminal = hasTerminal && meta.live;" in fn_body
        assert "TIP_OPEN_TERMINAL" in fn_body
        assert "TIP_TERMINAL_CLOSED" in fn_body
        assert ">Closed</span>" in fn_body
        assert "canActOnTerminal && replyPrompt" in fn_body
        assert accept_attr in fn_body
        assert "Send suggested" in fn_body
        assert "<strong>Recommended action:</strong>" in fn_body
        assert "<strong>Suggested reply to agent:</strong>" in fn_body
        assert f'canActOnTerminal ? \'<button type="button" class="sm" {reply_attr}' in fn_body


def test_parse_web_spawn_config_options() -> None:
    cfg = parse_config_text(
        """
[web]
cwd_history_command = ["dir-history", "list", "--json"]
cwd_history_limit = 42
spawn_roles = ["planner", "verifier"]
"""
    )
    assert cfg.web.cwd_history_command == ("dir-history", "list", "--json")
    assert cfg.web.cwd_history_limit == 42
    assert cfg.web.spawn_roles == ("planner", "verifier")

    with pytest.raises(CommanderError) as exc_info:
        parse_config_text(
            """
[web]
cwd_history_limit = 0
"""
        )
    assert exc_info.value.code == "INVALID_CONFIG"


def test_web_spawn_options_fs_list_and_create_cwd(monkeypatch, tmp_path: Path) -> None:
    import sys

    dir_a = tmp_path / "repo-a"
    dir_b = tmp_path / "repo-b"
    dir_hidden = tmp_path / ".secret-dir"
    dir_active = tmp_path / "active-only"
    dir_root = tmp_path / "trusted-root"
    file_x = tmp_path / "notes.txt"
    for d in (dir_a, dir_b, dir_hidden, dir_active, dir_root):
        d.mkdir()
    file_x.write_text("hello", encoding="utf-8")

    missing_dir = tmp_path / "does-not-exist"
    hist_script = tmp_path / "hist.py"
    hist_script.write_text(
        "\n".join(
            [
                "import json, sys",
                "mode = sys.argv[1]",
                "if mode == 'json':",
                "    items = [",
                f"        {str(dir_b)!r}, {str(missing_dir)!r},",
                f"        {str(dir_a)!r}, {str(dir_b)!r},",
                "    ]",
                "    print(json.dumps(items))",
                "elif mode == 'lines':",
                f"    print({str(dir_a)!r})",
                f"    print({str(dir_b)!r})",
                "else:",
                "    sys.exit(2)",
            ]
        ),
        encoding="utf-8",
    )

    fake_rows = [
        {
            "terminal_key": "core1:t1",
            "address": "t1",
            "name": "t1",
            "group": "alpha-task",
            "role": "custom-op",
            "owner": "user",
            "launcher": "claude",
            "managed": True,
            "state": "live",
            "effective_status": "idle",
            "attention_rank": 3,
            "reported": True,
            "turn": 1,
            "cwd": str(dir_active),
            "where": None,
            "space_hint": None,
        },
        {
            "terminal_key": "core1:t2",
            "address": "t2",
            "name": "t2",
            "group": "alpha-task",
            "role": "lead",
            "owner": "user",
            "launcher": "codex",
            "managed": True,
            "state": "live",
            "effective_status": "working",
            "attention_rank": 4,
            "reported": True,
            "turn": 2,
            "cwd": str(dir_a),
            "where": None,
            "space_hint": None,
        },
    ]

    from hc_commander.web import spawn_options as web_spawn_options

    monkeypatch.setattr(
        web_spawn_options,
        "_fetch_live_terminals",
        lambda _s, _p: (fake_rows, [], ""),
    )
    monkeypatch.setattr(web_spawn_options, "discover_agy_models", lambda **_kw: [])

    cfg = parse_config_text(
        f"""
[core]
trusted_cwd_prefixes = [{str(dir_root)!r}]

[web]
cwd_history_command = [{sys.executable!r}, {str(hist_script)!r}, "json"]
cwd_history_limit = 50
spawn_roles = ["triage"]
"""
    )
    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    server = create_server(
        cfg,
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        auth_headers = {"Authorization": f"Bearer {token}"}

        # Unauthenticated requests are rejected.
        for route in ("/api/spawn/options", f"/api/fs/list?path={quote(str(tmp_path))}"):
            with pytest.raises(urllib.error.HTTPError) as exc_unauth:
                urllib.request.urlopen(f"{base}{route}", timeout=5)
            assert exc_unauth.value.code == 401

        # Authenticated /api/spawn/options returns groups, roles, launchers, and directory lists.
        req_opts = urllib.request.Request(f"{base}/api/spawn/options", headers=auth_headers)
        with urllib.request.urlopen(req_opts, timeout=5) as resp:
            opts = json.loads(resp.read().decode())
        assert opts["groups"] == [
            {"name": "alpha-task", "live_count": 2, "cwds": [str(dir_active), str(dir_a)]}
        ]
        assert opts["roles"][:6] == ["lead", "worker", "review", "research", "shell", "triage"]
        assert "custom-op" in opts["roles"]
        assert "claude" in opts["launchers"]
        assert [item["path"] for item in opts["cwd_history"]] == [str(dir_b), str(dir_a)]
        assert [item["path"] for item in opts["active_cwds"]] == [str(dir_active)]
        assert [item["path"] for item in opts["trusted_roots"]] == [str(dir_root)]
        assert opts["cwd_history_configured"] is True

        # Authenticated /api/fs/list hides dotfiles by default and shows them with hidden=1.
        req_fs = urllib.request.Request(
            f"{base}/api/fs/list?path={quote(str(tmp_path))}", headers=auth_headers
        )
        with urllib.request.urlopen(req_fs, timeout=5) as resp:
            fs_data = json.loads(resp.read().decode())
        names = [e["name"] for e in fs_data["entries"]]
        assert "repo-a" in names
        assert "repo-b" in names
        assert ".secret-dir" not in names
        assert "notes.txt" not in names
        assert fs_data["parent"] == str(tmp_path.parent)

        req_fs_hidden = urllib.request.Request(
            f"{base}/api/fs/list?path={quote(str(tmp_path))}&hidden=1", headers=auth_headers
        )
        with urllib.request.urlopen(req_fs_hidden, timeout=5) as resp:
            fs_hidden = json.loads(resp.read().decode())
        assert ".secret-dir" in [e["name"] for e in fs_hidden["entries"]]

        # Missing path -> 404, regular file -> 400.
        with pytest.raises(urllib.error.HTTPError) as exc_404:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/fs/list?path={quote(str(missing_dir))}", headers=auth_headers
                ),
                timeout=5,
            )
        assert exc_404.value.code == 404

        with pytest.raises(urllib.error.HTTPError) as exc_400:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/fs/list?path={quote(str(file_x))}", headers=auth_headers
                ),
                timeout=5,
            )
        assert exc_400.value.code == 400

        # POST /api/terminals/spawn persists create_cwd in operator_commands payload.
        new_dir = tmp_path / "brand-new"
        req_spawn = urllib.request.Request(
            f"{base}/api/terminals/spawn",
            data=json.dumps(
                {
                    "group": "new-grp",
                    "role": "worker",
                    "cwd": str(new_dir),
                    "create_cwd": True,
                }
            ).encode(),
            headers={**auth_headers, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_spawn, timeout=5) as resp:
            spawn_res = json.loads(resp.read().decode())
            assert spawn_res["ok"] is True

        with StateRepo(state_dir / "state.db", readonly=True) as ro:
            cmds = ro.list_commands(status="pending")
            assert len(cmds) == 1
            payload = json.loads(cmds[0].payload_json)
            assert payload["create_cwd"] is True
            assert payload["cwd"] == str(new_dir)
            assert payload["role"] == "worker"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    # Newline fallback and fail-open error handling in load_cwd_history.
    paths, err = web_spawn_options.load_cwd_history([sys.executable, str(hist_script), "lines"])
    assert err is None
    assert paths == [str(dir_a), str(dir_b)]

    paths_fail, err_fail = web_spawn_options.load_cwd_history(
        [sys.executable, str(hist_script), "fail"]
    )
    assert paths_fail == []
    assert err_fail is not None and "exited with code 2" in err_fail

    paths_missing, err_missing = web_spawn_options.load_cwd_history(["no-such-binary-xyz"])
    assert paths_missing == []
    assert err_missing is not None and "FileNotFoundError" in err_missing


def test_load_web_terminal_screen_render_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    from hc_commander.domain.models import AgentStatus, ForegroundInfo, Target
    from hc_commander.domain.screen_blocks import RenderPart, RenderTurn, ScreenView, with_revision
    from hc_commander.web import snapshot as web_snapshot

    fake_target = Target(
        core_id="c1",
        address="t1",
        name=None,
        state="live",
        cwd="/tmp/repo",
        labels={},
        status=AgentStatus(state="blocked", app="claude-code"),
        foreground=ForegroundInfo(pid=100, name="claude", argv=("claude",), cwd="/tmp/repo"),
        cols=120,
        rows=40,
    )
    screen_state = {"text": "❯ Inspect\n\n● Answer\nProceed? [y/N]"}
    read_calls: list[int] = []

    class _FakeClient:
        core_id = "c1"

        def __init__(self, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def get_terminal(self, _addr: str) -> Target:
            return fake_target

        def read_terminal(self, _addr: str, *, lines: int = 0) -> dict[str, object]:
            read_calls.append(lines)
            return {
                "text": screen_state["text"],
                "complete": True,
                "how": "screen",
                "why": None,
            }

    monkeypatch.setattr(web_snapshot, "HcClient", _FakeClient)

    raw_payload = web_snapshot.load_web_terminal_screen("c1:t1", render="raw")
    assert "view" not in raw_payload
    assert read_calls[-1] == 120

    screen_payload = web_snapshot.load_web_terminal_screen("c1:t1", render="screen")
    assert screen_payload["view"]["source"] == "screen"
    assert screen_payload["view"]["prompt"]["kind"] == "approval"
    assert read_calls[-1] == 120

    transcript_view = with_revision(
        ScreenView(
            source="transcript",
            agent="claude",
            turns=(
                RenderTurn(
                    id="turn-0",
                    role="user",
                    parts=(RenderPart(kind="markdown", text="Inspect"),),
                ),
            ),
        )
    )
    monkeypatch.setattr(
        web_snapshot,
        "load_terminal_transcript",
        lambda _target, max_turns=80: (transcript_view, None),
    )
    auto_payload = web_snapshot.load_web_terminal_screen("c1:t1", render="auto")
    assert read_calls[-1] == 0
    assert auto_payload["lines"] == 0
    assert auto_payload["view"]["source"] == "transcript"
    assert auto_payload["view"]["prompt"]["kind"] == "approval"
    assert isinstance(auto_payload.get("etag"), str) and auto_payload["etag"]

    not_mod = web_snapshot.load_web_terminal_screen(
        "c1:t1", render="auto", if_none_match=auto_payload["etag"]
    )
    assert not_mod == {"ok": True, "not_modified": True, "etag": auto_payload["etag"]}

    screen_state["text"] = "❯ Inspect\n\n● Answer\nAllow edit? [y/N]"
    changed_payload = web_snapshot.load_web_terminal_screen(
        "c1:t1", render="auto", if_none_match=auto_payload["etag"]
    )
    assert "not_modified" not in changed_payload
    assert changed_payload["etag"] != auto_payload["etag"]
    assert changed_payload["view"]["prompt"]["title"] == "Allow edit? [y/N]"

    monkeypatch.setattr(
        web_snapshot,
        "load_terminal_transcript",
        lambda _target, max_turns=80: (None, "claude_session_file_missing"),
    )
    fallback_payload = web_snapshot.load_web_terminal_screen("c1:t1", render="auto")
    assert read_calls[-1] == 120
    assert fallback_payload["lines"] == 120
    assert fallback_payload["view"]["source"] == "screen"
    assert fallback_payload["view"]["fallback_reason"] == "claude_session_file_missing"


def test_web_snapshot_orders_needs_decision_and_exposes_wait_state(
    tmp_path: Path, monkeypatch
) -> None:
    class _WaitSignals:
        plugin_id = "sig_wait"

        def collect(self, targets):
            return SignalBatch(
                plugin_id=self.plugin_id,
                entries={
                    "core1:t_wait": SignalEntry(
                        target_key="core1:t_wait",
                        wait_state=WaitState(kind="ci", label="CI #2", signature="ci:2"),
                    )
                },
            )

    t_done = Target(
        core_id="core1",
        address="t_done",
        name="done",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "a-group"},
        status=AgentStatus(state="done"),
        reported=True,
    )
    t_wait = Target(
        core_id="core1",
        address="t_wait",
        name="wait",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "b-group"},
        status=AgentStatus(state="done"),
        reported=True,
    )
    t_dec = Target(
        core_id="core1",
        address="t_dec",
        name="dec",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "z-group"},
        status=AgentStatus(state="done"),
        reported=True,
    )
    rows = [
        {
            "terminal_key": t.terminal_key,
            "address": t.address,
            "name": t.name,
            "group": t.group,
            "role": t.role,
            "owner": t.owner,
            "launcher": t.launcher,
            "managed": t.is_managed,
            "state": t.state,
            "effective_status": t.effective_status,
            "attention_rank": t.attention_rank,
            "reported": t.reported,
            "turn": t.turn,
            "cwd": t.cwd,
            "where": t.where,
        }
        for t in (t_done, t_wait, t_dec)
    ]
    monkeypatch.setattr(
        web_snapshot,
        "_fetch_live_terminals",
        lambda _s, _sock: (rows, [t_done, t_wait, t_dec], ""),
    )
    web_snapshot._SIGNAL_CACHE.clear()

    state_dir = tmp_path / "state"
    with StateRepo(state_dir / "state.db") as repo:
        repo.upsert_decision(
            dedupe_key="d-top",
            terminal_key="core1:t_dec",
            group_key="z-group",
            summary="Approve?",
        )

    reg = PluginRegistry()
    reg.register_signal_provider(_WaitSignals())
    cfg = CommanderConfig()

    st = web_snapshot.load_web_status(cfg, reg, state_dir=state_dir)
    assert st["attention_terminals"] == 1
    assert st["waiting_external_terminals"] == 1

    terms = web_snapshot.load_web_terminals(cfg, reg, state_dir=state_dir)["terminals"]
    assert [t["address"] for t in terms] == ["t_dec", "t_wait", "t_done"]
    assert terms[0]["attention_state"] == "needs_decision"
    assert terms[1]["attention_state"] == "waiting_external"
    assert terms[1]["wait_state"]["label"] == "CI #2"
    assert terms[2]["attention_state"] == "done"


def test_web_view_data_enriches_spaces_with_attention_and_wait_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hc_commander.domain.models import (
        AgentStatus,
        SignalBatch,
        SignalEntry,
        Target,
        WaitState,
        WebViewData,
        WebViewSpec,
    )
    from hc_commander.store.repo import StateRepo
    from hc_commander.web import snapshot as web_snapshot

    t_work = Target(
        core_id="core1",
        address="t_work",
        name="work",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "g-work"},
        status=AgentStatus(state="working"),
        reported=True,
    )
    t_wait = Target(
        core_id="core1",
        address="t_wait",
        name="wait",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "g-wait"},
        status=AgentStatus(state="done"),
        reported=True,
    )
    t_dec = Target(
        core_id="core1",
        address="t_dec",
        name="dec",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "g-dec"},
        status=AgentStatus(state="done"),
        reported=True,
    )
    rows = [
        {
            "terminal_key": t.terminal_key,
            "address": t.address,
            "name": t.name,
            "group": t.group,
            "role": t.role,
            "owner": t.owner,
            "launcher": t.launcher,
            "managed": t.is_managed,
            "state": t.state,
            "effective_status": t.effective_status,
            "attention_rank": t.attention_rank,
            "reported": t.reported,
            "turn": t.turn,
            "cwd": t.cwd,
            "where": t.where,
        }
        for t in (t_work, t_wait, t_dec)
    ]
    monkeypatch.setattr(
        web_snapshot,
        "_fetch_live_terminals",
        lambda _s, _sock: (rows, [t_work, t_wait, t_dec], ""),
    )
    web_snapshot._SIGNAL_CACHE.clear()

    class _Signals:
        plugin_id = "sig"

        def collect(self, targets):
            return SignalBatch(
                plugin_id=self.plugin_id,
                entries={
                    "core1:t_wait": SignalEntry(
                        target_key="core1:t_wait",
                        wait_state=WaitState(
                            kind="ci_wait",
                            label="CI #77",
                            detail="2 checks running",
                            since="2026-12-22T05:00:00Z",
                        ),
                    )
                },
            )

    class _Views:
        plugin_id = "demo"

        def views(self):
            return (
                WebViewSpec("issues", "demo", "Issues", "kanban", order=10),
                WebViewSpec("workflow", "demo", "Workflow", "state_graph", order=20),
            )

        def render_view(self, view_id, context, params):
            if view_id == "issues":
                return WebViewData(
                    view_id="issues",
                    kind="kanban",
                    title="Issues",
                    data={
                        "columns": [
                            {
                                "id": "col1",
                                "title": "Active",
                                "cards": [
                                    {
                                        "key": "T-1",
                                        "spaces": [
                                            {
                                                "terminal_key": "core1:t_work",
                                                "effective_status": "working",
                                            },
                                            {
                                                "terminal_key": "core1:t_wait",
                                                "effective_status": "done",
                                            },
                                            {
                                                "terminal_key": "core1:offline",
                                                "effective_status": "blocked",
                                            },
                                        ],
                                    }
                                ],
                            }
                        ]
                    },
                )
            return WebViewData(
                view_id="workflow",
                kind="state_graph",
                title="Workflow",
                data={
                    "items": [
                        {
                            "key": "T-2",
                            "state": "IMPLEMENTING",
                            "spaces": [{"terminal_key": "core1:t_dec"}],
                        }
                    ],
                    "unregistered_items": [
                        {"ticket": "T-3", "terminal_key": "core1:t_wait"},
                    ],
                },
            )

    state_dir = tmp_path / "state"
    with StateRepo(state_dir / "state.db") as repo:
        repo.upsert_decision(
            dedupe_key="d-1",
            terminal_key="core1:t_dec",
            group_key="g-dec",
            summary="Need decision",
        )

    reg = PluginRegistry()
    reg.register_signal_provider(_Signals())
    reg.register_web_view_provider(_Views())
    cfg = CommanderConfig()

    issues_data = web_snapshot.load_web_view_data("issues", cfg, reg, state_dir=state_dir)
    assert issues_data is not None
    spaces = issues_data["data"]["columns"][0]["cards"][0]["spaces"]
    assert spaces[0]["attention_state"] == "working"
    assert spaces[1]["attention_state"] == "waiting_external"
    assert spaces[1]["wait_state"]["label"] == "CI #77"
    assert spaces[2]["attention_state"] == "needs_decision"

    wf_data = web_snapshot.load_web_view_data("workflow", cfg, reg, state_dir=state_dir)
    assert wf_data is not None
    item_space = wf_data["data"]["items"][0]["spaces"][0]
    assert item_space["attention_state"] == "needs_decision"
    assert item_space["open_decisions"] == 1
    unreg = wf_data["data"]["unregistered_items"][0]
    assert unreg["attention_state"] == "waiting_external"
    assert unreg["wait_state"]["label"] == "CI #77"


def test_index_html_cute_agent_state_animations() -> None:
    index_html = (
        Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"
    ).read_text(encoding="utf-8")

    # --review-wait must be unmistakable violet/purple, never green/teal
    assert "--review-wait: #7c3aed;" in index_html
    assert "--review-wait: #c678dd;" in index_html
    assert "#0f8b8d" not in index_html
    assert "#56b6c2" not in index_html

    # --ci-wait must be warm amber/orange in both light and Atom One Dark
    assert "--ci-wait: #d97706;" in index_html
    assert "--ci-wait: #e5a04b;" in index_html

    for marker in (
        "@keyframes hcc-agent-roam",
        "@keyframes hcc-agent-hop",
        "@keyframes hcc-bang-pop",
        "@keyframes hcc-agent-desk-bob",
        "@keyframes hcc-desk-eyes",
        "@keyframes hcc-desk-dot",
        "@keyframes hcc-beacon-pulse",
        "@keyframes hcc-agent-ci-watch",
        "@keyframes hcc-ci-spin",
        "@keyframes hcc-ci-bar-pulse",
        "@keyframes hcc-agent-standby",
        "@keyframes hcc-wait-prop-pulse",
        "prefers-reduced-motion: reduce",
        "--bot-outline:",
        "--bot-beacon-ring:",
        "const BOT_STATE_PALETTES =",
        "const BOT_VARIANTS =",
        "function hashBotSeed",
        "function classifyBotRole",
        "function resolveBotIdentity",
        "function botMoodColor",
        "function buildBotBeaconSvg",
        "function buildBotFaceSvg",
        "function buildBotCharacterBodySvg",
        "function buildDeskPropsSvg",
        "function buildCiConsolePropSvg",
        "function buildExternalWaitPropSvg",
        "function buildBotSvg(mood, size, agentInfo)",
        "function isCiWaitState",
        "function isReviewerWaitState",
        "function classifyExternalWaitKind",
        "function formatWaitReasonBadge",
        "function resolveSpaceAgentState",
        "function summarizeSpacesMood",
        "function renderAgentMascot",
        "function renderAgentMini",
        "function terminalAttentionSignature",
        "kcard-agent-stage",
        "graph-node-agent-fo",
        "agent-bang-badge",
        "agent-desk-dots",
        "agent-ci-watch",
        "agent-ci-gear",
        "agent-ci-bars",
        "agent-standby",
        "agent-wait-prop",
        "agent-beacon-pulse",
        "waiting_review",
        "waiting_ci",
        "state-review-wait",
        "state-ci-wait",
        "mood-waiting-ci",
        "data-bot-variant=",
        "data-bot-palette=",
        "data-bot-role=",
        "data-bot-wait-kind=",
    ):
        assert marker in index_html

    for variant in ("classic", "cat", "astro", "crt", "bunny", "dj", "crown", "orb"):
        assert f'"{variant}"' in index_html

    for palette_id in (
        "work-emerald-gold",
        "work-meadow-sky",
        "work-jade-apricot",
        "work-clover-lime",
        "review-violet-gold",
        "review-orchid-rose",
        "review-plum-lilac",
        "review-amethyst-peach",
        "ci-amber-sky",
        "ci-tangerine-spark",
        "ci-marigold-steel",
        "ci-apricot-gold",
        "ext-cobalt-cyan",
        "ext-azure-gold",
        "ext-indigo-sky",
        "ext-cerulean-aqua",
        "dec-crimson-gold",
        "dec-rose-cream",
        "dec-scarlet-peach",
        "dec-ruby-amber",
    ):
        assert f'id: "{palette_id}"' in index_html


def test_index_html_bot_mascots_behavior() -> None:
    import re
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available for JS unit verification")

    index_html = (
        Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"
    ).read_text(encoding="utf-8")

    # Extract the agent-state and bot rendering slice cleanly from the main inline script.
    start = index_html.index("function isCiWaitState(waitState)")
    end = index_html.index("function stripCorePrefix(key)")
    snippet = index_html[start:end]

    # Verify resolveSpaceAgentState carries identity metadata fields.
    for field in ("terminalKey:", "spaceLabel:", "role:", "launcher:", "app:"):
        assert field in snippet

    harness = (
        "const latestTerminalByKey = {\n"
        "  'core1:t1': {\n"
        "    terminal_key: 'core1:t1', address: 't1', group: 'alpha', role: 'lead',\n"
        "    launcher: 'claude', app: 'claude-code', state: 'live', effective_status: 'working'\n"
        "  },\n"
        "  'core1:t2': {\n"
        "    terminal_key: 'core1:t2', address: 't2', group: 'alpha', role: 'review',\n"
        "    launcher: 'codex', state: 'live', effective_status: 'idle',\n"
        "    wait_state: { kind: 'review', label: 'PR #42' }\n"
        "  },\n"
        "  'core1:t3': {\n"
        "    terminal_key: 'core1:t3', address: 't3', group: 'beta', role: 'worker',\n"
        "    launcher: 'pi', state: 'live', effective_status: 'idle',\n"
        "    wait_state: { kind: 'ci_running', label: 'CI on PR #88' }\n"
        "  },\n"
        "  'core1:t4': {\n"
        "    terminal_key: 'core1:t4', address: 't4', group: 'gamma', role: 'researcher',\n"
        "    launcher: 'agy', state: 'live', effective_status: 'idle',\n"
        "    wait_state: { kind: 'merge_queue', label: 'merge queue' }\n"
        "  }\n"
        "};\n"
        "function stripCorePrefix(k) { return String(k || '').split(':').pop() || '-'; }\n"
        "function formatElapsed() { return '5m'; }\n"
        "function esc(v) {\n"
        "  return String(v == null ? '' : v)\n"
        "    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')\n"
        "    .replace(/\"/g, '&quot;');\n"
        "}\n"
        + snippet
        + "\n"
        + """
const assert = require('assert');

// 1. Metadata enrichment & wait-state classification
const a1 = resolveSpaceAgentState({ terminal_key: 'core1:t1', label: 'alpha' });
assert.strictEqual(a1.terminalKey, 'core1:t1');
assert.strictEqual(a1.spaceLabel, 'alpha');
assert.strictEqual(a1.role, 'lead');
assert.strictEqual(a1.launcher, 'claude');
assert.strictEqual(a1.app, 'claude-code');
assert.strictEqual(a1.mood, 'working');

const a2 = resolveSpaceAgentState({ terminal_key: 'core1:t2', label: 'beta' });
assert.strictEqual(a2.role, 'review');
assert.strictEqual(a2.launcher, 'codex');
assert.strictEqual(a2.mood, 'waiting_review');

const a3 = resolveSpaceAgentState({ terminal_key: 'core1:t3', label: 'ci-runner' });
assert.strictEqual(a3.mood, 'waiting_ci');
assert(a3.waitReasonBadge.includes('CI'));

const a4 = resolveSpaceAgentState({ terminal_key: 'core1:t4', label: 'merge-bot' });
assert.strictEqual(a4.mood, 'waiting_external');
assert.strictEqual(a4.externalWaitKind, 'merge');
assert(!a4.waitReasonBadge.toLowerCase().includes('zzz'));

// Verify generic CI wait kinds/labels classify as waiting_ci
for (const ws of [
  { kind: 'ci', label: 'checks' },
  { kind: 'ci_queued', label: 'queued' },
  { kind: 'gha', label: 'workflow run' },
  { kind: 'pr-flow', label: 'build checks' },
  { kind: 'external', label: 'CI #99' }
]) {
  assert.strictEqual(isCiWaitState(ws), true, 'expected CI wait for ' + JSON.stringify(ws));
}
assert.strictEqual(isCiWaitState({ kind: 'review', label: 'PR review' }), false);
assert.strictEqual(isReviewerWaitState({ kind: 'ci_running', label: 'CI checks' }), false);

// 2. Determinism, silhouette persistence across states, & state-aligned palette diversity
const variants = new Set();
const workPalettes = new Set();
for (let i = 1; i <= 8; i++) {
  const info = { terminalKey: 'core1:t' + i, spaceLabel: 'sp-' + i, mood: 'working' };
  const svgA = buildBotSvg('working', 22, info);
  const svgB = buildBotSvg('working', 22, info);
  assert.strictEqual(svgA, svgB);
  const vm = svgA.match(/data-bot-variant="([^"]+)"/);
  const pm = svgA.match(/data-bot-palette="([^"]+)"/);
  assert(vm && pm, 'expected data-bot-variant and data-bot-palette');
  assert(pm[1].startsWith('work-'), 'working bot should use green work-* palette: ' + pm[1]);
  variants.add(vm[1]);
  workPalettes.add(pm[1]);

  // Same terminal keeps identical silhouette when moving across states,
  // while shifting cleanly into each state's semantic hue family
  for (const [m, pfx] of [
    ['waiting_review', 'review-'],
    ['waiting_ci', 'ci-'],
    ['waiting_external', 'ext-'],
    ['needs_decision', 'dec-']
  ]) {
    const mSvg = buildBotSvg(m, 22, info);
    assert(mSvg.includes('data-bot-variant="' + vm[1] + '"'));
    const mp = mSvg.match(/data-bot-palette="([^"]+)"/);
    assert(mp && mp[1].startsWith(pfx), m + ' should use ' + pfx + '* palette');
  }
}
assert.strictEqual(variants.size, 8, 'expected all 8 silhouettes across 8 sequential terminals');
assert.strictEqual(workPalettes.size, 4, 'expected all 4 sub-palettes within working state');

// 3. Space-label fallback when terminalKey is absent & safe default when agentInfo omitted
const byLabelA = buildBotSvg('working', 22, { spaceLabel: 'space-only' });
const byLabelB = buildBotSvg('working', 22, { spaceLabel: 'space-only' });
assert.strictEqual(byLabelA, byLabelB);
const fallbackSvg = buildBotSvg('working', 22);
assert(fallbackSvg.includes('<svg ') && fallbackSvg.includes('viewBox="0 0 24 24"'));

// 4. Mood cues & active animations across all 5 active states
const revMascot = renderAgentMascot(a2, { size: 22 });
assert(revMascot.includes('viewBox="0 0 28 24"'));
assert(revMascot.includes('agent-desk-eyes'));
assert(revMascot.includes('data-bot-role="reviewer"'));
assert(revMascot.includes('var(--review-wait)'));

const ciMascot = renderAgentMascot(a3, { size: 22 });
assert(ciMascot.includes('viewBox="0 0 28 24"'));
assert(ciMascot.includes('agent-ci-watch'));
assert(ciMascot.includes('agent-ci-gear'));
assert(ciMascot.includes('agent-ci-bars'));
assert(ciMascot.includes('var(--ci-wait)'));
assert(!ciMascot.includes('agent-zzz-cloud'));
assert(ciMascot.includes('data-bot-role="builder"'));

const ciMini = renderAgentMini(a3);
assert(ciMini.includes('mood-waiting-ci'));
assert(!ciMini.includes('zZ'));

const extMascot = renderAgentMascot(a4, { size: 22 });
assert(extMascot.includes('viewBox="0 0 28 24"'));
assert(extMascot.includes('agent-standby'));
assert(extMascot.includes('agent-wait-prop'));
assert(extMascot.includes('data-bot-wait-kind="merge"'));
assert(extMascot.includes('data-bot-role="researcher"'));
assert(!extMascot.includes('agent-zzz-cloud'));

const extMini = renderAgentMini(a4);
assert(extMini.includes('mood-waiting-external'));
assert(!extMini.includes('zZ'));

const decInfo = {
  terminalKey: 'core1:t5', spaceLabel: 'delta', role: 'worker', mood: 'needs_decision'
};
const decMascot = renderAgentMascot(decInfo, { size: 22 });
assert(decMascot.includes('agent-beacon-pulse'));
assert(decMascot.includes('agent-bang-badge'));
assert(decMascot.includes('var(--danger)'));

const decMini = renderAgentMini(decInfo);
assert(decMini.includes('agent-bang-inline'));
assert(decMini.includes('data-bot-variant='));
assert(decMini.includes('data-bot-palette='));

const leadMascot = renderAgentMascot(a1, { size: 22 });
assert(leadMascot.includes('data-bot-role="lead"'));
assert(leadMascot.includes('var(--ok)'));

const miniLead = renderAgentMini(a1);
assert(miniLead.includes('width="16"'));
assert(miniLead.includes('data-bot-variant='));
assert(miniLead.includes('data-bot-palette='));

// 5. summarizeSpacesMood tracks waiting_ci separately from waiting_external
const summary = summarizeSpacesMood([
  { terminal_key: 'core1:t3', label: 'ci-runner' },
  { terminal_key: 'core1:t4', label: 'merge-bot' }
]);
assert.strictEqual(summary.counts.waiting_ci, 1);
assert.strictEqual(summary.counts.waiting_external, 1);
assert.strictEqual(summary.mood, 'waiting_ci');

console.log('BOT_TESTS_OK');
"""
    )

    assert re.search(r"<svg\b", snippet) is not None
    proc = subprocess.run(
        [node, "-e", harness],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr}\n{proc.stdout}"
    assert "BOT_TESTS_OK" in proc.stdout


def test_index_html_kanban_column_collapse_and_default_collapsed(tmp_path: Path) -> None:
    import re
    import shutil
    import subprocess

    from hc_commander.domain.models import WebViewData, WebViewSpec

    index_html = (
        Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"
    ).read_text(encoding="utf-8")

    for marker in (
        "--kanban-grid-cols",
        ".kanban-col.is-collapsed",
        ".kanban-col-toggle",
        ".kanban-col-chevron",
        ".kanban-col-title",
        ".kanban-col-count",
        "writing-mode: vertical-rl;",
        "writing-mode: horizontal-tb;",
        "KANBAN_COLLAPSE_STORAGE_PREFIX",
        "hcc-kanban-collapsed:",
        "function kanbanColumnKey",
        "function loadKanbanCollapseOverrides",
        "function saveKanbanCollapseOverrides",
        "function isKanbanColumnCollapsed",
        "default_collapsed",
        'aria-expanded="',
        "Collapse column",
        "Expand column",
        "data-kb-col-toggle",
        'id="kb-expand-all-btn"',
        "Expand folded",
        "has-search-matches",
    ):
        assert marker in index_html

    # Verify /api/views/<view_id> preserves optional default_collapsed on Kanban columns.
    class _CollapseViewProvider:
        plugin_id = "demo"

        def views(self):
            return (WebViewSpec("board", "demo", "Board", "kanban", order=10),)

        def render_view(self, view_id, context, params):
            return WebViewData(
                view_id=view_id,
                kind="kanban",
                title="Board",
                data={
                    "columns": [
                        {
                            "id": "open",
                            "title": "OPEN",
                            "default_collapsed": True,
                            "count": 1,
                            "cards": [{"key": "ITEM-1", "summary": "Backlog item"}],
                        },
                        {
                            "id": "active",
                            "title": "ACTIVE",
                            "count": 0,
                            "cards": [],
                        },
                    ]
                },
            )

    reg = PluginRegistry()
    reg.register_web_view_provider(_CollapseViewProvider())
    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    server = create_server(
        CommanderConfig(),
        reg,
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/views/board", timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        cols = payload["data"]["columns"]
        assert cols[0]["default_collapsed"] is True
        assert "default_collapsed" not in cols[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    # Syntax-check inline JS and exercise collapse state helpers when Node is available.
    node_bin = shutil.which("node")
    if node_bin:
        scripts = re.findall(r"<script>([\s\S]*?)</script>", index_html)
        assert scripts
        main_script = scripts[-1]
        syntax = subprocess.run(
            [node_bin, "--check"],
            input=main_script,
            text=True,
            capture_output=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr

        helper_match = re.search(
            r"(function kanbanCollapseViewKey[\s\S]*?)function renderKanbanView\(",
            main_script,
        )
        assert helper_match is not None
        harness = (
            "const store = {};\n"
            "const localStorage = {\n"
            "  getItem(k) { return k in store ? store[k] : null; },\n"
            "  setItem(k, v) { store[k] = String(v); }\n"
            "};\n"
            "let activeMainView = 'issues';\n"
            "const kanbanCollapseMemory = {};\n"
            "const KANBAN_COLLAPSE_STORAGE_PREFIX = 'hcc-kanban-collapsed:';\n"
            + helper_match.group(1)
            + "\n"
            "const openCol = { id: '700', title: 'OPEN', default_collapsed: true };\n"
            "const devCol = { id: '503', title: 'DEVELOP' };\n"
            "const assertEq = (a, b, msg) => { if (a !== b) throw new Error(msg); };\n"
            "const initOv = loadKanbanCollapseOverrides('issues');\n"
            "assertEq(isKanbanColumnCollapsed(openCol, 0, initOv), true, 'default_collapsed');\n"
            "assertEq(isKanbanColumnCollapsed(devCol, 1, initOv), false, 'default_expanded');\n"
            "saveKanbanCollapseOverrides('issues', { '700': false, '503': true });\n"
            "const reloaded = loadKanbanCollapseOverrides('issues');\n"
            "assertEq(isKanbanColumnCollapsed(openCol, 0, reloaded), false, 'override_expand');\n"
            "assertEq(isKanbanColumnCollapsed(devCol, 1, reloaded), true, 'override_collapse');\n"
            "const otherView = loadKanbanCollapseOverrides('other');\n"
            "assertEq(isKanbanColumnCollapsed(openCol, 0, otherView), true, 'view_isolation');\n"
            "console.log('OK');\n"
        )
        run = subprocess.run(
            [node_bin, "-e", harness],
            text=True,
            capture_output=True,
            check=False,
        )
        assert run.returncode == 0, run.stderr
        assert run.stdout.strip() == "OK"


def test_web_screen_http_etag_304_and_gzip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hc_commander.domain.models import AgentStatus, ForegroundInfo
    from hc_commander.domain.screen_blocks import RenderPart, RenderTurn, ScreenView, with_revision

    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    encoded_key = quote("c1:t1", safe="")
    fake_target = Target(
        core_id="c1",
        address="t1",
        name=None,
        state="live",
        cwd="/tmp/repo",
        labels={},
        status=AgentStatus(state="idle", app="claude-code"),
        foreground=ForegroundInfo(pid=100, name="claude", argv=("claude",), cwd="/tmp/repo"),
        cols=120,
        rows=40,
    )
    long_text = "Detailed output " * 120
    transcript_view = with_revision(
        ScreenView(
            source="transcript",
            agent="claude",
            turns=(
                RenderTurn(
                    id="turn-0",
                    role="assistant",
                    parts=(RenderPart(kind="markdown", text=long_text),),
                ),
            ),
        )
    )

    class _FakeClient:
        core_id = "c1"

        def __init__(self, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def get_terminal(self, _addr: str) -> Target:
            return fake_target

        def read_terminal(self, _addr: str, *, lines: int = 0) -> dict[str, object]:
            return {"text": "❯ ", "complete": True, "how": "screen", "why": None}

    monkeypatch.setattr(web_snapshot, "HcClient", _FakeClient)
    monkeypatch.setattr(
        web_snapshot,
        "load_terminal_transcript",
        lambda _target, max_turns=80: (transcript_view, None),
    )

    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{port}/api/terminals/{encoded_key}/screen?lines=120&render=auto"

        # 1. Compressed GET returns ETag, Content-Encoding: gzip, Vary, and strips internal "etag".
        req_gz = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req_gz, timeout=5) as resp:
            assert resp.status == 200
            etag = resp.headers.get("ETag")
            assert etag
            assert resp.headers.get("Content-Encoding") == "gzip"
            assert "Accept-Encoding" in (resp.headers.get("Vary") or "")
            raw_json = gzip.decompress(resp.read()).decode("utf-8")
            data = json.loads(raw_json)
            assert "etag" not in data
            assert data["view"]["source"] == "transcript"

        # 2. Conditional GET with matching ETag returns 304 Not Modified with empty body.
        req_304 = urllib.request.Request(
            url, headers={"Accept-Encoding": "gzip", "If-None-Match": etag}
        )
        try:
            urllib.request.urlopen(req_304, timeout=5)
            raise AssertionError("expected HTTP 304")
        except urllib.error.HTTPError as exc:
            assert exc.code == 304
            assert exc.headers.get("ETag") == etag
            assert exc.read() == b""

        # 3. Accept-Encoding: gzip;q=0 returns uncompressed JSON.
        req_plain = urllib.request.Request(url, headers={"Accept-Encoding": "gzip;q=0"})
        with urllib.request.urlopen(req_plain, timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Encoding") is None
            plain_data = json.loads(resp.read().decode("utf-8"))
            assert "etag" not in plain_data
            assert plain_data["view"]["source"] == "transcript"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_index_html_mobile_open_drawer_ergonomics() -> None:
    assets_dir = Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets"
    index_html = (assets_dir / "index.html").read_text(encoding="utf-8")
    sr_css = (assets_dir / "screen-renderer.css").read_text(encoding="utf-8")
    sr_js = (assets_dir / "screen-renderer.js").read_text(encoding="utf-8")

    # Mobile drawer controls, body scroll lock, visualViewport keyboard handling, safe areas,
    # landscape support, touch-safe tooltips, and readable mobile Live PTY floor.
    for marker in (
        'id="screen-options-btn"',
        'id="screen-drawer-details"',
        'id="screen-keys-toggle-btn"',
        'id="screen-auth-note" class="screen-auth-banner"',
        "html.screen-open, body.screen-open",
        "overscroll-behavior: contain;",
        "var(--screen-vh, 100dvh)",
        "var(--screen-vtop, 0px)",
        "env(safe-area-inset-top)",
        "env(safe-area-inset-bottom)",
        "@media (max-width: 900px), (max-height: 540px)",
        "@media (max-height: 540px) and (min-width: 600px)",
        "window.visualViewport",
        "function syncScreenViewport()",
        "function autoResizeScreenInput()",
        "function supportsHoverTooltips()",
        "is-kbd-open",
        "PTY_FONT_MIN_MOBILE",
        ".screen-context-inner",
        ':root[data-theme="dark"] #screen-send-btn',
    ):
        assert marker in index_html, f"missing mobile drawer marker: {marker}"

    # No prefers-color-scheme or em-dash regressions.
    assert "prefers-color-scheme" not in index_html
    assert "—" not in index_html

    # Screen renderer mobile touch scrolling, safe-area padding, and keyboard-open compaction.
    for marker in (
        "overscroll-behavior: contain;",
        "-webkit-overflow-scrolling: touch;",
        "env(safe-area-inset-left)",
        ".screen-panel.is-kbd-open .sr-prompt-detail",
        "@media (max-width: 900px), (max-height: 540px)",
    ):
        assert marker in sr_css, f"missing screen-renderer.css marker: {marker}"
    assert "scrollToBottomIfFollowing" in sr_js


def test_spawn_options_launcher_models_discovery_cache_and_fail_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from hc_commander.web import spawn_options as web_spawn_options

    parsed = web_spawn_options.parse_agy_models_output(
        "\r⠋ Fetching available models...\r"
        "gemini-4-neon-high\tGemini Neon (High)\n"
        "gemini-4-hydrogen-high   Gemini Hydrogen (High)\n"
        "gemini-4-neon-high\tDuplicate Should Skip\n"
        "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
    )
    assert parsed == [
        {"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"},
        {"id": "gemini-4-hydrogen-high", "label": "Gemini Hydrogen (High)"},
        {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
    ]

    # Dynamic discovery + memory cache.
    web_spawn_options.clear_launcher_models_cache()
    calls = 0
    seen_timeouts: list[float | None] = []

    def _fake_run(cmd, **kwargs):
        nonlocal calls
        calls += 1
        seen_timeouts.append(kwargs.get("timeout"))
        assert cmd == ["agy", "models"]
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="gemini-4-neon-high\tGemini Neon (High)\n",
            stderr="",
        )

    monkeypatch.setattr(web_spawn_options.shutil, "which", lambda exe: "/usr/bin/agy")
    monkeypatch.setattr(web_spawn_options.subprocess, "run", _fake_run)

    first = web_spawn_options.discover_agy_models()
    second = web_spawn_options.discover_agy_models()
    assert first == [{"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"}]
    assert second == first
    assert calls == 1
    assert seen_timeouts == [10.0]

    # Retain last known non-empty cache if a later refresh after expiry fails/times out.
    def _timeout_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout") or 10.0)

    monkeypatch.setattr(web_spawn_options.subprocess, "run", _timeout_run)
    assert web_spawn_options.discover_agy_models(force_refresh=True) == first

    # Cold timeout after clearing cache still fails open to [].
    web_spawn_options.clear_launcher_models_cache()
    assert web_spawn_options.discover_agy_models() == []

    # build_launcher_models per family.
    lm = web_spawn_options.build_launcher_models(
        [
            "ay",
            "agy",
            "ai-agent",
            "claude",
            "claude-cubrid",
            "ai-round",
            "ai-best",
            "ai0",
            "codex",
            "codex-cubrid",
            "pi",
            "shell",
        ],
        agy_models=[{"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"}],
    )
    assert lm["ay"]["models"] == [{"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"}]
    assert lm["agy"]["models"] == [{"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"}]
    assert "xhigh" in lm["ay"]["efforts"]
    ai_agent_ids = [m["id"] for m in lm["ai-agent"]["models"]]
    assert ai_agent_ids == ["gemini-4-neon-high", "opus", "sonnet", "haiku"]
    for claude_name in ("claude", "claude-cubrid", "ai-round", "ai-best", "ai0"):
        assert [m["id"] for m in lm[claude_name]["models"]] == ["opus", "sonnet", "haiku"]
        assert lm[claude_name]["efforts"] == ["low", "medium", "high", "xhigh"]
        assert lm[claude_name]["allow_custom"] is True
    assert lm["codex"]["models"] == []
    assert lm["codex"]["efforts"] == []
    assert lm["codex"]["allow_custom"] is True
    assert lm["codex-cubrid"]["allow_custom"] is True
    assert lm["pi"]["allow_custom"] is True


def test_web_spawn_forwards_model_effort_and_openapi(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hc_commander.web import spawn_options as web_spawn_options

    monkeypatch.setattr(web_spawn_options, "_fetch_live_terminals", lambda _s, _p: ([], [], ""))
    monkeypatch.setattr(
        web_spawn_options,
        "discover_agy_models",
        lambda **_kw: [{"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"}],
    )

    spec = build_openapi_spec("0.1.0")
    spawn_props = spec["paths"]["/api/terminals/spawn"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]["properties"]
    assert spawn_props["model"] == {"type": "string"}
    assert spawn_props["effort"] == {"type": "string"}
    assert spawn_props["on_existing"]["enum"] == ["fail", "reuse", "new"]

    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        auth_headers = {"Authorization": f"Bearer {token}"}

        req_opts = urllib.request.Request(f"{base}/api/spawn/options", headers=auth_headers)
        with urllib.request.urlopen(req_opts, timeout=5) as resp:
            opts = json.loads(resp.read().decode())
        assert "launcher_models" in opts
        assert [m["id"] for m in opts["launcher_models"]["claude"]["models"]] == [
            "opus",
            "sonnet",
            "haiku",
        ]
        assert opts["launcher_models"]["agy"]["models"] == [
            {"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"}
        ]

        # Valid spawn with model, effort, and on_existing=new.
        req_spawn = urllib.request.Request(
            f"{base}/api/terminals/spawn",
            data=json.dumps(
                {
                    "group": "hc-commander",
                    "role": "commander",
                    "launcher": "agy",
                    "model": "gemini-4-neon-high",
                    "effort": "high",
                    "on_existing": "new",
                    "prompt": "/hcc-commander",
                }
            ).encode(),
            headers={**auth_headers, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_spawn, timeout=5) as resp:
            spawn_res = json.loads(resp.read().decode())
        assert spawn_res["ok"] is True

        with StateRepo(state_dir / "state.db", readonly=True) as ro:
            cmds = ro.list_commands(status="pending")
            assert len(cmds) == 1
            payload = json.loads(cmds[0].payload_json)
            assert payload["model"] == "gemini-4-neon-high"
            assert payload["effort"] == "high"
            assert payload["on_existing"] == "new"
            assert payload["group"] == "hc-commander"
            assert payload["role"] == "commander"

        # Invalid on_existing is rejected with 400.
        req_bad = urllib.request.Request(
            f"{base}/api/terminals/spawn",
            data=json.dumps({"group": "hc-commander", "on_existing": "overwrite"}).encode(),
            headers={**auth_headers, "Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_bad:
            urllib.request.urlopen(req_bad, timeout=5)
        assert exc_bad.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_index_html_commander_tab_and_detection_behavior() -> None:
    import shutil
    import subprocess

    index_html = (
        Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"
    ).read_text(encoding="utf-8")

    for marker in (
        'data-main-view="commander"',
        'id="commander-view-section"',
        'id="commander-sessions-slot"',
        'id="commander-launch-slot"',
        'id="mnav-commander-btn"',
        'id="spawn-model-select"',
        'id="spawn-model-custom"',
        'id="spawn-effort"',
        'window.location.hash = "view=commander"',
        "function findCommanderSessions",
        "function populateLauncherModelControls",
        "function renderCommanderView",
        "function pickDefaultCommanderCwd",
    ):
        assert marker in index_html, f"missing commander UI marker: {marker}"
    assert "—" not in index_html

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available for JS unit verification")

    start = index_html.index("/* ---- HC Commander detection and launcher model helpers ---- */")
    end = index_html.index("/* ---- End HC Commander detection and launcher model helpers ---- */")
    snippet = index_html[start:end]

    harness = (
        "function esc(v) { return String(v == null ? '' : v); }\n"
        "let spawnOptionsData = null;\n"
        + snippet
        + """
const assert = require('assert');

// Priority order: role > group > name > hcc.commander doc > cwd/title/first_message
const terminals = [
  {
    terminal_key: 'c1:t_finished', address: 't_finished', name: 'hc-commander',
    group: 'hc-commander', role: 'commander', state: 'finished', effective_status: 'finished',
    cwd: '/work/hc-commander'
  },
  {
    terminal_key: 'c1:t_text', address: 't_text', name: 'misc-a',
    group: 'other', role: 'lead', state: 'live', effective_status: 'idle',
    cwd: '/work/app', title: 'Session running /hcc-commander'
  },
  {
    terminal_key: 'c1:t_cwd', address: 't_cwd', name: 'misc-b',
    group: 'other', role: 'lead', state: 'live', effective_status: 'idle',
    cwd: '/home/dev/gh/hc-commander/'
  },
  {
    terminal_key: 'c1:t_doc', address: 't_doc', name: 'agent-doc',
    group: 'ops', role: 'lead', state: 'live', effective_status: 'idle',
    cwd: '/work/ops'
  },
  {
    terminal_key: 'c1:t_name', address: 't_name', name: 'HC-Commander-2',
    group: 'ops', role: 'lead', state: 'live', effective_status: 'idle',
    cwd: '/work/ops'
  },
  {
    terminal_key: 'c1:t_group', address: 't_group', name: 'lead-1',
    group: 'hc-commander', role: 'lead', state: 'live', effective_status: 'idle',
    cwd: '/work/ops'
  },
  {
    terminal_key: 'c1:t_role', address: 't_role', name: 'boss',
    group: 'misc', role: 'commander', state: 'live', effective_status: 'idle',
    cwd: '/work/ops'
  },
  {
    terminal_key: 'c1:t_unrelated', address: 't_unrelated', name: 'worker-9',
    group: 'task-9', role: 'worker', state: 'live', effective_status: 'working',
    cwd: '/work/other', title: 'Building tests'
  }
];

const found = findCommanderSessions(terminals, { from_terminal: 't_doc' });
assert.deepStrictEqual(
  found.map(f => f.terminal.address),
  ['t_role', 't_group', 't_name', 't_doc', 't_cwd', 't_text']
);
assert.strictEqual(found[0].matchPriority, 1);
assert.strictEqual(found[1].matchPriority, 2);
assert.strictEqual(found[2].matchPriority, 3);
assert.strictEqual(found[3].matchPriority, 4);
assert.strictEqual(found[4].matchPriority, 5);
assert.strictEqual(found[5].matchPriority, 5);

// Smart default cwd & prompt composition.
const opts = {
  default_launcher: 'ay',
  launchers: ['ai-agent', 'ay', 'claude', 'codex'],
  launcher_models: {
    ay: {
      models: [{ id: 'gemini-4-neon-high', label: 'Gemini Neon (High)' }],
      efforts: ['low', 'high'],
      allow_custom: true
    },
    claude: {
      models: [{ id: 'opus', label: 'Claude Opus' }],
      efforts: ['low', 'medium', 'high', 'xhigh'],
      allow_custom: true
    }
  },
  cwd_history: [{ path: '/work/foo' }, { path: '/work/hc-commander' }],
  home: '/home/dev'
};
assert.strictEqual(pickDefaultCommanderCwd([], opts), '/work/hc-commander');
assert.strictEqual(
  pickDefaultCommanderCwd([{ terminal: { cwd: '/custom/cmd' } }], opts),
  '/custom/cmd'
);
assert.deepStrictEqual(pickQuickLaunchers(opts.launchers), ['ay', 'ai-agent', 'claude', 'codex']);
assert.strictEqual(buildCommanderPrompt('/hcc-commander', ''), '/hcc-commander');
assert.strictEqual(
  buildCommanderPrompt('/hcc-commander', 'Check open PRs'),
  '/hcc-commander\\n\\nCheck open PRs'
);
assert.strictEqual(resolveEffectiveLauncher('', opts), 'ay');
assert.strictEqual(getLauncherModelMeta('ay', opts).models[0].id, 'gemini-4-neon-high');
console.log('COMMANDER_JS_OK');
"""
    )
    proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node test failed: {proc.stderr}\n{proc.stdout}"
    assert "COMMANDER_JS_OK" in proc.stdout


def test_index_html_action_hero_links_top_nav_and_global_search() -> None:
    import shutil
    import subprocess

    index_html = (
        Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"
    ).read_text(encoding="utf-8")

    # Generic OSS core invariants.
    assert "—" not in index_html
    assert "prefers-color-scheme" not in index_html
    assert "jira.cubrid.org" not in index_html
    assert "CUBRID/cubrid" not in index_html

    # Sticky top bar with #view-nav and #terminal-search sits ABOVE #action-hero.
    pos_top_bar = index_html.index('id="workspace-top-bar"')
    pos_view_nav = index_html.index('id="view-nav"')
    pos_search = index_html.index('id="terminal-search"')
    pos_hero = index_html.index('id="action-hero"')
    pos_decisions = index_html.index('id="decisions-section"')
    assert pos_top_bar < pos_view_nav < pos_search < pos_hero < pos_decisions

    for marker in (
        'id="terminal-search-clear"',
        'id="top-search-match"',
        "ACTION_HERO_COLLAPSED_KEY",
        'id="action-hero-collapse-btn"',
        "action-hero-compact",
        'data-hero-goto-overview="1"',
        'data-clear-search="1"',
        "action-ext-link",
        "function collectActionLinks",
        "function renderActionLinks",
        "function setWorkspaceSearchQuery",
        "function updateTopSearchUi",
        "matchesDecisionSearch",
        "matchesTerminalSearch",
        "matchesCommanderSessionSearch",
        "matchesGraphItemSearch",
        "Action Required (",
    ):
        assert marker in index_html, f"missing Action Hero / Top Nav UX marker: {marker}"

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available for JS unit verification")

    start = index_html.index("/* ---- Action link extraction and workspace search helpers ---- */")
    end = index_html.index(
        "/* ---- End action link extraction and workspace search helpers ---- */"
    )
    snippet = index_html[start:end]

    harness = (
        "function esc(v) {"
        "  return String(v == null ? '' : v)"
        "    .replace(/&/g, '&amp;').replace(/</g, '&lt;')"
        "    .replace(/>/g, '&gt;').replace(/\"/g, '&quot;');"
        "}\n"
        + snippet
        + """
const assert = require('assert');

// 1. XSS filtering and protocol enforcement.
assert.strictEqual(normalizeSafeHttpUrl('javascript:alert(1)'), null);
assert.strictEqual(normalizeSafeHttpUrl('JAVASCRIPT:alert(1)'), null);
assert.strictEqual(normalizeSafeHttpUrl('data:text/html,<script>alert(1)</script>'), null);
assert.strictEqual(normalizeSafeHttpUrl('vbscript:msgbox(1)'), null);
assert.strictEqual(normalizeSafeHttpUrl('/relative/path'), null);
assert.strictEqual(
  normalizeSafeHttpUrl('https://github.com/acme/app/pull/42'),
  'https://github.com/acme/app/pull/42'
);

// 2. collectActionLinks merges terminal.links, wait_state.url, and inline text URLs,
//    rejects unsafe schemes, trims trailing punctuation, deduplicates in order, and formats labels.
const term = {
  terminal_key: 'c1:t1',
  address: 't1',
  name: 'worker-42',
  group: 'PROJ-42-pr-123',
  role: 'worker',
  cwd: '/work/proj-42',
  effective_status: 'blocked',
  attention_state: 'needs_decision',
  badges: [{ label: 'PROJ-42' }, { label: 'PR #123' }],
  links: [
    { label: 'Evil', url: 'javascript:alert(1)' },
    { label: 'JIRA', url: 'https://tracker.example.com/browse/PROJ-42' },
    { label: 'PR', url: 'https://github.com/acme/repo/pull/123' },
    { label: 'PR #123 duplicate', url: 'https://github.com/acme/repo/pull/123' }
  ],
  wait_state: {
    kind: 'ci',
    label: 'CI running',
    url: 'https://github.com/acme/repo/actions/runs/778899'
  },
  triage: {
    summary: 'See (https://tracker.example.com/browse/PROJ-99), https://github.com/acme/repo/pull/123.',
    recommendation:
      'Inspect https://docs.example.org/guides/deploy?step=2]; ignore javascript:void(0).'
  }
};

const collected = collectActionLinks(term, [term.triage.summary, term.triage.recommendation]);
assert.deepStrictEqual(collected, [
  { label: 'JIRA PROJ-42', url: 'https://tracker.example.com/browse/PROJ-42' },
  { label: 'PR #123', url: 'https://github.com/acme/repo/pull/123' },
  { label: 'Run #778899', url: 'https://github.com/acme/repo/actions/runs/778899' },
  { label: 'PROJ-99', url: 'https://tracker.example.com/browse/PROJ-99' },
  { label: 'docs.example.org/deploy', url: 'https://docs.example.org/guides/deploy?step=2' }
]);

// 3. renderActionLinks escapes attributes and uses rel="noopener noreferrer".
const rendered = renderActionLinks([
  { label: 'PR #123 <ok>', url: 'https://github.com/acme/repo/pull/123?a=1&b="x"' }
]);
assert(rendered.includes('class="action-ext-link"'));
assert(rendered.includes('target="_blank" rel="noopener noreferrer"'));
assert(rendered.includes('PR #123 &lt;ok&gt;'));
assert(!rendered.includes('<ok>'));
assert(rendered.includes('&amp;b=&quot;x&quot;'));
assert.strictEqual(renderActionLinks([]), '');

// 4. Cross-view search matchers cover terminal metadata, badges, and collected links.
const decision = {
  id: 7,
  terminal_key: 'c1:t1',
  group_key: 'PROJ-42-pr-123',
  category: 'ci_failure',
  status: 'open',
  summary: 'Approval required for rollback',
  recommendation: 'Check https://tracker.example.com/browse/PROJ-42 before retrying'
};
const meta = { short: 't1', sub: 'PROJ-42-pr-123', live: true, terminal: term };
assert.strictEqual(matchesDecisionSearch(decision, meta, 'PROJ-42'), true);
assert.strictEqual(matchesDecisionSearch(decision, meta, '778899'), true);
assert.strictEqual(matchesDecisionSearch(decision, meta, 'rollback'), true);
assert.strictEqual(matchesDecisionSearch(decision, meta, 'nonexistent-xyz'), false);

assert.strictEqual(matchesTerminalSearch(term, 'PROJ-99'), true);
assert.strictEqual(matchesTerminalSearch(term, 'docs.example.org'), true);
assert.strictEqual(matchesTerminalSearch(term, 'worker'), true);
assert.strictEqual(matchesTerminalSearch(term, 'missing-token'), false);

const cmdEntry = { terminal: term, matchReason: 'role=commander' };
assert.strictEqual(matchesCommanderSessionSearch(cmdEntry, 'PROJ-42'), true);
assert.strictEqual(matchesCommanderSessionSearch(cmdEntry, 'commander'), true);
assert.strictEqual(matchesCommanderSessionSearch(cmdEntry, 'other-box'), false);

const graphItem = {
  key: 'PROJ-42',
  state: 'PR_OPEN',
  summary: 'Fix cache race',
  pr_number: 123,
  spaces: [{ label: 'proj-42-space', cwd: '/work/proj-42' }]
};
assert.strictEqual(matchesGraphItemSearch(graphItem, 'PR #123'), true);
assert.strictEqual(matchesGraphItemSearch(graphItem, 'proj-42-space'), true);
assert.strictEqual(matchesGraphItemSearch(graphItem, 'no-match'), false);

console.log('ACTION_HERO_UX_JS_OK');
"""
    )
    proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node test failed: {proc.stderr}\n{proc.stdout}"
    assert "ACTION_HERO_UX_JS_OK" in proc.stdout


def test_web_decisions_detail_suggested_replies_and_act_dispatch(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    with StateRepo(state_dir / "state.db") as repo:
        dec_multi = repo.upsert_decision(
            dedupe_key="multi:choice",
            terminal_key="core1:t1",
            group_key="grp",
            category="scope",
            summary="Choose implementation strategy",
            recommendation="Pick Option A to ship quickly or Option B to wait.",
            reply_prompt="",
            detail={
                "next_step": "Choose an option",
                "suggested_replies": [
                    {"label": "Option A", "prompt": "implement option A now"},
                    {"label": "Option B", "prompt": "wait for upstream PR"},
                ],
            },
        )
        dec_default = repo.upsert_decision(
            dedupe_key="single:default",
            terminal_key="core1:t2",
            group_key="grp",
            category="approval",
            summary="Proceed with default",
            recommendation="Recommended to proceed.",
            reply_prompt="proceed with default",
        )

    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}

        # GET /api/decisions exposes parsed detail dict alongside detail_json.
        with urllib.request.urlopen(f"{base}/api/decisions?status=open", timeout=5) as resp:
            body = json.loads(resp.read().decode())
        by_id = {d["id"]: d for d in body["decisions"]}
        assert by_id[dec_multi.id]["detail"]["suggested_replies"] == [
            {"label": "Option A", "prompt": "implement option A now"},
            {"label": "Option B", "prompt": "wait for upstream PR"},
        ]
        assert by_id[dec_default.id]["detail"] == {}

        # accept_recommended with empty reply_prompt & empty message still fails NO_REPLY_PROMPT.
        req_empty = urllib.request.Request(
            f"{base}/api/decisions/{dec_multi.id}/act",
            data=json.dumps({"action": "accept_recommended"}).encode(),
            headers=headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_empty, timeout=5)
        assert exc_info.value.code == 400
        assert json.loads(exc_info.value.read().decode())["error"]["code"] == "NO_REPLY_PROMPT"

        # custom_reply with chosen suggested_replies prompt succeeds and queues decision_reply.
        req_choice = urllib.request.Request(
            f"{base}/api/decisions/{dec_multi.id}/act",
            data=json.dumps(
                {"action": "custom_reply", "message": "implement option A now"}
            ).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_choice, timeout=5) as resp:
            res_choice = json.loads(resp.read().decode())
        assert res_choice["ok"] is True

        # accept_recommended with explicit message override + force=True passes force into payload.
        req_override = urllib.request.Request(
            f"{base}/api/decisions/{dec_multi.id}/act",
            data=json.dumps(
                {"action": "accept_recommended", "message": "wait for upstream PR", "force": True}
            ).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_override, timeout=5) as resp:
            res_override = json.loads(resp.read().decode())
        assert res_override["ok"] is True

        with StateRepo(state_dir / "state.db", readonly=True) as ro:
            cmds = {c.id: c for c in ro.list_commands(status="pending")}
        c1 = cmds[res_choice["command_id"]]
        assert c1.action == "decision_reply"
        c1_payload = json.loads(c1.payload_json)
        assert c1_payload["text"] == "implement option A now"
        assert "force" not in c1_payload
        c2 = cmds[res_override["command_id"]]
        assert c2.action == "decision_accept"
        c2_payload = json.loads(c2.payload_json)
        assert c2_payload["text"] == "wait for upstream PR"
        assert c2_payload["force"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_index_html_send_suggested_extra_urgent_quick_choices_and_manual_cue() -> None:
    import shutil
    import subprocess

    index_html = (
        Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"
    ).read_text(encoding="utf-8")

    assert "—" not in index_html
    for marker in (
        "TIP_SEND_SUGGESTED_TERM",
        "TIP_QUICK_REPLY",
        "TIP_MANUAL_ACTION",
        "function parseDecisionDetail(",
        "function getSuggestedReplies(",
        "function renderSuggestedRepliesBar(",
        "data-hero-term-accept=",
        "[data-hero-quick-reply]",
        "[data-dec-quick-reply]",
        "manual-action-pill",
        ">Manual action</span>",
    ):
        assert marker in index_html, f"missing marker: {marker}"

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available for JS unit verification")

    start = index_html.index("/* ---- Action link extraction and workspace search helpers ---- */")
    end = index_html.index("function matchesTerminalFilter(")
    snippet = index_html[start:end]

    harness = (
        """
const assert = require('assert');
function esc(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
function basename(p) { return String(p || '').split('/').pop() || ''; }
function formatRelTime() { return '1m ago'; }
function stateClass(s) { return 'state-' + s; }
function stripCorePrefix(k) { return String(k || '').split(':').pop(); }
function buildServerPendingMap() { return new Map(); }
function getPendingState() { return null; }
function renderQueuedControls() { return ''; }
function renderInlineError() { return ''; }
function wireInlineQueueActions() {}
function showToast() {}
function openScreen() {}
function saveActionHeroCollapsed() {}
function switchMainView() {}
const TIP_OPEN_TERMINAL = 'open';
const TIP_TERMINAL_CLOSED = 'closed';
const TIP_SEND_SUGGESTED = 'send dec';
const TIP_SEND_SUGGESTED_TERM = 'send term';
const TIP_QUICK_REPLY = 'quick reply';
const TIP_MANUAL_ACTION = 'manual action tip';
const TIP_REPLY_DECISION = 'reply dec';
const TIP_RESOLVE_DECISION = 'resolve dec';
const TIP_RESUME_AUTO = 'resume';

let authenticated = true;
let activeMainView = 'overview';
let actionHeroCollapsed = false;
let terminalQuery = '';
let selectedTerminalKey = null;
let activeHeroReplyKey = null;
let activeReplyDecisionId = null;
const heroReplyDrafts = {};
const replyDrafts = {};

const latestTerminals = [
  {
    terminal_key: 'c1:t1', address: 't1', group: 'grp-a',
    attention_state: 'needs_decision', effective_status: 'done',
    paused: true, pause_reason: 'escalate'
  },
  {
    terminal_key: 'c1:t2', address: 't2', group: 'grp-b',
    attention_state: 'needs_decision', effective_status: 'done',
    paused: true, pause_reason: 'escalate'
  },
  {
    terminal_key: 'c1:t3', address: 't3', group: 'grp-extra',
    attention_state: 'needs_decision', effective_status: 'done',
    paused: true, pause_reason: 'escalate',
    triage: {
      summary: 'Waiting on confirmation',
      recommendation: 'Approve to continue.',
      reply_prompt: 'continue phase 2'
    }
  },
  {
    terminal_key: 'c1:t4', address: 't4', group: 'grp-manual',
    attention_state: 'needs_decision', effective_status: 'blocked',
    paused: false, pause_reason: '',
    triage: {
      summary: 'Needs manual check',
      recommendation: 'Inspect logs.',
      reply_prompt: ''
    }
  }
];
const latestDecisions = [
  {
    id: 101, status: 'open', terminal_key: 'c1:t1', group_key: 'grp-a',
    category: 'scope', summary: 'Pick A or B', recommendation: 'Choose A or B.',
    reply_prompt: '',
    detail: { suggested_replies: [
      { label: 'Option A', prompt: 'run option A' },
      { label: 'Option B', prompt: 'run option B' }
    ] },
    created_at: '2026-12-23T00:00:00Z'
  },
  {
    id: 102, status: 'open', terminal_key: 'c1:t2', group_key: 'grp-b',
    category: 'policy', summary: 'Manual check required',
    recommendation: 'Check externally.', reply_prompt: '',
    detail: {},
    created_at: '2026-12-23T00:00:00Z'
  }
];

function terminalDisplayMeta(tkey) {
  const found = latestTerminals.find(t => t.terminal_key === tkey);
  return found
    ? { live: true, short: found.address, sub: found.group, terminal: found }
    : { live: false, short: tkey, sub: '', terminal: null };
}

const dispatched = [];
function postJson(url, payload) {
  dispatched.push({ url, payload });
  return Promise.resolve({ ok: true, command_id: 1 });
}
function startScopedCommand(scopeKey, pendingLabel, toastLabel, fn) {
  dispatched.push({ scope: scopeKey, pendingLabel, toastLabel });
  return fn();
}

function makeFakeEl(initialHtml) {
  let html = initialHtml || '';
  let cachedButtons = [];
  function parseButtons(src) {
    const out = [];
    const re = /<button[^>]*>/g;
    let match;
    while ((match = re.exec(src)) !== null) {
      const tag = match[0];
      const attrs = {};
      const attrRe = /([a-z0-9-]+)="([^"]*)"/gi;
      let am;
      while ((am = attrRe.exec(tag)) !== null) {
        attrs[am[1]] = am[2]
          .replace(/&quot;/g, '"')
          .replace(/&amp;/g, '&')
          .replace(/&lt;/g, '<')
          .replace(/&gt;/g, '>');
      }
      const handlers = {};
      out.push({
        attrs,
        getAttribute(k) { return attrs[k] != null ? attrs[k] : null; },
        addEventListener(ev, fn) { handlers[ev] = fn; },
        click() { if (handlers.click) handlers.click(); }
      });
    }
    return out;
  }
  const el = {
    style: {},
    textContent: '',
    className: '',
    value: 'open',
    classList: { add() {}, remove() {}, toggle() {} },
    get innerHTML() { return html; },
    set innerHTML(v) { html = String(v); cachedButtons = parseButtons(html); },
    querySelectorAll(sel) {
      const m = sel.match(/^\\[([a-z0-9-]+)\\]$/i);
      if (!m) return [];
      const attr = m[1];
      return cachedButtons.filter(b => Object.prototype.hasOwnProperty.call(b.attrs, attr));
    },
    querySelector() { return null; }
  };
  return el;
}

const heroEl = makeFakeEl();
const decBodyEl = makeFakeEl();
const decEmptyEl = makeFakeEl();
const decCountPill = makeFakeEl();
const decFilterEl = makeFakeEl();
function replaceHtml(el, html) { el.innerHTML = html; return true; }
const document = {
  title: '',
  getElementById(id) {
    return {
      'action-hero': heroEl,
      'decisions-body': decBodyEl,
      'decisions-empty': decEmptyEl,
      'decisions-count-pill': decCountPill,
      'decision-filter': decFilterEl
    }[id] || null;
  }
};
"""
        + snippet
        + """
renderActionHero();
renderDecisions();

// 1. extraUrgentTerms with triage.reply_prompt renders Send suggested and sends.
assert(
  heroEl.innerHTML.includes('data-hero-term-accept="c1:t3"'),
  'extra urgent Send suggested missing'
);
assert(heroEl.innerHTML.includes('>Send suggested</button>'), 'Send suggested label missing');
const termAcceptBtns = heroEl.querySelectorAll('[data-hero-term-accept]');
assert.strictEqual(termAcceptBtns.length, 1);
termAcceptBtns[0].click();
assert(dispatched.some(d => d.scope === 'term:c1:t3'));
assert(dispatched.some(d => (
  d.url === '/api/terminals/c1%3At3/send'
  && d.payload.text === 'continue phase 2'
  && d.payload.expected_group === 'grp-extra'
)));

// 2. suggested_replies quick choices render in Hero + Decisions and send custom_reply.
const heroQuickBtns = heroEl.querySelectorAll('[data-hero-quick-reply]');
const decQuickBtns = decBodyEl.querySelectorAll('[data-dec-quick-reply]');
assert.strictEqual(heroQuickBtns.length, 2);
assert.strictEqual(decQuickBtns.length, 2);
heroQuickBtns[1].click();
assert(dispatched.some(d => d.scope === 'dec:101'));
assert(dispatched.some(d => (
  d.url === '/api/decisions/101/act'
  && d.payload.action === 'custom_reply'
  && d.payload.message === 'run option B'
)));
decQuickBtns[0].click();
assert(dispatched.some(d => (
  d.url === '/api/decisions/101/act'
  && d.payload.action === 'custom_reply'
  && d.payload.message === 'run option A'
)));

// 3. Manual action pill appears only when neither reply_prompt nor suggested_replies exists.
const heroManualCount = (heroEl.innerHTML.match(/manual-action-pill/g) || []).length;
const decManualCount = (decBodyEl.innerHTML.match(/manual-action-pill/g) || []).length;
assert.strictEqual(heroManualCount, 2, 'expected 2 pills in hero, got ' + heroManualCount);
assert.strictEqual(decManualCount, 1, 'expected 1 pill in decisions, got ' + decManualCount);
console.log('SEND_SUGGESTED_UI_OK');
"""
    )
    proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node test failed: {proc.stderr}\n{proc.stdout}"
    assert "SEND_SUGGESTED_UI_OK" in proc.stdout


def test_index_html_two_step_confirmation_modal_for_manual_skills_and_approvals() -> None:
    import shutil
    import subprocess

    index_html = (
        Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"
    ).read_text(encoding="utf-8")

    assert "—" not in index_html
    for marker in (
        'id="confirm-send-modal"',
        'id="confirm-send-mutex-check"',
        'id="confirm-send-submit-btn"',
        "function openConfirmSendModal(",
        "function needsSendConfirmation(",
        "function isUnsupportedSlashRuntime(",
        "skill-manual-tag",
    ):
        assert marker in index_html, f"missing marker: {marker}"

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available for JS unit verification")

    start = index_html.index("/* ---- Action link extraction and workspace search helpers ---- */")
    end = index_html.index("function matchesTerminalFilter(")
    snippet = index_html[start:end]

    harness = (
        """
const assert = require('assert');
function esc(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
function basename(p) { return String(p || '').split('/').pop() || ''; }
function formatRelTime() { return '1m ago'; }
function stateClass(s) { return 'state-' + s; }
function stripCorePrefix(k) { return String(k || '').split(':').pop(); }
function buildServerPendingMap() { return new Map(); }
function getPendingState() { return null; }
function renderQueuedControls() { return ''; }
function renderInlineError() { return ''; }
function wireInlineQueueActions() {}
function showToast() {}
function openScreen() {}
function saveActionHeroCollapsed() {}
function switchMainView() {}
const TIP_OPEN_TERMINAL = 'open';
const TIP_TERMINAL_CLOSED = 'closed';
const TIP_SEND_SUGGESTED = 'send dec';
const TIP_SEND_SUGGESTED_TERM = 'send term';
const TIP_QUICK_REPLY = 'quick reply';
const TIP_MANUAL_ACTION = 'manual action tip';
const TIP_REPLY_DECISION = 'reply dec';
const TIP_RESOLVE_DECISION = 'resolve dec';
const TIP_RESUME_AUTO = 'resume';

let authenticated = true;
let activeMainView = 'overview';
let actionHeroCollapsed = false;
let terminalQuery = '';
let selectedTerminalKey = null;
let activeHeroReplyKey = null;
let activeReplyDecisionId = null;
const heroReplyDrafts = {};
const replyDrafts = {};
const manualOnlySkillNames = new Set(['manual-merge']);

const latestTerminals = [
  {
    terminal_key: 'c1:t1', address: 't1', group: 'grp-impl',
    app: 'claude-code', attention_state: 'needs_decision', effective_status: 'done',
    paused: true, pause_reason: 'escalate',
    wait_state: { kind: 'orchestrator', label: 'orchestrator active' }
  },
  {
    terminal_key: 'c1:t2', address: 't2', group: 'grp-agy',
    app: 'antigravity', attention_state: 'idle', effective_status: 'idle'
  },
  {
    terminal_key: 'c1:t3', address: 't3', group: 'grp-shell',
    launcher: 'shell', attention_state: 'idle', effective_status: 'idle'
  },
  {
    terminal_key: 'c1:t4', address: 't4', group: 'grp-codex',
    app: 'codex', attention_state: 'idle', effective_status: 'idle'
  }
];
const latestDecisions = [
  {
    id: 201, status: 'open', terminal_key: 'c1:t1', group_key: 'grp-impl',
    category: 'merge_approval', summary: 'Ready to merge',
    recommendation: 'Confirm merge.',
    reply_prompt: '/manual-merge 9455',
    detail: {},
    created_at: '2026-12-23T00:00:00Z'
  }
];

function terminalDisplayMeta(tkey) {
  const found = latestTerminals.find(t => t.terminal_key === tkey);
  return found
    ? { live: true, short: found.address, sub: found.group, terminal: found }
    : { live: false, short: tkey, sub: '', terminal: null };
}

const dispatched = [];
const modalRequests = [];
function openConfirmSendModal(opts) {
  modalRequests.push(opts);
}
function postJson(url, payload) {
  dispatched.push({ url, payload });
  return Promise.resolve({ ok: true, command_id: 1 });
}
function startScopedCommand(scopeKey, pendingLabel, toastLabel, fn) {
  dispatched.push({ scope: scopeKey, pendingLabel, toastLabel });
  return fn();
}

function makeFakeEl(initialHtml) {
  let html = initialHtml || '';
  let cachedButtons = [];
  function parseButtons(src) {
    const out = [];
    const re = /<button[^>]*>/g;
    let match;
    while ((match = re.exec(src)) !== null) {
      const tag = match[0];
      const attrs = {};
      const attrRe = /([a-z0-9-]+)="([^"]*)"/gi;
      let am;
      while ((am = attrRe.exec(tag)) !== null) {
        attrs[am[1]] = am[2]
          .replace(/&quot;/g, '"').replace(/&amp;/g, '&')
          .replace(/&lt;/g, '<').replace(/&gt;/g, '>');
      }
      const handlers = {};
      out.push({
        attrs,
        getAttribute(k) { return attrs[k] != null ? attrs[k] : null; },
        addEventListener(ev, fn) { handlers[ev] = fn; },
        click() { if (handlers.click) handlers.click(); }
      });
    }
    return out;
  }
  return {
    style: {},
    textContent: '',
    className: '',
    value: 'open',
    classList: { add() {}, remove() {}, toggle() {} },
    get innerHTML() { return html; },
    set innerHTML(v) { html = String(v); cachedButtons = parseButtons(html); },
    querySelectorAll(sel) {
      const m = sel.match(/^\\[([a-z0-9-]+)\\]$/i);
      if (!m) return [];
      const attr = m[1];
      return cachedButtons.filter(b => Object.prototype.hasOwnProperty.call(b.attrs, attr));
    },
    querySelector() { return null; }
  };
}

const heroEl = makeFakeEl();
const decBodyEl = makeFakeEl();
const decEmptyEl = makeFakeEl();
const decCountPill = makeFakeEl();
const decFilterEl = makeFakeEl();
function replaceHtml(el, html) { el.innerHTML = html; return true; }
const document = {
  title: '',
  getElementById(id) {
    return {
      'action-hero': heroEl,
      'decisions-body': decBodyEl,
      'decisions-empty': decEmptyEl,
      'decisions-count-pill': decCountPill,
      'decision-filter': decFilterEl
    }[id] || null;
  }
};
"""
        + snippet
        + """
renderActionHero();
renderDecisions();

// 1. Decision accept button renders warn-btn + data-confirm-required="1"
assert(heroEl.innerHTML.includes('data-confirm-required="1"'), 'hero confirm attr missing');
assert(decBodyEl.innerHTML.includes('data-confirm-required="1"'), 'dec confirm attr missing');

// 2. Clicking Send suggested opens confirmation modal and does NOT immediately dispatch
const heroAccept = heroEl.querySelectorAll('[data-hero-accept]')[0];
heroAccept.click();
assert.strictEqual(dispatched.length, 0, 'must not send before confirmation');
assert.strictEqual(modalRequests.length, 1, 'modal must open');
assert.strictEqual(modalRequests[0].text, '/manual-merge 9455');

// 3. Confirming modal sends with confirmed=true and override_mutex=true
modalRequests[0].onConfirm({ confirmed: true, override_mutex: true });
assert(dispatched.some(d => (
  d.url === '/api/decisions/201/act'
  && d.payload.action === 'accept_recommended'
  && d.payload.confirmed === true
  && d.payload.override_mutex === true
)));

// 4. Runtime support checks: claude-code and antigravity supported; shell and codex blocked
assert.strictEqual(isUnsupportedSlashRuntime(latestTerminals[0]), false);
assert.strictEqual(isUnsupportedSlashRuntime(latestTerminals[1]), false);
assert.strictEqual(isUnsupportedSlashRuntime(latestTerminals[2]), true);
assert.strictEqual(isUnsupportedSlashRuntime(latestTerminals[3]), true);
assert.strictEqual(hasActiveOrchestratorWait(latestTerminals[0]), true);
assert.strictEqual(hasActiveOrchestratorWait(latestTerminals[1]), false);

// 5. Blocked question vs permission force-confirmation rules
const blockedQuestionTerm = {
  terminal_key: 'c1:t8t', address: 't8t', group: 'grp-q',
  app: 'claude-code', effective_status: 'blocked', status_kind: 'question'
};
const blockedPermTerm = {
  terminal_key: 'c1:t99', address: 't99', group: 'grp-p',
  app: 'claude-code', effective_status: 'blocked', status_kind: 'permission'
};
assert.strictEqual(needsBlockedForceConfirm('1', blockedQuestionTerm), false);
assert.strictEqual(needsBlockedForceConfirm('2', blockedQuestionTerm), false);
assert.strictEqual(needsBlockedForceConfirm('/manual-merge 9462', blockedQuestionTerm), true);
assert.strictEqual(needsBlockedForceConfirm('free text reply', blockedQuestionTerm), true);
assert.strictEqual(needsBlockedForceConfirm('1', blockedPermTerm), true);

assert.strictEqual(needsSendConfirmation('1', 'design_decision', blockedQuestionTerm), false);
assert.strictEqual(
  needsSendConfirmation('free text reply', 'design_decision', blockedQuestionTerm),
  true
);
assert.strictEqual(needsSendConfirmation('1', 'design_decision', blockedPermTerm), true);

// 6. Opening modal on blocked question free-text sets force=true on confirm
modalRequests.length = 0;
dispatchWithOptionalConfirm(
  {
    text: 'free text reply',
    category: 'design_decision',
    terminalKey: 'c1:t8t',
    group: 'grp-q',
    terminal: blockedQuestionTerm
  },
  function (info) {
    dispatched.push({ url: '/api/decisions/999/act', payload: info });
  }
);
assert.strictEqual(modalRequests.length, 1);
modalRequests[0].onConfirm({ confirmed: true, override_mutex: false, force: true });
assert(dispatched.some(d => (
  d.url === '/api/decisions/999/act'
  && d.payload.confirmed === true
  && d.payload.force === true
)));
console.log('CONFIRM_MODAL_UI_OK');
"""
    )
    proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node confirm modal test failed: {proc.stderr}\n{proc.stdout}"
    assert "CONFIRM_MODAL_UI_OK" in proc.stdout
