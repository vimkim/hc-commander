"""End-to-end tests against a real isolated herdr-core (hc) session."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from hc_commander.config import CommanderConfig
from hc_commander.domain.models import CapacityResult, LaunchPlan
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime.ops import spawn_target
from hc_commander.store.repo import StateRepo
from hc_commander.transport.hc_client import HcClient


@pytest.fixture()
def isolated_hc():
    if shutil.which("hc") is None:
        pytest.skip("hc binary not installed")
    tmp = Path(tempfile.mkdtemp(prefix="hcc-it-"))
    session = f"hccit{uuid.uuid4().hex[:8]}"
    env = os.environ.copy()
    env["HC_SESSION"] = session
    env["XDG_RUNTIME_DIR"] = str(tmp / "run")
    env["XDG_STATE_HOME"] = str(tmp / "state")
    env["XDG_CONFIG_HOME"] = str(tmp / "cfg")
    env.pop("HC_SOCKET", None)
    for key in ("XDG_RUNTIME_DIR", "XDG_STATE_HOME", "XDG_CONFIG_HOME"):
        Path(env[key]).mkdir(parents=True, mode=0o700, exist_ok=True)
    # Provide an isolated config + plugin fixture exercising guard, close gate, and signals.
    plugin_dir = tmp / "plugins"
    plugin_dir.mkdir()
    (plugin_dir / "it_plugin.py").write_text(
        """
from hc_commander.domain.models import (
    CloseAudit,
    CloseCheckItem,
    GuardDecision,
    SignalBatch,
    SignalEntry,
)

class _Guard:
    guard_id = "it:no_forbidden"
    def prompt_fragments(self, target, signals):
        return ["Never send FORBIDDEN_TOKEN."]
    def evaluate_action(self, target, *, text, action, signals):
        if "FORBIDDEN_TOKEN" in text:
            return GuardDecision("deny", self.guard_id, "contains FORBIDDEN_TOKEN")
        return GuardDecision("allow", self.guard_id, "")

class _Gate:
    gate_id = "it:hold_label"
    def audit_close(self, target, signals):
        if target.labels.get("it.hold") == "1":
            return CloseAudit.combine((CloseCheckItem("hold", "HOLD", "it.hold=1"),))
        return CloseAudit.combine((CloseCheckItem("hold", "ALLOW", "clear"),))
    def post_close(self, target):
        pass

class _Signals:
    plugin_id = "it"
    def collect(self, targets):
        entries = {
            t.terminal_key: SignalEntry(
                target_key=t.terminal_key,
                facts={"it_seen": True},
                badges=({"label": "IT"},),
            )
            for t in targets
        }
        return SignalBatch(plugin_id="it", entries=entries, banners=({"label": "ok"},))

