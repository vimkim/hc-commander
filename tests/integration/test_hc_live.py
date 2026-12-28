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
from hc_commander.domain.models import CapacityResult, CommanderError, LaunchPlan
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime.ops import send_target, spawn_target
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


def test_send_target_answers_blocked_question_menu_via_keys_not_paste(
    isolated_hc: dict, tmp_path: Path
) -> None:
    """Blocked (question) menu choices use terminal.keys without bracketed paste;
    unforced free-text and blocked (permission) fail closed.
    """
    log_path = tmp_path / "pty_bytes.log"
    q_script = tmp_path / "blocked_question_tui.py"
    q_script.write_text(
        f"""
import os, select, sys, termios, time, tty
sys.stdout.write("\\x1b[?2004h")
sys.stdout.write("\\x1b]7501;state=blocked:kind=question\\x07")
sys.stdout.write(
    "────────────────────────────────────────\\r\\n"
    "  Ask · Choose mode\\r\\n"
    "  ❯ 1. Wait for review\\r\\n"
    "       Keep PR open.\\r\\n"
    "    2. Merge now\\r\\n"
    "       Squash merge immediately.\\r\\n"
    "    3. Type something else\\r\\n"
    "  ↑/↓ to navigate · enter to select · esc to cancel\\r\\n"
)
sys.stdout.flush()
fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setraw(fd)
try:
    deadline = time.time() + 15.0
    while time.time() < deadline:
        r, _, _ = select.select([fd], [], [], 0.1)
        if r:
            data = os.read(fd, 4096)
            with open({str(log_path)!r}, "ab") as fh:
                fh.write(data)
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
""",
        encoding="utf-8",
    )

    p_script = tmp_path / "blocked_perm_tui.py"
    p_script.write_text(
        """
import sys, time
sys.stdout.write("\\x1b]7501;state=blocked:kind=permission\\x07")
sys.stdout.write("Allow tool?\\r\\n  ❯ 1. Yes\\r\\n    2. No\\r\\n")
sys.stdout.flush()
time.sleep(15)
""",
        encoding="utf-8",
    )

    env = isolated_hc["env"]
    socket_path = Path(env["XDG_RUNTIME_DIR"]) / "herdr-core" / f"{env['HC_SESSION']}.sock"
    with (
        HcClient(socket_path=str(socket_path)) as client,
        StateRepo(tmp_path / "state.db") as repo,
    ):
        tq = client.run_terminal(
            argv=[sys.executable, str(q_script)],
            cwd=str(tmp_path),
            labels={"hcc.managed": "1", "hcc.group": "q-grp", "hcc.launcher": "claude"},
            keep=True,
            no_parent=True,
        )
        tp = client.run_terminal(
            argv=[sys.executable, str(p_script)],
            cwd=str(tmp_path),
            labels={"hcc.managed": "1", "hcc.group": "p-grp", "hcc.launcher": "claude"},
            keep=True,
            no_parent=True,
        )

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            gq = client.get_terminal(tq.address)
            gp = client.get_terminal(tp.address)
            if gq.effective_status == "blocked" and gp.effective_status == "blocked":
                break
            time.sleep(0.1)

        assert gq.status is not None and gq.status.kind == "question"
        assert gp.status is not None and gp.status.kind == "permission"

        # Unforced slash command on blocked (question) menu fails closed with guidance.
        with pytest.raises(CommanderError) as exc_slash:
            send_target(
                client,
                repo,
                CommanderConfig(),
                PluginRegistry(),
                terminal=tq.address,
                text="/cubrid-pr-merge 9462",
                actor="user",
            )
        assert exc_slash.value.code == "HC_BLOCKED_QUESTION_MENU"

        # Menu digit "2" routes via terminal.keys (Down + Enter) without bracketed paste.
        res = send_target(
            client,
            repo,
            CommanderConfig(),
            PluginRegistry(),
            terminal=tq.address,
            text="2",
            actor="user",
        )
        assert res["dispatch_mode"] == "keys"

        byte_deadline = time.monotonic() + 5.0
        received = b""
        while time.monotonic() < byte_deadline:
            if log_path.exists():
                received = log_path.read_bytes()
                if b"\x1b[B" in received and b"\r" in received:
                    break
            time.sleep(0.1)

        assert b"\x1b[B" in received
        assert b"\r" in received
        assert b"\x1b[200~" not in received

        # Blocked (permission) rejects unforced "1" with HC_BLOCKED.
        with pytest.raises(CommanderError) as exc_perm:
            send_target(
                client,
                repo,
                CommanderConfig(),
                PluginRegistry(),
                terminal=tp.address,
                text="1",
                actor="user",
            )
        assert exc_perm.value.code == "HC_BLOCKED"

        client.kill_terminal(tq.address)
        client.rm_terminal(tq.address)
        client.kill_terminal(tp.address)
        client.rm_terminal(tp.address)


