"""Unit tests for hcc-web auth, routes, OpenAPI completeness, and light/One-Dark theme."""

from __future__ import annotations

import http.cookiejar
import json
import stat
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

from hc_commander.config import CommanderConfig, parse_config_text
from hc_commander.domain.models import AgentStatus, SignalBatch, SignalEntry, Target, WebEnrichment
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
        'id="auto-mode-select"',
        'id="mobile-nav"',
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
            recommendation="proceed",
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
        assert {p["name"] for p in screen_params} == {"key", "lines"}

        # Missing socket returns 503 HC_UNAVAILABLE.
        try:
            urllib.request.urlopen(f"{base}/api/terminals/{encoded_key}/screen", timeout=5)
            raise AssertionError("expected HTTP 503")
        except urllib.error.HTTPError as exc:
            assert exc.code == 503
            body = json.loads(exc.read().decode())
            assert body["error"]["code"] == "HC_UNAVAILABLE"

        # Invalid lines returns 400.
        try:
            urllib.request.urlopen(
                f"{base}/api/terminals/{encoded_key}/screen?lines=abc", timeout=5
            )
            raise AssertionError("expected HTTP 400")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400

        # Valid screen read delegates to load_web_terminal_screen with parsed lines.
        seen: dict[str, object] = {}

        def _fake_screen(tkey: str, *, session=None, socket_path=None, lines: int = 120):
            seen["tkey"] = tkey
            seen["lines"] = lines
            return {
                "ok": True,
                "terminal_key": tkey,
                "address": "t1",
                "text": "hello screen",
                "complete": True,
                "how": "screen",
                "why": None,
                "lines": lines,
            }

        monkeypatch.setattr(web_server, "load_web_terminal_screen", _fake_screen)
        with urllib.request.urlopen(
            f"{base}/api/terminals/{encoded_key}/screen?lines=42", timeout=5
        ) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode())
            assert data["text"] == "hello screen"
            assert data["how"] == "screen"
            assert data["complete"] is True
        assert seen == {"tkey": "core1:t1", "lines": 42}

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

        # Authenticated empty payloads return 400.
        for path, payload in (
            (f"{base}/api/terminals/{encoded_key}/send", {"text": "   "}),
            (f"{base}/api/terminals/{encoded_key}/keys", {"keys": []}),
            (f"{base}/api/terminals/{encoded_key}/keys", {"keys": ["bad key"]}),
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
            data=json.dumps({"keys": ["enter", "esc"], "expected_group": "grp"}).encode(),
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
        assert json.loads(cmds[keys_res["command_id"]].payload_json)["keys"] == ["enter", "esc"]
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