class _Plugin:
    id = "it"
    api_version = 1
    def register(self, reg):
        reg.register_policy_guard(_Guard())
        reg.register_close_gate(_Gate())
        reg.register_signal_provider(_Signals())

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
paths = ["{plugin_dir}:it_plugin:create_plugin"]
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
        yield {"env": env, "session": session, "tmp": tmp, "config": cfg_path}
    finally:
        subprocess.run(
            ["hc", "server", "stop"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        shutil.rmtree(tmp, ignore_errors=True)


def _run_cli(env: dict[str, str], *args: str) -> tuple[int, dict]:
    proc = subprocess.run(
        ["uv", "run", "hcc", *args, "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    raw = proc.stdout.strip() if proc.returncode == 0 else proc.stderr.strip()
    return proc.returncode, json.loads(raw)


def test_hc_client_cas_and_events(isolated_hc: dict) -> None:
    env = isolated_hc["env"]
    sock = Path(env["XDG_RUNTIME_DIR"]) / "herdr-core" / f"{isolated_hc['session']}.sock"
    with (
        HcClient(socket_path=str(sock)) as rpc,
        HcClient(socket_path=str(sock)) as sub,
    ):
        assert rpc.core_id
        assert isinstance(rpc._rfile, io.BufferedReader)
        snap, events = sub.subscribe_events(
            labels={"hcc.managed": "1"}, docs=["hcc.*"], event_timeout=2.0
        )
        assert snap["terminals"] == []

        val, ver = rpc.doc_cas_update(
            "hcc.commander",
            lambda cur: {"owner": "t0", "n": (cur or {}).get("n", 0) + 1},
        )
        assert ver == 1 and val["n"] == 1

        # Trigger a terminal created event.
        t = rpc.run_terminal(
            argv=["/bin/sh", "-c", "sleep 5"],
            name="ev1",
            cwd=str(isolated_hc["tmp"]),
            labels={"hcc.managed": "1", "hcc.group": "evgrp"},
        )
        seen_types: set[str] = set()
        for ev in events:
            seen_types.add(ev.get("type", ""))
            if {"doc", "created"}.issubset(seen_types):
                break
        assert "doc" in seen_types
        assert "created" in seen_types
        rpc.kill_terminal(t.address)
        rpc.rm_terminal(t.address)


def test_cli_full_phase1_lifecycle(isolated_hc: dict) -> None:
    env = isolated_hc["env"]

    rc, doc = _run_cli(env, "plugin", "doctor")
    assert rc == 0 and doc["data"]["healthy"] is True

    rc, spawned = _run_cli(
        env,
        "spawn",
        "--group",
        "demo-grp",
        "--cwd",
        str(isolated_hc["tmp"]),
        "--name",
        "demo1",
        "--launcher",
        "shell",
        "--label",
        "it.hold=1",
    )
    assert rc == 0 and spawned["data"]["reused"] is False
    assert spawned["data"]["target"]["labels"]["herdr.space"] == "demo-grp"
    assert spawned["data"]["target"]["labels"]["herdr.tab"] == "lead"

    # Dedup: fail mode rejects duplicate group+cwd.
    rc, dup = _run_cli(
        env,
        "spawn",
        "--group",
        "demo-grp",
        "--cwd",
        str(isolated_hc["tmp"]),
        "--launcher",
        "shell",
        "--on-existing",
        "fail",
    )
    assert rc == 1 and dup["error"]["code"] == "TARGET_EXISTS"

    # Dedup: reuse returns existing terminal.
    rc, reused = _run_cli(
        env,
        "spawn",
        "--group",
        "demo-grp",
        "--cwd",
        str(isolated_hc["tmp"]),
        "--launcher",
        "shell",
        "--on-existing",
        "reuse",
    )
    assert rc == 0 and reused["data"]["reused"] is True

    # Status surfaces SignalProvider facts and banners.
    rc, st = _run_cli(env, "status", "--managed")
    assert rc == 0 and st["data"]["counts"]["total"] == 1
    assert st["data"]["targets"][0]["signals"]["facts"]["it_seen"] is True

    # Find by group + label.
    rc, found = _run_cli(env, "find", "--group", "demo-grp", "--label", "it.hold=1")
    assert rc == 0 and found["data"]["count"] == 1

    # PolicyGuard blocks forbidden send.
    rc, blocked = _run_cli(env, "send", "demo1", "--text", "echo FORBIDDEN_TOKEN")
    assert rc == 1 and blocked["error"]["code"] == "POLICY_BLOCKED"

    # Safe send queues via --via-daemon and persists in state.db.
    rc, queued = _run_cli(
        env, "send", "demo1", "--text", "echo ok", "--via-daemon", "--actor", "test-flow"
    )
    assert rc == 0 and queued["data"]["queued"] is True
    db_path = Path(env["XDG_STATE_HOME"]) / "hc-commander" / "state.db"
    with StateRepo(db_path, readonly=True) as ro:
        cmds = ro.list_commands(status="pending")
        assert len(cmds) == 1 and cmds[0].actor == "test-flow"

    # Digest & check --dry-run (verifying policy fragment is injected).
    rc, dig = _run_cli(env, "digest", "--since-last", "--no-advance")
    assert rc == 0 and dig["data"]["change_count"] == 1
    rc, chk = _run_cli(env, "check", "--dry-run", "--no-advance")
    assert rc == 0 and chk["data"]["dry_run"] is True
    assert "Never send FORBIDDEN_TOKEN." in chk["data"]["prompt"]

    # Handoff write/read via hc doc.
    rc, hw = _run_cli(
        env, "handoff", "write", "--summary", "Phase 1 checkpoint", "--next", "Build daemon"
    )
    assert rc == 0
    rc, hr = _run_cli(env, "handoff", "read")
    assert rc == 0 and hr["data"]["record"]["summary"] == "Phase 1 checkpoint"

    # CloseGate returns HOLD and blocks close without --force.
    rc, hold = _run_cli(env, "close", "demo1")
    assert rc == 1 and hold["error"]["code"] == "CLOSE_GATE_HOLD"

    # Close with --force succeeds and removes terminal.
    rc, closed = _run_cli(env, "close", "demo1", "--force")
    assert rc == 0 and closed["data"]["closed"] is True
    rc, after = _run_cli(env, "find", "--group", "demo-grp")
    assert rc == 0 and after["data"]["count"] == 0


def test_spawn_prompt_reaches_slow_booting_agent(isolated_hc, tmp_path: Path) -> None:
    """The agent discards input typed before it reports idle, as real agent TUIs do."""
    script = tmp_path / "slow_agent.py"
    script.write_text(
        """
import sys, termios, time
def report(state):
    print(f"\\x1b]7501;state={state}\\x07", end="", flush=True)
time.sleep(1)
report("blocked")
time.sleep(0.5)
termios.tcflush(sys.stdin, termios.TCIFLUSH)
report("idle")
print("GOT:" + input(), flush=True)
time.sleep(60)
""",
        encoding="utf-8",
    )

    class _SlowLauncher:
        plugin_id = "slow"
        launchers = ("slow-agent",)

        def check_capacity(self, name):
            return CapacityResult(available=True)

        def resolve(self, name, *, model=None, effort=None):
            return LaunchPlan(argv=(sys.executable, str(script)))

        def pre_launch(self, cwd, env):
            pass

    registry = PluginRegistry()
    registry.register_launcher(_SlowLauncher())
    env = isolated_hc["env"]
    socket_path = Path(env["XDG_RUNTIME_DIR"]) / "herdr-core" / f"{env['HC_SESSION']}.sock"
    with (
        HcClient(socket_path=str(socket_path)) as client,
        StateRepo(tmp_path / "state.db") as repo,
    ):
        res = spawn_target(
            client,
            repo,
            CommanderConfig(),
            registry,
            group="slow",
            cwd=str(tmp_path),
            launcher="slow-agent",
            prompt="boot-race-token",
            no_parent=True,
        )
        assert res["prompt_ready"] is True
        address = res["target"]["address"]
        deadline = time.monotonic() + 10
        text = ""
        while "GOT:" not in text and time.monotonic() < deadline:
            text = client.read_terminal(address)["text"]
            time.sleep(0.1)
    assert "GOT:boot-race-token" in text
