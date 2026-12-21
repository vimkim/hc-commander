"""Unit tests for hcc-web auth, routes, OpenAPI completeness, and light/One-Dark theme."""

from __future__ import annotations

import json
import stat
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

from hc_commander.config import CommanderConfig
from hc_commander.domain.models import AgentStatus, SignalBatch, Target
from hc_commander.plugins.api import PluginRegistry
from hc_commander.store.repo import StateRepo
from hc_commander.web import server as web_server
from hc_commander.web import snapshot as web_snapshot
from hc_commander.web.auth import ensure_web_token, is_authorized, sign_session_cookie
from hc_commander.web.openapi import PUBLIC_API_ROUTES, build_openapi_spec
from hc_commander.web.server import create_server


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
