"""End-to-end tests for daemon --once, watcher, brokered send, and hcc-web on isolated hc."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import urllib.request
import uuid
from pathlib import Path

import pytest

from hc_commander.config import load_config
from hc_commander.plugins.loader import load_plugins
from hc_commander.store.repo import StateRepo
from hc_commander.web.server import create_server


@pytest.fixture()
def isolated_daemon_env():
    if shutil.which("hc") is None:
        pytest.skip("hc binary not installed")
    tmp = Path(tempfile.mkdtemp(prefix="hcc-d-"))
    session = f"hccd{uuid.uuid4().hex[:8]}"
    env = os.environ.copy()
    env["HC_SESSION"] = session
    env["XDG_RUNTIME_DIR"] = str(tmp / "run")
    env["XDG_STATE_HOME"] = str(tmp / "state")
    env["XDG_CONFIG_HOME"] = str(tmp / "cfg")
    env.pop("HC_SOCKET", None)
    for key in ("XDG_RUNTIME_DIR", "XDG_STATE_HOME", "XDG_CONFIG_HOME"):
        Path(env[key]).mkdir(parents=True, mode=0o700, exist_ok=True)

    plugin_dir = tmp / "plugins"
    plugin_dir.mkdir()
    (plugin_dir / "phase2_plugin.py").write_text(
        """
from hc_commander.domain.models import GuardDecision, WatchIntent, WebEnrichment

class _Guard:
    guard_id = "p2:no_secret"
    def prompt_fragments(self, target, signals):
        return ["Never send SECRET_CMD."]
    def evaluate_action(self, target, *, text, action, signals):
        if "SECRET_CMD" in text:
            return GuardDecision("deny", self.guard_id, "contains SECRET_CMD")
        return GuardDecision("allow", self.guard_id, "")

class _Watcher:
    plugin_id = "p2"
    interval_seconds = 0
    def tick(self, context):
        if not context.targets:
            return []
        t = context.targets[0]
        return [
            WatchIntent(
                kind="decision",
                key="watch-1",
                payload={
                    "terminal_key": t.terminal_key,
                    "group_key": t.group,
                    "summary": "Review watcher item",
                    "recommendation": "echo watcher_ok",
                },
            )
        ]

class _Web:
    plugin_id = "p2"
    def enrich(self, snapshot):
        badges = {
            t["terminal_key"]: ({"label": "P2"},)
            for t in snapshot.get("terminals", [])
        }
        return WebEnrichment(badges_by_terminal=badges, banners=({"label": "P2 active"},))

class _Plugin:
    id = "p2"
    api_version = 1
    def register(self, reg):
        reg.register_policy_guard(_Guard())
        reg.register_watcher(_Watcher())
        reg.register_web_contributor(_Web())

def create_plugin():
    return _Plugin()
""",
        encoding="utf-8",
    )
    cfg_path = tmp / "cfg" / "hc-commander" / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        f"""
[plugins]
paths = ["{plugin_dir}:phase2_plugin:create_plugin"]
""",
        encoding="utf-8",
    )
    start = subprocess.run(
        ["hc", "server", "start", "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert start.returncode == 0, start.stderr
    try:
        yield {"env": env, "session": session, "tmp": tmp, "config_path": cfg_path}
    finally:
        subprocess.run(
            ["hc", "server", "stop"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        shutil.rmtree(tmp, ignore_errors=True)


def _run_hcc(env: dict[str, str], *args: str) -> tuple[int, dict]:
    proc = subprocess.run(
        ["uv", "run", "hcc", *args, "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    raw = proc.stdout.strip() if proc.returncode == 0 else proc.stderr.strip()
    return proc.returncode, json.loads(raw)


def test_daemon_once_watcher_and_web_integration(isolated_daemon_env: dict) -> None:
    env = isolated_daemon_env["env"]
    state_dir = Path(env["XDG_STATE_HOME"]) / "hc-commander"
    cfg_path = isolated_daemon_env["config_path"]

    rc, spawned = _run_hcc(
        env,
        "spawn",
        "--group",
        "p2-grp",
        "--cwd",
        str(isolated_daemon_env["tmp"]),
        "--name",
        "p2term",
        "--launcher",
        "shell",
    )
    assert rc == 0
    tkey = spawned["data"]["terminal_key"]

    # Enqueue one allowed command via CLI and one forbidden command directly into DB
    # (simulating a command queued before policy update).
    rc, queued = _run_hcc(
        env, "send", "p2term", "--text", "echo p2_allowed", "--via-daemon", "--actor", "it-actor"
    )
    assert rc == 0
    db_path = state_dir / "state.db"
    with StateRepo(db_path) as repo:
        bad_cmd = repo.enqueue_command(
            actor="it-web",
            terminal_key=tkey,
            expected_group="p2-grp",
            action="send",
            payload={"text": "echo SECRET_CMD"},
        )

    # Run a single daemon pass: drains queue + runs watcher.
    rc, run_res = _run_hcc(env, "daemon", "run", "--once")
    assert rc == 0
    cmd_results = {r["id"]: r for r in run_res["data"]["commands"]}
    assert cmd_results[queued["data"]["command"]["id"]]["status"] == "done"
    assert cmd_results[bad_cmd.id]["status"] == "failed"
    assert "SECRET_CMD" in cmd_results[bad_cmd.id]["error"]
    assert any(w.get("kind") == "decision" for w in run_res["data"]["watchers"])

    # Serve enriched web snapshot and accept the watcher-created decision.
    cfg = load_config(cfg_path)
    reg = load_plugins(cfg)
    tok_path = isolated_daemon_env["tmp"] / "web-token"
    sock = Path(env["XDG_RUNTIME_DIR"]) / "herdr-core" / f"{isolated_daemon_env['session']}.sock"
    server = create_server(
        cfg,
        reg,
        host="127.0.0.1",
        port=0,
        socket_path=str(sock),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/api/terminals", timeout=5) as resp:
            tdata = json.loads(resp.read().decode())
            assert tdata["terminals"][0]["badges"][0]["label"] == "P2"
            assert tdata["banners"][0]["label"] == "P2 active"

        with urllib.request.urlopen(f"{base}/api/decisions?status=open", timeout=5) as resp:
            decs = json.loads(resp.read().decode())["decisions"]
            assert len(decs) == 1
            dec_id = decs[0]["id"]

        req = urllib.request.Request(
            f"{base}/api/decisions/{dec_id}/act",
            data=json.dumps({"action": "accept_recommended"}).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert json.loads(resp.read().decode())["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    # Drain the accepted decision command and confirm decision is resolved.
    rc, run_res2 = _run_hcc(env, "daemon", "run", "--once")
    assert rc == 0
    rc, list_res = _run_hcc(env, "decision", "list", "--status", "resolved")
    assert rc == 0 and any(d["id"] == dec_id for d in list_res["data"]["decisions"])

    # Clean up terminal.
    rc, closed = _run_hcc(env, "close", "p2term")
    assert rc == 0 and closed["data"]["closed"] is True