def test_cli_keys_on_blocked_tui_and_via_daemon(isolated_hc: dict, tmp_path: Path) -> None:
    """Verify hcc keys works on blocked terminals, paces multi-key sequences, and honors guards."""
    env = isolated_hc["env"]
    log_path = tmp_path / "tui_keys.log"
    tui_script = tmp_path / "blocked_tui.py"
    tui_script.write_text(
        """
import os, sys, termios, time, tty

fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setraw(fd)
sys.stdout.write("\\x1b]7501;state=blocked\\x07")
sys.stdout.flush()
log_file = sys.argv[1]
t0 = time.monotonic()
try:
    while True:
        ch = os.read(fd, 64)
        if not ch:
            break
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(f"{time.monotonic() - t0:.4f} {ch!r}\\n")
        if b"\\x03" in ch:
            break
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
""",
        encoding="utf-8",
    )

    sock = Path(env["XDG_RUNTIME_DIR"]) / "herdr-core" / f"{isolated_hc['session']}.sock"
    with HcClient(socket_path=str(sock)) as client:
        target = client.run_terminal(
            argv=[sys.executable, str(tui_script), str(log_path)],
            name="blocked-tui",
            cwd=str(tmp_path),
            labels={"hcc.managed": "1", "hcc.group": "keys-it"},
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = client.get_terminal(target.address)
            if cur.effective_status == "blocked":
                break
            time.sleep(0.05)
        assert client.get_terminal(target.address).effective_status == "blocked"

    # 1. Direct multi-key sequence with --if blocked and --delay-ms pacing.
    rc, res_paced = _run_cli(
        env,
        "keys",
        "blocked-tui",
        "down",
        "enter",
        "--if",
        "blocked",
        "--delay-ms",
        "50",
    )
    assert rc == 0 and res_paced["data"]["queued"] is False
    assert res_paced["data"]["keys"] == ["down", "enter"]

    # 2. 'submit' normalizes to 'enter' and delivers '\r'.
    rc, res_submit = _run_cli(env, "keys", "blocked-tui", "submit", "--if", "blocked")
    assert rc == 0 and res_submit["data"]["keys"] == ["enter"]

    # 3. --if mismatch fails cleanly with STATUS_MISMATCH.
    rc, res_mismatch = _run_cli(env, "keys", "blocked-tui", "enter", "--if", "idle")
    assert rc == 1 and res_mismatch["error"]["code"] == "STATUS_MISMATCH"

    # 4. PolicyGuard still blocks forbidden key names even with --force.
    rc, res_blocked = _run_cli(env, "keys", "blocked-tui", "FORBIDDEN_TOKEN", "--force")
    assert rc == 1 and res_blocked["error"]["code"] == "POLICY_BLOCKED"

    # 5. --via-daemon queues and executes cleanly on daemon run --once.
    rc, res_queued = _run_cli(
        env,
        "keys",
        "blocked-tui",
        "tab",
        "submit",
        "--if",
        "blocked",
        "--via-daemon",
        "--actor",
        "test-keys",
    )
    assert rc == 0 and res_queued["data"]["queued"] is True
    cmd_id = res_queued["data"]["command"]["id"]

    rc, daemon_res = _run_cli(env, "daemon", "run", "--once")
    assert rc == 0
    cmd_statuses = {c["id"]: c["status"] for c in daemon_res["data"]["commands"]}
    assert cmd_statuses[cmd_id] == "done"

    # Send ctrl+c to terminate raw reader cleanly and verify delivered keystrokes.
    rc, res_exit = _run_cli(env, "keys", "blocked-tui", "ctrl+c")
    assert rc == 0

    deadline = time.monotonic() + 3.0
    content = ""
    while time.monotonic() < deadline:
        if log_path.exists():
            content = log_path.read_text(encoding="utf-8")
            if "b'\\x03'" in content:
                break
        time.sleep(0.05)
    assert "b'\\x1b[B'" in content
    assert "b'\\r'" in content
    assert "b'\\t'" in content
    assert "b'\\x03'" in content

    lines = [ln for ln in content.splitlines() if ln.strip()]
    ts_down = next(float(ln.split()[0]) for ln in lines if "b'\\x1b[B'" in ln)
    ts_first_enter = next(float(ln.split()[0]) for ln in lines if "b'\\r'" in ln)
    assert ts_first_enter - ts_down >= 0.04

    rc, closed = _run_cli(env, "close", "blocked-tui", "--force")
    assert rc == 0 and closed["data"]["closed"] is True
