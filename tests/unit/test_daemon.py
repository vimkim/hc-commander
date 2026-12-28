"""Unit tests for operator command draining, watcher ticking, and daemon lock."""

from __future__ import annotations

import fcntl
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from hc_commander.config import CommanderConfig, CoreConfig
from hc_commander.domain.models import (
    AgentStatus,
    CommanderError,
    GuardDecision,
    SignalBatch,
    Target,
    WatchIntent,
)
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime import daemon as daemon_mod
from hc_commander.runtime.daemon import (
    acquire_daemon_lock,
    process_pending_commands,
    run_daemon_once,
    run_watcher_tick,
    wake_daemon,
)
from hc_commander.store.repo import StateRepo


class _FakeClient:
    core_id = "core1"

    def __init__(self, target: Target) -> None:
        self._target = target
        self.sent: list[tuple[str, str]] = []
        self.keys_sent: list[tuple[str, list[str]]] = []
        self.interrupted: list[str] = []
        self.killed: list[str] = []
        self.removed: list[str] = []
        self.spawned: list[dict[str, Any]] = []
        self.puts: list[tuple[str, str, bytes]] = []

    def list_terminals(self, *, all: bool = False, labels=None) -> list[Target]:
        return [self._target]

    def get_terminal(self, terminal: str) -> Target:
        return self._target

    def send_terminal(
        self,
        terminal: str,
        text: str,
        *,
        if_status: str | None = None,
        force: bool = False,
        wait: bool = False,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        self.sent.append((terminal, text))
        return {"turn": 2, "started": True}

    def keys_terminal(self, terminal: str, keys) -> dict[str, Any]:
        self.keys_sent.append((terminal, list(keys)))
        return {"turn": 2}

    def interrupt_terminal(self, terminal: str, *, timeout: int | None = None) -> dict[str, Any]:
        self.interrupted.append(terminal)
        return {"ok": True}

    def kill_terminal(self, terminal: str) -> Target:
        self.killed.append(terminal)
        return self._target

    def rm_terminal(self, terminal: str) -> dict[str, Any]:
        self.removed.append(terminal)
        return {"ok": True}

    def run_terminal(self, **kwargs: Any) -> Target:
        self.spawned.append(dict(kwargs))
        return Target(
            core_id="core1",
            address="t2",
            name=kwargs.get("name"),
            state="live",
            cwd=str(kwargs.get("cwd") or "/tmp"),
            labels=dict(kwargs.get("labels") or {}),
            status=AgentStatus(state="idle"),
            reported=True,
        )

    def doc_cas_update(self, name: str, updater, *, on=None, max_retries: int = 5):
        return updater({}), 1

    def put_terminal(self, terminal: str, name: str, data: bytes) -> dict[str, Any]:
        self.puts.append((terminal, name, data))
        return {"path": f"/tmp/hc-put/{name}", "bytes": len(data)}


class _Guard:
    guard_id = "test:guard"

    def __init__(self) -> None:
        self.seen_actors: list[str | None] = []
        self.seen_operator_direct: list[bool] = []

    def prompt_fragments(self, target, signals) -> list[str]:
        return []

    def evaluate_action(self, target, *, text: str, action: str, signals) -> GuardDecision:
        self.seen_actors.append(signals.get("actor"))
        self.seen_operator_direct.append(signals.get("operator_direct"))
        if "FORBID" in text:
            return GuardDecision("deny", self.guard_id, "forbidden text")
        return GuardDecision("allow", self.guard_id, "")


class _DecisionWatcher:
    plugin_id = "w_dec"
    interval_seconds = 60

    def tick(self, context: Any) -> list[WatchIntent]:
        return [
            WatchIntent(
                kind="decision",
                key="k1",
                payload={
                    "terminal_key": "core1:t1",
                    "group_key": "grp",
                    "summary": "watcher raised decision",
                },
            )
        ]


class _FailingWatcher:
    plugin_id = "w_fail"
    interval_seconds = 60

    def tick(self, context: Any) -> list[WatchIntent]:
        raise RuntimeError("watcher exploded")


def _target() -> Target:
    return Target(
        core_id="core1",
        address="t1",
        name="t1",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.role": "lead"},
        status=AgentStatus(state="idle"),
        reported=True,
    )


def test_daemon_lock_rejects_duplicate(tmp_path: Path) -> None:
    fh = acquire_daemon_lock(tmp_path)
    try:
        with pytest.raises(CommanderError) as exc:
            acquire_daemon_lock(tmp_path)
        assert exc.value.code == "DAEMON_ALREADY_RUNNING"
    finally:
        fh.close()


def test_process_pending_commands_covers_all_actions(tmp_path: Path) -> None:
    cfg = CommanderConfig()
    guard = _Guard()
    reg = PluginRegistry()
    reg.register_policy_guard(guard)
    client = _FakeClient(_target())

    with StateRepo(tmp_path / "state.db") as repo:
        dec = repo.upsert_decision(
            dedupe_key="d1",
            terminal_key="core1:t1",
            group_key="grp",
            summary="Need reply",
            recommendation="go ahead",
        )
        c_bad = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            expected_group="grp",
            action="send",
            payload={"text": "FORBID me"},
        )
        c_mismatch = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            expected_group="other-grp",
            action="send",
            payload={"text": "hello"},
        )
        c_pause = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            action="pause",
            payload={"reason": "ops"},
        )
        c_resume = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            action="resume",
            payload={},
        )
        c_accept = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            expected_group="grp",
            action="decision_accept",
            payload={"decision_id": dec.id, "text": "go ahead"},
        )

        process_pending_commands(client, repo, cfg, reg)
        by_id = {c.id: c for c in repo.list_commands(status=None)}
        assert by_id[c_bad.id].status == "failed"
        assert "forbidden text" in by_id[c_bad.id].error
        assert by_id[c_mismatch.id].status == "failed"
        assert "GROUP_MISMATCH" in by_id[c_mismatch.id].error
        assert by_id[c_pause.id].status == "done"
        assert by_id[c_resume.id].status == "done"
        assert by_id[c_accept.id].status == "done"
        assert client.sent == [("t1", "go ahead")]
        assert repo.list_decisions(status="open") == []
        assert "web" in guard.seen_actors


def test_guards_see_operator_direct_only_for_commands_issued_on_the_web(tmp_path: Path) -> None:
    guard = _Guard()
    reg = PluginRegistry()
    reg.register_policy_guard(guard)
    target = _target()
    with StateRepo(tmp_path / "state.db") as repo:
        for action, payload in (
            ("send", {"text": "typed", "operator_direct": True}),
            ("send", {"text": "queued by an agent"}),
            ("decision_accept", {"text": "recommendation", "operator_direct": True}),
        ):
            repo.enqueue_command(
                actor="web", terminal_key=target.terminal_key, action=action, payload=payload
            )
        process_pending_commands(_FakeClient(target), repo, CommanderConfig(), reg)
    assert sorted(guard.seen_operator_direct) == [False, True, True]


def test_watcher_tick_isolates_errors_and_honors_interval(tmp_path: Path) -> None:
    cfg = CommanderConfig()
    reg = PluginRegistry()
    reg.register_watcher(_FailingWatcher())
    reg.register_watcher(_DecisionWatcher())
    client = _FakeClient(_target())
    last_runs: dict[str, float] = {}

    with StateRepo(tmp_path / "state.db") as repo:
        out1 = run_watcher_tick(client, repo, cfg, reg, last_runs=last_runs, now_epoch=100.0)
        assert any(o.get("outcome") == "error" and o["plugin_id"] == "w_fail" for o in out1)
        assert any(o.get("kind") == "decision" and o["outcome"] == "ok" for o in out1)
        assert len(repo.list_decisions(status="open")) == 1

        # Calling again before interval skips both watchers.
        out2 = run_watcher_tick(client, repo, cfg, reg, last_runs=last_runs, now_epoch=120.0)
        assert out2 == []


def test_watcher_tick_skips_signals_when_no_watcher_due(tmp_path: Path) -> None:
    class _CountingSignals:
        plugin_id = "sig_count"

        def __init__(self) -> None:
            self.calls = 0

        def collect(self, targets) -> SignalBatch:
            self.calls += 1
            return SignalBatch(plugin_id=self.plugin_id)

    cfg = CommanderConfig()
    reg = PluginRegistry()
    signals = _CountingSignals()
    reg.register_signal_provider(signals)
    reg.register_watcher(_DecisionWatcher())
    client = _FakeClient(_target())
    last_runs: dict[str, float] = {}

    with StateRepo(tmp_path / "state.db") as repo:
        run_watcher_tick(client, repo, cfg, reg, last_runs=last_runs, now_epoch=100.0)
        assert signals.calls == 1

        # Before interval expires, collect() must not be called.
        out_skip = run_watcher_tick(client, repo, cfg, reg, last_runs=last_runs, now_epoch=120.0)
        assert out_skip == []
        assert signals.calls == 1

        # Once interval expires, collect() runs again.
        run_watcher_tick(client, repo, cfg, reg, last_runs=last_runs, now_epoch=160.0)
        assert signals.calls == 2


def test_process_pending_commands_keys_action(tmp_path: Path) -> None:
    cfg = CommanderConfig()
    guard = _Guard()
    reg = PluginRegistry()
    reg.register_policy_guard(guard)
    client = _FakeClient(_target())

    with StateRepo(tmp_path / "state.db") as repo:
        c_ok = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            expected_group="grp",
            action="keys",
            payload={"keys": ["enter", "ctrl+c"]},
        )
        c_denied = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            expected_group="grp",
            action="keys",
            payload={"keys": ["FORBID"]},
        )
        c_mismatch = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            expected_group="other-grp",
            action="keys",
            payload={"keys": ["enter"]},
        )
        c_empty = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            action="keys",
            payload={"keys": []},
        )
        c_ws = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            action="keys",
            payload={"keys": ["bad key"]},
        )

        process_pending_commands(client, repo, cfg, reg)
        by_id = {c.id: c for c in repo.list_commands(status=None)}
        assert by_id[c_ok.id].status == "done"
        assert by_id[c_denied.id].status == "failed"
        assert "forbidden text" in by_id[c_denied.id].error
        assert by_id[c_mismatch.id].status == "failed"
        assert "GROUP_MISMATCH" in by_id[c_mismatch.id].error
        assert by_id[c_empty.id].status == "failed"
        assert by_id[c_ws.id].status == "failed"
        assert client.keys_sent == [("t1", ["enter", "ctrl+c"])]
        assert "web" in guard.seen_actors


def test_process_pending_commands_resolves_if_idle_for_done_target(tmp_path: Path) -> None:
    class _IfCaptureClient(_FakeClient):
        def __init__(self, target: Target) -> None:
            super().__init__(target)
            self.sent_if: list[str | None] = []

        def send_terminal(
            self,
            terminal: str,
            text: str,
            *,
            if_status: str | None = None,
            force: bool = False,
            wait: bool = False,
            timeout: int | None = None,
        ) -> dict[str, Any]:
            self.sent_if.append(if_status)
            return super().send_terminal(
                terminal, text, if_status=if_status, force=force, wait=wait, timeout=timeout
            )

    cfg = CommanderConfig()
    reg = PluginRegistry()
    done_target = Target(
        core_id="core1",
        address="t1",
        name="t1",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.role": "lead"},
        status=AgentStatus(state="done"),
        reported=True,
    )
    client = _IfCaptureClient(done_target)
    with StateRepo(tmp_path / "state.db") as repo:
        cmd = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            expected_group="grp",
            action="send",
            payload={"text": "resume", "if_status": "idle"},
        )
        process_pending_commands(client, repo, cfg, reg)
        updated = repo.list_commands(status=None)[0]
        assert updated.id == cmd.id and updated.status == "done"
        assert client.sent_if == [None]


def test_process_pending_commands_auto_mode_spawn_interrupt_and_close(tmp_path: Path) -> None:
    from hc_commander.domain.models import CloseAudit, CloseCheckItem

    class _HoldGate:
        gate_id = "hold:gate"

        def audit_close(self, target, signals) -> CloseAudit:
            return CloseAudit(
                verdict="HOLD",
                items=(CloseCheckItem(name="dirty", verdict="HOLD", detail="uncommitted"),),
            )

    cfg = CommanderConfig()
    reg = PluginRegistry()
    client = _FakeClient(_target())

    with StateRepo(tmp_path / "state.db") as repo:
        c_mode = repo.enqueue_command(
            actor="tailscale:u@example.com",
            terminal_key="__daemon__",
            action="auto_mode",
            payload={"mode": "watch_only"},
        )
        c_spawn = repo.enqueue_command(
            actor="tailscale:u@example.com",
            terminal_key="group:new-grp",
            expected_group="new-grp",
            action="spawn",
            payload={"group": "new-grp", "launcher": "shell", "on_existing": "new"},
        )
        c_int = repo.enqueue_command(
            actor="tailscale:u@example.com",
            terminal_key="core1:t1",
            expected_group="grp",
            action="interrupt",
            payload={},
        )
        process_pending_commands(client, repo, cfg, reg)
        by_id = {c.id: c for c in repo.list_commands(status=None)}
        assert by_id[c_mode.id].status == "done"
        assert repo.get_meta("watch_only") == "1"
        assert repo.get_meta("auto_decide_enabled") == "0"
        assert by_id[c_spawn.id].status == "done"
        assert len(client.spawned) == 1
        assert by_id[c_int.id].status == "done"
        assert client.interrupted == ["t1"]

        # CloseGate HOLD fails the close command unless force=True.
        reg.register_close_gate(_HoldGate())
        c_hold = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            expected_group="grp",
            action="close",
            payload={"force": False},
        )
        process_pending_commands(client, repo, cfg, reg)
        by_id = {c.id: c for c in repo.list_commands(status=None)}
        assert by_id[c_hold.id].status == "failed"
        assert "CLOSE_GATE_HOLD" in by_id[c_hold.id].error
        assert client.killed == []

        c_force = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            expected_group="grp",
            action="close",
            payload={"force": True},
        )
        process_pending_commands(client, repo, cfg, reg)
        by_id = {c.id: c for c in repo.list_commands(status=None)}
        assert by_id[c_force.id].status == "done"
        assert client.killed == ["t1"]
        assert client.removed == ["t1"]


def test_process_pending_commands_put_uploads_cleans_up_and_prompts(tmp_path: Path) -> None:
    cfg = CommanderConfig()
    reg = PluginRegistry()
    client = _FakeClient(_target())
    staged = tmp_path / "staged.png"
    staged.write_bytes(b"png-bytes")

    with StateRepo(tmp_path / "state.db") as repo:
        cmd = repo.enqueue_command(
            actor="tailscale:u@example.com",
            terminal_key="core1:t1",
            expected_group="grp",
            action="put",
            payload={
                "file_path": str(staged),
                "name": "staged.png",
                "send_prompt": "Please check {path}",
            },
        )
        process_pending_commands(client, repo, cfg, reg)
        updated = repo.list_commands(status=None)[0]
        assert updated.id == cmd.id and updated.status == "done"
        assert not staged.exists()
        assert client.puts == [("t1", "staged.png", b"png-bytes")]
        assert client.sent == [("t1", "Please check /tmp/hc-put/staged.png")]


def test_run_daemon_once_reconciles_direct_terminal_reply(tmp_path: Path) -> None:
    cfg = CommanderConfig()
    reg = PluginRegistry()
    working_target = Target(
        core_id="core1",
        address="t1",
        name="t1",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.role": "lead"},
        status=AgentStatus(state="working"),
        reported=True,
        turn=2,
    )
    client = _FakeClient(working_target)

    with StateRepo(tmp_path / "state.db") as repo:
        repo.upsert_terminal(
            "core1:t1",
            group_key="grp",
            paused=True,
            pause_reason="escalate",
            last_turn=2,
            last_status="done",
        )
        dec = repo.upsert_decision(
            dedupe_key="esc-1",
            terminal_key="core1:t1",
            group_key="grp",
            summary="Confirm",
            terminal_turn=2,
            terminal_status="done",
        )

        res = run_daemon_once(client, repo, cfg, reg)
        assert res["reconciled"] == [
            {
                "terminal_key": "core1:t1",
                "decision_id": dec.id,
                "reason": "terminal_working",
                "unpaused": True,
            }
        ]
        assert repo.list_decisions(status="open") == []
        trow = repo.get_terminal("core1:t1")
        assert trow is not None and trow["paused"] == 0


def test_process_pending_commands_plugin_action_success_failure_and_unknown(tmp_path: Path) -> None:
    from hc_commander.domain.models import PluginActionResult

    class _Handler:
        plugin_id = "demo"
        action_ids = ("ok_act", "fail_act")

        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any], str]] = []

        def execute(
            self, action_id: str, payload: dict[str, Any], context: Any
        ) -> PluginActionResult:
            self.calls.append((action_id, dict(payload), context.actor))
            if action_id == "fail_act":
                return PluginActionResult(ok=False, message="bad input")
            return PluginActionResult(ok=True, message="completed", data={"echo": payload.get("x")})

    cfg = CommanderConfig()
    reg = PluginRegistry()
    handler = _Handler()
    reg.register_action_handler(handler)
    client = _FakeClient(_target())

    with StateRepo(tmp_path / "state.db") as repo:
        c_ok = repo.enqueue_command(
            actor="web",
            terminal_key="plugin:demo:ok_act",
            action="plugin_action",
            payload={"plugin_id": "demo", "action_id": "ok_act", "params": {"x": 42}},
        )
        c_fail = repo.enqueue_command(
            actor="web",
            terminal_key="plugin:demo:fail_act",
            action="plugin_action",
            payload={"plugin_id": "demo", "action_id": "fail_act", "params": {}},
        )
        c_unk = repo.enqueue_command(
            actor="web",
            terminal_key="plugin:demo:missing",
            action="plugin_action",
            payload={"plugin_id": "demo", "action_id": "missing", "params": {}},
        )

        results = process_pending_commands(client, repo, cfg, reg)
        by_id = {c.id: c for c in repo.list_commands(status=None)}
        assert by_id[c_ok.id].status == "done"
        assert by_id[c_fail.id].status == "failed"
        assert "bad input" in by_id[c_fail.id].error
        assert by_id[c_unk.id].status == "failed"
        assert "UNKNOWN_PLUGIN_ACTION" in by_id[c_unk.id].error
        assert handler.calls == [("ok_act", {"x": 42}, "web"), ("fail_act", {}, "web")]
        assert any(r["id"] == c_ok.id and r["status"] == "done" for r in results)
        audit = repo.list_audit(limit=10)
        assert any(a["action"] == "plugin:demo:ok_act" and a["outcome"] == "ok" for a in audit)


def _run_loop(
    tmp_path: Path,
    monkeypatch,
    passes: list[Exception | None],
    decide_outcomes: list[Exception | None] | None = None,
) -> list[tuple]:
    """Run the daemon loop over scripted passes; return (decide_started, last_error) each."""
    db = tmp_path / "state.db"
    seen: list[tuple] = []
    stop_events: list[Any] = []
    decide_calls = 0

    class _Client:
        def __init__(self, **_: Any) -> None: ...
        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None: ...

    def _fake_events(*, stop_event: Any, **_: Any):
        stop_events.append(stop_event)
        thread = daemon_mod.threading.Thread(target=lambda: None)
        thread.start()
        return thread

    def _fake_decide(client, repo, config, registry, *, cancel_event=None, **kwargs):
        nonlocal decide_calls
        idx = decide_calls
        decide_calls += 1
        if decide_outcomes and idx < len(decide_outcomes) and decide_outcomes[idx] is not None:
            raise decide_outcomes[idx]
        return {"skipped_llm": True}

    def _fake_start_decide(**kwargs):
        on_finish = kwargs["on_finish"]
        wake_event = kwargs["wake_event"]
        stop_ev = kwargs["stop_event"]
        ok = False
        err_msg = ""
        try:
            _fake_decide(None, None, kwargs["config"], kwargs["registry"], cancel_event=stop_ev)
            ok = True
        except Exception as exc:
            if not stop_ev.is_set():
                is_domain = isinstance(exc, CommanderError)
                if is_domain and exc.code == "LLM_CANCELLED":
                    ok = True
                else:
                    err_msg = exc.message if is_domain else f"{type(exc).__name__}: {exc}"
        on_finish(ok, err_msg)
        wake_event.set()
        t = daemon_mod.threading.Thread(target=lambda: None)
        t.start()
        t.join()
        return t

    def _fake_once(client, repo, config, registry, *, last_runs, run_decide):
        seen.append((decide_calls > 0 and len(seen) == 0, repo.get_meta("last_error", "")))
        outcome = passes[len(seen) - 1]
        if len(seen) == len(passes):
            stop_events[0].set()
        if outcome is not None:
            raise outcome

    monkeypatch.setattr(daemon_mod, "HcClient", _Client)
    monkeypatch.setattr(daemon_mod, "_start_event_thread", _fake_events)
    monkeypatch.setattr(daemon_mod, "_start_decide_thread", _fake_start_decide)
    monkeypatch.setattr(daemon_mod, "run_daemon_once", _fake_once)
    daemon_mod.run_daemon_loop(
        CommanderConfig(), PluginRegistry(), state_dir=tmp_path, poll_interval=0.01
    )
    with StateRepo(db) as repo:
        seen.append(("final", repo.get_meta("last_error", "")))
    return seen


def test_failed_decide_waits_for_the_interval_and_keeps_its_error(tmp_path, monkeypatch) -> None:
    with StateRepo(tmp_path / "state.db") as repo:
        repo.set_meta("auto_decide_enabled", "1")
    failure = CommanderError("LLM_FAILED", "llm broke")
    seen = _run_loop(tmp_path, monkeypatch, [None, None, None], decide_outcomes=[failure])
    assert seen == [
        (True, ""),
        (False, "llm broke"),
        (False, "llm broke"),
        ("final", "llm broke"),
    ]


def test_old_errors_clear_and_shutdown_errors_are_not_recorded(tmp_path, monkeypatch) -> None:
    with StateRepo(tmp_path / "state.db") as repo:
        repo.set_meta("last_error", "from a previous run")
    killed = CommanderError("LLM_FAILED", "LLM launcher 'claude' exited 143: ")
    seen = _run_loop(tmp_path, monkeypatch, [None, None, killed])
    assert [err for _, err in seen] == ["from a previous run", "", "", ""]


def test_daemon_processes_commands_while_decider_is_blocked_and_cancels_cleanly(
    tmp_path: Path, monkeypatch
) -> None:
    import threading

    db = tmp_path / "state.db"
    target = _target()
    fake_client = _FakeClient(target)
    decide_started = threading.Event()
    decide_cancelled = threading.Event()
    command_done = threading.Event()

    with StateRepo(db) as repo:
        repo.set_meta("auto_decide_enabled", "1")
        cmd = repo.enqueue_command(
            actor="web",
            terminal_key=target.terminal_key,
            expected_group="grp",
            action="send",
            payload={"text": "urgent web command"},
        )

    class _Client:
        def __init__(self, **_: Any) -> None: ...
        def __enter__(self):
            return fake_client

        def __exit__(self, *_: object) -> None: ...

    stop_events: list[threading.Event] = []

    def _fake_events(*, stop_event: Any, **_: Any):
        stop_events.append(stop_event)
        t = threading.Thread(target=lambda: None)
        t.start()
        return t

    def _blocking_decide(client, repo, config, registry, *, cancel_event=None, **kwargs):
        decide_started.set()
        assert cancel_event is not None
        assert cancel_event.wait(timeout=3.0)
        decide_cancelled.set()
        raise CommanderError("LLM_CANCELLED", "cancelled", transient=True)

    orig_once = daemon_mod.run_daemon_once

    def _wrapping_once(client, repo, config, registry, *, last_runs, run_decide):
        res = orig_once(client, repo, config, registry, last_runs=last_runs, run_decide=run_decide)
        row = [c for c in repo.list_commands(status=None) if c.id == cmd.id][0]
        if row.status == "done":
            command_done.set()
        return res

    monkeypatch.setattr(daemon_mod, "HcClient", _Client)
    monkeypatch.setattr(daemon_mod, "_start_event_thread", _fake_events)
    monkeypatch.setattr(daemon_mod, "run_decide_cycle", _blocking_decide)
    monkeypatch.setattr(daemon_mod, "run_daemon_once", _wrapping_once)

    loop_thread = threading.Thread(
        target=lambda: daemon_mod.run_daemon_loop(
            CommanderConfig(), PluginRegistry(), state_dir=tmp_path, poll_interval=0.02
        ),
        daemon=True,
    )
    loop_thread.start()

    assert decide_started.wait(timeout=2.0)
    assert command_done.wait(timeout=2.0)
    assert fake_client.sent == [("t1", "urgent web command")]

    stop_events[0].set()
    loop_thread.join(timeout=3.0)
    assert not loop_thread.is_alive()
    assert decide_cancelled.is_set()
    with StateRepo(db) as repo:
        assert repo.get_meta("last_error", "") == ""


def test_process_pending_commands_spawn_forwards_create_cwd(tmp_path: Path, monkeypatch) -> None:
    captured: list[dict[str, Any]] = []

    def _fake_spawn_target(client, repo, config, registry, **kwargs):
        captured.append(dict(kwargs))
        return {"terminal_key": "core1:t2"}

    monkeypatch.setattr(daemon_mod, "spawn_target", _fake_spawn_target)
    cfg = CommanderConfig()
    reg = PluginRegistry()
    client = _FakeClient(_target())

    with StateRepo(tmp_path / "state.db") as repo:
        cmd = repo.enqueue_command(
            actor="web",
            terminal_key="group:new-grp",
            expected_group="new-grp",
            action="spawn",
            payload={
                "group": "new-grp",
                "role": "worker",
                "cwd": str(tmp_path / "fresh"),
                "create_cwd": True,
                "on_existing": "fail",
            },
        )
        results = process_pending_commands(client, repo, cfg, reg)
        assert any(r["id"] == cmd.id and r["status"] == "done" for r in results)
        assert len(captured) == 1
        assert captured[0]["group"] == "new-grp"
        assert captured[0]["role"] == "worker"
        assert captured[0]["create_cwd"] is True


def test_decision_resolve_unpauses_escalation_but_not_manual_pause(tmp_path: Path) -> None:
    cfg = CommanderConfig()
    reg = PluginRegistry()
    client = _FakeClient(_target())

    with StateRepo(tmp_path / "state.db") as repo:
        repo.upsert_terminal("core1:t1", group_key="grp", paused=True, pause_reason="escalate")
        dec = repo.upsert_decision(
            dedupe_key="esc:core1:t1",
            terminal_key="core1:t1",
            group_key="grp",
            summary="Need answer",
        )
        repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            action="decision_resolve",
            payload={"decision_id": dec.id, "note": "done"},
        )
        process_pending_commands(client, repo, cfg, reg)
        trow = repo.get_terminal("core1:t1")
        assert trow is not None and trow["paused"] == 0 and trow["pause_reason"] == ""

        # Manual pause stays paused even when a decision is resolved.
        repo.upsert_terminal("core1:t1", paused=True, pause_reason="manual")
        dec2 = repo.upsert_decision(
            dedupe_key="esc:core1:t1:2",
            terminal_key="core1:t1",
            group_key="grp",
            summary="Another",
        )
        repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            action="decision_resolve",
            payload={"decision_id": dec2.id},
        )
        process_pending_commands(client, repo, cfg, reg)
        trow2 = repo.get_terminal("core1:t1")
        assert trow2 is not None and trow2["paused"] == 1 and trow2["pause_reason"] == "manual"


def test_daemon_loop_triggers_fast_decide_on_needs_fast_decide(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "state.db"
    with StateRepo(db) as repo:
        repo.set_meta("auto_decide_enabled", "1")

    seen: list[bool] = []
    decide_pending = False
    stop_events: list[Any] = []

    class _Client:
        def __init__(self, **_: Any) -> None: ...
        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None: ...

    def _fake_events(*, stop_event: Any, **_: Any):
        stop_events.append(stop_event)
        thread = daemon_mod.threading.Thread(target=lambda: None)
        thread.start()
        return thread

    def _fake_start_decide(**kwargs):
        nonlocal decide_pending
        decide_pending = True
        kwargs["on_finish"](True, "")
        t = daemon_mod.threading.Thread(target=lambda: None)
        t.start()
        t.join()
        return t

    def _fake_once(client, repo, config, registry, *, last_runs, run_decide):
        nonlocal decide_pending
        seen.append(decide_pending)
        decide_pending = False
        if len(seen) == 3:
            stop_events[0].set()
        # Pass 1 is interval decide, pass 2 signals urgent fast decide, pass 3 must trigger decide.
        return {
            "commands": [],
            "reconciled": [],
            "watchers": [],
            "reminders": [],
            "needs_fast_decide": (len(seen) == 2),
            "fast_decide_urgent": (len(seen) == 2),
            "decide": None,
        }

    monkeypatch.setattr(daemon_mod, "HcClient", _Client)
    monkeypatch.setattr(daemon_mod, "_start_event_thread", _fake_events)
    monkeypatch.setattr(daemon_mod, "_start_decide_thread", _fake_start_decide)
    monkeypatch.setattr(daemon_mod, "run_daemon_once", _fake_once)
    cfg = CommanderConfig(
        core=CoreConfig(decide_interval_seconds=600, event_decide_debounce_seconds=15)
    )
    daemon_mod.run_daemon_loop(cfg, PluginRegistry(), state_dir=tmp_path, poll_interval=0.01)
    assert seen == [True, False, True]


def test_wake_daemon_in_process_sets_event(tmp_path: Path) -> None:
    ev = threading.Event()
    resolved = tmp_path.resolve()
    with daemon_mod._ACTIVE_WAKE_LOCK:
        daemon_mod._ACTIVE_WAKE_EVENTS[resolved] = ev
    try:
        assert wake_daemon(tmp_path) is True
        assert ev.is_set() is True
    finally:
        with daemon_mod._ACTIVE_WAKE_LOCK:
            daemon_mod._ACTIVE_WAKE_EVENTS.pop(resolved, None)


def test_wake_daemon_ignores_stale_pid_without_active_lock(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "daemon.lock").write_text("999999\n", encoding="utf-8")
    (tmp_path / "daemon.wake.pid").write_text("999999\n", encoding="utf-8")
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(daemon_mod.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    assert wake_daemon(tmp_path) is False
    assert killed == []


def test_wake_daemon_signals_sigusr1_when_lock_held(tmp_path: Path, monkeypatch) -> None:
    if not hasattr(signal, "SIGUSR1"):
        pytest.skip("SIGUSR1 unavailable")
    lock_path = tmp_path / "daemon.lock"
    fh = lock_path.open("a+", encoding="utf-8")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        foreign_pid = os.getpid() + 1000
        (tmp_path / "daemon.wake.pid").write_text(f"{foreign_pid}\n", encoding="utf-8")
        killed: list[tuple[int, int]] = []
        monkeypatch.setattr(daemon_mod.os, "kill", lambda pid, sig: killed.append((pid, sig)))
        assert wake_daemon(tmp_path) is True
        assert killed == [(foreign_pid, signal.SIGUSR1)]
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def test_run_daemon_loop_wakes_immediately_on_wake_daemon(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "state.db"
    with StateRepo(db):
        pass

    pass_one_done = threading.Event()
    stop_events: list[Any] = []
    passes = 0

    class _Client:
        core_id = "core1"

        def __init__(self, **_: Any) -> None: ...
        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None: ...

    def _fake_events(*, stop_event: Any, **_: Any):
        stop_events.append(stop_event)
        thread = threading.Thread(target=lambda: None)
        thread.start()
        return thread

    def _fake_once(client, repo, config, registry, *, last_runs, run_decide):
        nonlocal passes
        passes += 1
        if passes == 1:
            pass_one_done.set()
            return {"commands": [], "reconciled": [], "watchers": []}
        for cmd in repo.list_commands(status="pending"):
            repo.mark_command(cmd.id, "done")
        stop_events[0].set()
        return {"commands": [], "reconciled": [], "watchers": []}

    def _trigger() -> None:
        assert pass_one_done.wait(timeout=2.0)
        with StateRepo(db) as repo:
            repo.enqueue_command(actor="web", terminal_key="core1:t1", action="pause")
        assert wake_daemon(tmp_path) is True

    monkeypatch.setattr(daemon_mod, "HcClient", _Client)
    monkeypatch.setattr(daemon_mod, "_start_event_thread", _fake_events)
    monkeypatch.setattr(daemon_mod, "run_daemon_once", _fake_once)

    trigger_thread = threading.Thread(target=_trigger, daemon=True)
    trigger_thread.start()
    started = time.monotonic()
    daemon_mod.run_daemon_loop(
        CommanderConfig(),
        PluginRegistry(),
        state_dir=tmp_path,
        poll_interval=30.0,
    )
    elapsed = time.monotonic() - started
    trigger_thread.join(timeout=2.0)

    assert passes == 2
    assert elapsed < 2.0
    assert not (tmp_path / "daemon.wake.pid").exists()
    with StateRepo(db, readonly=True) as repo:
        cmds = repo.list_commands(limit=5)
        assert len(cmds) == 1 and cmds[0].status == "done"


def test_get_auto_status_excludes_finished_paused_terminals(tmp_path: Path) -> None:
    cfg = CommanderConfig()
    with StateRepo(tmp_path / "state.db") as repo:
        repo.upsert_terminal("core1:live_paused", paused=True, pause_reason="manual")
        repo.upsert_terminal(
            "core1:finished_paused",
            paused=True,
            pause_reason="escalate",
            finished_at="2026-12-22T01:00:00+00:00",
        )
        repo.upsert_terminal("core1:live_active", paused=False)
        st = daemon_mod.get_auto_status(repo, cfg, state_dir=tmp_path)
    assert st["paused_terminals"] == 1


def test_process_pending_commands_spawn_forwards_model_and_effort(
    tmp_path: Path, monkeypatch
) -> None:
    captured: list[dict[str, Any]] = []

    def _fake_spawn_target(client, repo, config, registry, **kwargs):
        captured.append(kwargs)
        return {"reused": False, "terminal_key": "core1:cmd1"}

    monkeypatch.setattr(daemon_mod, "spawn_target", _fake_spawn_target)

    db = tmp_path / "state.db"
    target = _target()
    fake_client = _FakeClient(target)
    with StateRepo(db) as repo:
        repo.enqueue_command(
            actor="web",
            terminal_key="group:hc-commander",
            expected_group="hc-commander",
            action="spawn",
            payload={
                "group": "hc-commander",
                "role": "commander",
                "launcher": "ay",
                "model": "gemini-4-neon-high",
                "effort": "xhigh",
                "on_existing": "new",
                "prompt": "/hcc-commander",
            },
        )
        results = daemon_mod.process_pending_commands(
            fake_client, repo, CommanderConfig(), PluginRegistry()
        )
        assert len(results) == 1
        assert results[0]["status"] == "done"
        assert results[0]["terminal_key"] == "core1:cmd1"

    assert len(captured) == 1
    assert captured[0]["group"] == "hc-commander"
    assert captured[0]["role"] == "commander"
    assert captured[0]["launcher"] == "ay"
    assert captured[0]["model"] == "gemini-4-neon-high"
    assert captured[0]["effort"] == "xhigh"
    assert captured[0]["on_existing"] == "new"
    assert captured[0]["prompt"] == "/hcc-commander"


def test_guarded_dispatch_and_keys_interrupt_escalation_metadata(tmp_path: Path) -> None:
    import json as _json

    class _VerdictGuard:
        def __init__(self, verdict: str, rule_id: str, reason: str) -> None:
            self.guard_id = rule_id
            self._verdict = verdict
            self._reason = reason

        def evaluate_action(self, t: Target, *, text: str, action: str, signals) -> GuardDecision:
            return GuardDecision(self._verdict, self.guard_id, self._reason)  # type: ignore[arg-type]

    target = _target()

    # Escalate on send populates recommendation and preserves reply_prompt;
    # escalate on keys and interrupt populates recommendation with empty reply_prompt.
    reg_esc = PluginRegistry()
    reg_esc.register_policy_guard(
        _VerdictGuard("escalate", "policy:need_approval", "Explicit human confirmation needed.")
    )
    with StateRepo(tmp_path / "esc_send.db") as repo:
        repo.enqueue_command(
            actor="web",
            terminal_key=target.terminal_key,
            expected_group=target.group,
            action="send",
            payload={"text": "  proceed with release  "},
        )
        results = process_pending_commands(_FakeClient(target), repo, CommanderConfig(), reg_esc)
        assert results[0]["status"] == "failed"
        decs = repo.list_decisions(status="open")
        assert len(decs) == 1
        assert decs[0].dedupe_key == f"guard:policy:need_approval:{target.terminal_key}"
        assert decs[0].reply_prompt == "proceed with release"
        assert "policy:need_approval" in decs[0].recommendation
        assert "Explicit human confirmation needed" in decs[0].recommendation
        assert _json.loads(decs[0].detail_json)["verdict"] == "escalate"

    with StateRepo(tmp_path / "esc_keys.db") as repo:
        repo.enqueue_command(
            actor="web",
            terminal_key=target.terminal_key,
            expected_group=target.group,
            action="keys",
            payload={"keys": ["Enter"]},
        )
        process_pending_commands(_FakeClient(target), repo, CommanderConfig(), reg_esc)
        decs = repo.list_decisions(status="open")
        assert len(decs) == 1
        assert decs[0].reply_prompt == ""
        assert "policy:need_approval" in decs[0].recommendation

    with StateRepo(tmp_path / "esc_int.db") as repo:
        repo.enqueue_command(
            actor="web",
            terminal_key=target.terminal_key,
            expected_group=target.group,
            action="interrupt",
            payload={},
        )
        process_pending_commands(_FakeClient(target), repo, CommanderConfig(), reg_esc)
        decs = repo.list_decisions(status="open")
        assert len(decs) == 1
        assert decs[0].reply_prompt == ""
        assert "policy:need_approval" in decs[0].recommendation

    # Deny on send must never create a decision with reply_prompt.
    reg_deny = PluginRegistry()
    reg_deny.register_policy_guard(
        _VerdictGuard("deny", "policy:hard_deny", "Hard blocked by policy.")
    )
    with StateRepo(tmp_path / "deny_send.db") as repo:
        repo.enqueue_command(
            actor="web",
            terminal_key=target.terminal_key,
            expected_group=target.group,
            action="send",
            payload={"text": "dangerous command"},
        )
        results = process_pending_commands(_FakeClient(target), repo, CommanderConfig(), reg_deny)
        assert results[0]["status"] == "failed"
        assert repo.list_decisions(status="open") == []


def test_operator_direct_escalation_suppresses_recursive_decision_and_logs_provenance(
    tmp_path: Path,
) -> None:
    class _EscalateOrAllowGuard:
        guard_id = "test:prov"

        def __init__(self) -> None:
            self.seen_signals: list[dict[str, Any]] = []

        def evaluate_action(self, t: Target, *, text: str, action: str, signals) -> GuardDecision:
            self.seen_signals.append(dict(signals))
            if "BLOCK" in text:
                return GuardDecision("escalate", "test:no_merge", "requires explicit confirmation")
            return GuardDecision("allow", "test:allowed_direct", "verified operator")

    class _CountingNotifier:
        name = "counter"

        def __init__(self) -> None:
            self.events: list[Any] = []

        def send(self, event: Any) -> None:
            self.events.append(event)

    target = _target()
    guard = _EscalateOrAllowGuard()
    notifier = _CountingNotifier()
    reg = PluginRegistry()
    reg.register_policy_guard(guard)
    reg.register_notifier(notifier)

    with StateRepo(tmp_path / "prov.db") as repo:
        orig_dec = repo.upsert_decision(
            dedupe_key="orig-1",
            terminal_key=target.terminal_key,
            group_key=target.group,
            category="merge_approval",
            summary="Merge ready?",
            reply_prompt="/merge 1",
        )
        # 1. operator_direct=True escalation must fail command WITHOUT spawning recursive decision.
        cmd_blocked = repo.enqueue_command(
            actor="tailscale:alice@example.com",
            terminal_key=target.terminal_key,
            expected_group=target.group,
            action="decision_accept",
            payload={
                "decision_id": orig_dec.id,
                "text": "BLOCK me",
                "operator_direct": True,
                "source": "web",
                "auth_method": "tailscale",
            },
        )
        # 2. Spoofed source="cli" + operator_direct=True must be coerced to operator_direct=False.
        cmd_cli_spoof = repo.enqueue_command(
            actor="web",
            terminal_key=target.terminal_key,
            expected_group=target.group,
            action="send",
            payload={
                "text": "ok cli",
                "operator_direct": True,
                "source": "cli",
            },
        )
        # 3. Verified web decision_accept with operator_confirmed=True records full audit detail.
        cmd_ok = repo.enqueue_command(
            actor="tailscale:alice@example.com",
            terminal_key=target.terminal_key,
            expected_group=target.group,
            action="decision_accept",
            payload={
                "decision_id": orig_dec.id,
                "text": "/merge 1",
                "operator_direct": True,
                "source": "web",
                "auth_method": "tailscale",
                "operator_confirmed": True,
                "override_mutex": True,
            },
        )
        results = process_pending_commands(_FakeClient(target), repo, CommanderConfig(), reg)
        by_id = {r["id"]: r for r in results}
        assert by_id[cmd_blocked.id]["status"] == "failed"
        assert by_id[cmd_cli_spoof.id]["status"] == "done"
        assert by_id[cmd_ok.id]["status"] == "done"

        # No recursive guard: decision created, no policy_escalate notification emitted.
        all_decs = repo.list_decisions(status=None)
        assert [d.id for d in all_decs] == [orig_dec.id]
        assert all_decs[0].status == "resolved"
        assert notifier.events == []

        # Verify provenance seen by guard.
        assert guard.seen_signals[0]["operator_direct"] is True
        assert guard.seen_signals[0]["source"] == "web"
        assert guard.seen_signals[0]["auth_method"] == "tailscale"
        assert guard.seen_signals[1]["operator_direct"] is False
        assert guard.seen_signals[1]["source"] == "cli"
        assert guard.seen_signals[2]["operator_confirmed"] is True
        assert guard.seen_signals[2]["override_mutex"] is True

        # Verify audit detail includes command_id, decision_id, source, auth_method, confirmed.
        audits = repo.list_audit(limit=10)
        ok_audit = next(a for a in audits if a["detail"].get("command_id") == cmd_ok.id)
        assert ok_audit["rule_id"] == "test:allowed_direct"
        assert ok_audit["detail"]["decision_id"] == orig_dec.id
        assert ok_audit["detail"]["source"] == "web"
        assert ok_audit["detail"]["auth_method"] == "tailscale"
        assert ok_audit["detail"]["operator_confirmed"] is True
        assert ok_audit["detail"]["override_mutex"] is True


def test_watcher_tick_survives_locked_audit_on_watcher_error(tmp_path: Path, monkeypatch) -> None:
    import sqlite3

    class _BoomWatcher:
        plugin_id = "boom_watcher"
        interval_seconds = 0

        def tick(self, context: Any) -> list[WatchIntent]:
            raise RuntimeError("boom")

    target = _target()
    reg = PluginRegistry()
    reg.register_watcher(_BoomWatcher())

    with StateRepo(tmp_path / "watcher_lock.db") as repo:

        def _locked_audit(**_: Any) -> None:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(repo, "append_audit", _locked_audit)
        outcomes = run_watcher_tick(
            _FakeClient(target),
            repo,
            CommanderConfig(),
            reg,
            last_runs={},
            now_epoch=100.0,
        )
        assert outcomes == [
            {"plugin_id": "boom_watcher", "outcome": "error", "error": "RuntimeError: boom"}
        ]


def test_daemon_loop_survives_transient_sqlite_lock_in_loop_error_and_shutdown(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3

    stop_events: list[threading.Event] = []
    target = _target()
    fake_client = _FakeClient(target)

    class _Client:
        def __init__(self, **_: Any) -> None: ...
        def __enter__(self):
            return fake_client

        def __exit__(self, *_: object) -> None: ...

    def _fake_events(*, stop_event: Any, **_: Any):
        stop_events.append(stop_event)
        t = threading.Thread(target=lambda: None)
        t.start()
        return t

    passes = 0

    def _fake_once(client, repo, config, registry, *, last_runs, run_decide):
        nonlocal passes
        passes += 1
        if passes == 1:
            raise RuntimeError("pass-1-boom")
        stop_events[0].set()
        return {"commands": [], "reconciled": [], "watchers": [], "reminders": []}

    orig_get_meta = StateRepo.get_meta
    orig_set_meta = StateRepo.set_meta
    meta_reads = 0

    def _flaky_get_meta(self: StateRepo, key: str, default: str | None = None) -> str | None:
        nonlocal meta_reads
        if key == "auto_decide_enabled":
            meta_reads += 1
            if meta_reads == 1:
                raise sqlite3.OperationalError("database is locked")
        return orig_get_meta(self, key, default)

    def _flaky_set_meta(self: StateRepo, key: str, value: str) -> None:
        if key == "last_error" or (key == "daemon_pid" and value == ""):
            raise sqlite3.OperationalError("database is locked")
        orig_set_meta(self, key, value)

    monkeypatch.setattr(daemon_mod, "HcClient", _Client)
    monkeypatch.setattr(daemon_mod, "_start_event_thread", _fake_events)
    monkeypatch.setattr(daemon_mod, "run_daemon_once", _fake_once)
    monkeypatch.setattr(StateRepo, "get_meta", _flaky_get_meta)
    monkeypatch.setattr(StateRepo, "set_meta", _flaky_set_meta)

    res = daemon_mod.run_daemon_loop(
        CommanderConfig(), PluginRegistry(), state_dir=tmp_path, poll_interval=0.01
    )
    assert res == {"stopped": True}
    assert passes == 2
    assert meta_reads >= 2


def test_process_pending_commands_handles_blocked_question_replies_and_guards(
    tmp_path: Path,
) -> None:
    menu_screen = """
────────────────────────────────────────
  Ask · Merge decision
  ❯ 1. 답변 후 머지 (Recommended)
       Wait for hornetmj reply.
    2. 지금 머지
       Squash merge right now.
    3. Type something else
  ↑/↓ to navigate · enter to select · esc to cancel
"""
    t_question = Target(
        core_id="core1",
        address="t8t",
        name="t8t",
        state="live",
        cwd=str(tmp_path),
        labels={"hcc.managed": "1", "hcc.group": "grp-q", "hcc.launcher": "claude"},
        status=AgentStatus(state="blocked", kind="question", app="claude-code"),
        reported=True,
        turn=4,
    )
    t_perm = Target(
        core_id="core1",
        address="t11",
        name="t11",
        state="live",
        cwd=str(tmp_path),
        labels={"hcc.managed": "1", "hcc.group": "grp-p", "hcc.launcher": "claude"},
        status=AgentStatus(state="blocked", kind="permission", app="claude-code"),
        reported=True,
        turn=2,
    )

    class _BlockedFakeClient(_FakeClient):
        def __init__(self, target: Target, screen: str = "") -> None:
            super().__init__(target)
            self._screen = screen
            self.sent_with_force: list[tuple[str, str, bool]] = []

        def read_terminal(self, terminal: str, *, lines: int = 0) -> dict[str, Any]:
            return {"text": self._screen}

        def send_terminal(
            self,
            terminal: str,
            text: str,
            *,
            if_status: str | None = None,
            force: bool = False,
            wait: bool = False,
            timeout: int | None = None,
        ) -> dict[str, Any]:
            self.sent_with_force.append((terminal, text, force))
            return super().send_terminal(
                terminal, text, if_status=if_status, force=force, wait=wait, timeout=timeout
            )

    class _BlockedKindGuard:
        guard_id = "test:blocked_guard"

        def __init__(self) -> None:
            self.seen_signals: list[dict[str, Any]] = []

        def evaluate_action(self, t: Target, *, text: str, action: str, signals) -> GuardDecision:
            self.seen_signals.append(dict(signals))
            if "FORBID" in text or text.strip() == "9":
                return GuardDecision("deny", self.guard_id, "blocked by policy")
            return GuardDecision("allow", self.guard_id, "")

    guard = _BlockedKindGuard()
    reg = PluginRegistry()
    reg.register_policy_guard(guard)

    # 1. decision_reply="1" on blocked (question) dispatches via keys_terminal, resolves decision,
    #    unpauses terminal, and records dispatch_mode="keys" in audit.
    q_client = _BlockedFakeClient(t_question, menu_screen)
    with StateRepo(tmp_path / "q.db") as repo:
        repo.upsert_terminal(t_question.terminal_key, paused=True, pause_reason="escalate")
        dec = repo.upsert_decision(
            dedupe_key="ask-1",
            terminal_key=t_question.terminal_key,
            group_key=t_question.group,
            category="merge_approval",
            summary="AskUserQuestion active",
            reply_prompt="/cubrid-pr-merge 9454",
        )
        # Guard deny still stops before dispatch.
        cmd_guard_deny = repo.enqueue_command(
            actor="tailscale:alice@example.com",
            terminal_key=t_question.terminal_key,
            expected_group=t_question.group,
            action="decision_reply",
            payload={
                "decision_id": dec.id,
                "text": "9",
                "operator_direct": True,
                "source": "web",
            },
        )
        # Unforced slash command on blocked question menu fails closed with guidance.
        cmd_slash = repo.enqueue_command(
            actor="tailscale:alice@example.com",
            terminal_key=t_question.terminal_key,
            expected_group=t_question.group,
            action="send",
            payload={
                "text": "/cubrid-pr-merge 9454",
                "force": False,
                "operator_direct": True,
                "source": "web",
            },
        )
        # Valid single-digit choice "1" succeeds via keys_terminal("enter").
        cmd_ok = repo.enqueue_command(
            actor="tailscale:alice@example.com",
            terminal_key=t_question.terminal_key,
            expected_group=t_question.group,
            action="decision_reply",
            payload={
                "decision_id": dec.id,
                "text": "1",
                "operator_direct": True,
                "source": "web",
            },
        )
        # Explicit force=True on send dispatches via send_terminal(..., force=True).
        cmd_force = repo.enqueue_command(
            actor="tailscale:alice@example.com",
            terminal_key=t_question.terminal_key,
            expected_group=t_question.group,
            action="send",
            payload={
                "text": "/cubrid-pr-merge 9454",
                "force": True,
                "operator_direct": True,
                "source": "web",
            },
        )

        results = process_pending_commands(q_client, repo, CommanderConfig(), reg)
        by_id = {r["id"]: r for r in results}
        assert by_id[cmd_guard_deny.id]["status"] == "failed"
        assert by_id[cmd_slash.id]["status"] == "failed"
        assert by_id[cmd_slash.id]["code"] == "HC_BLOCKED_QUESTION_MENU"
        assert by_id[cmd_ok.id]["status"] == "done"
        assert by_id[cmd_force.id]["status"] == "done"

        assert q_client.keys_sent == [("t8t", ["enter"])]
        assert q_client.sent_with_force == [("t8t", "/cubrid-pr-merge 9454", True)]
        assert guard.seen_signals[0]["blocked_kind"] == "question"

        dec_after = next(d for d in repo.list_decisions(status=None) if d.id == dec.id)
        assert dec_after.status == "resolved"
        trow = repo.get_terminal(t_question.terminal_key)
        assert trow is not None and bool(trow["paused"]) is False

        ok_audit = next(
            a for a in repo.list_audit(limit=20) if a["detail"].get("command_id") == cmd_ok.id
        )
        assert ok_audit["detail"]["dispatch_mode"] == "keys"
        assert ok_audit["detail"]["keys"] == ["enter"]
        assert ok_audit["detail"]["blocked_kind"] == "question"

    # 2. Non-question blocked (permission) fails closed with HC_BLOCKED unless force=True.
    p_client = _BlockedFakeClient(t_perm)
    with StateRepo(tmp_path / "p.db") as repo:
        repo.enqueue_command(
            actor="tailscale:alice@example.com",
            terminal_key=t_perm.terminal_key,
            expected_group=t_perm.group,
            action="send",
            payload={"text": "1", "force": False, "operator_direct": True, "source": "web"},
        )
        res_p = process_pending_commands(p_client, repo, CommanderConfig(), reg)
        assert res_p[0]["status"] == "failed"
        assert res_p[0]["code"] == "HC_BLOCKED"
        assert "HC_BLOCKED:" in res_p[0]["error"]
        assert p_client.sent_with_force == [] and p_client.keys_sent == []


def test_process_pending_commands_keys_if_status_delay_defer_and_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(
        "hc_commander.runtime.ops.time",
        type("T", (), {"sleep": staticmethod(sleeps.append), "time": time.time})(),
    )

    blocked_target = Target(
        core_id="core1",
        address="t1",
        name="t1",
        state="live",
        cwd=str(tmp_path),
        labels={"hcc.managed": "1", "hcc.group": "grp"},
        status=AgentStatus(state="blocked"),
        reported=True,
        turn=1,
    )

    class _RecordingGuard:
        guard_id = "test:rec_keys"

        def __init__(self) -> None:
            self.seen: list[dict[str, Any]] = []

        def evaluate_action(self, target, *, text: str, action: str, signals) -> GuardDecision:
            self.seen.append({"text": text, "action": action, "signals": dict(signals)})
            if "DEFER_KEY" in text:
                return GuardDecision("defer", self.guard_id, "wait for settle")
            if "ESC_KEY" in text:
                return GuardDecision("escalate", self.guard_id, "needs human")
            return GuardDecision("allow", self.guard_id, "")

    guard = _RecordingGuard()
    reg = PluginRegistry()
    reg.register_policy_guard(guard)
    client = _FakeClient(blocked_target)

    with StateRepo(tmp_path / "state.db") as repo:
        c_paced = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            expected_group="grp",
            action="keys",
            payload={
                "keys": ["down", "submit"],
                "delay_ms": 60,
                "if_status": "blocked",
                "operator_direct": True,
                "source": "web",
                "auth_method": "cookie",
            },
        )
        c_mismatch = repo.enqueue_command(
            actor="cli",
            terminal_key="core1:t1",
            expected_group="grp",
            action="keys",
            payload={"keys": ["enter"], "if_status": "idle"},
        )
        c_defer = repo.enqueue_command(
            actor="cli",
            terminal_key="core1:t1",
            expected_group="grp",
            action="keys",
            payload={"keys": ["DEFER_KEY"]},
        )
        c_web_esc = repo.enqueue_command(
            actor="web",
            terminal_key="core1:t1",
            expected_group="grp",
            action="keys",
            payload={"keys": ["ESC_KEY"], "operator_direct": True, "source": "web"},
        )

        results = process_pending_commands(client, repo, CommanderConfig(), reg)
        by_id = {r["id"]: r for r in results}
        assert by_id[c_paced.id]["status"] == "done"
        assert by_id[c_mismatch.id]["status"] == "failed"
        assert "STATUS_MISMATCH" in by_id[c_mismatch.id]["error"]
        assert by_id[c_defer.id]["status"] == "failed"
        assert "deferred by guard" in by_id[c_defer.id]["error"]
        assert by_id[c_web_esc.id]["status"] == "failed"
        assert "blocked by guard" in by_id[c_web_esc.id]["error"]

        assert client.keys_sent == [("t1", ["down"]), ("t1", ["enter"])]
        assert sleeps == [pytest.approx(0.06)]
        assert guard.seen[0]["signals"]["operator_direct"] is True
        assert guard.seen[0]["signals"]["auth_method"] == "cookie"
        # operator_direct=True web keys escalation does not create recursive decision.
        assert repo.list_decisions(status="open") == []

        # Finished target fails cleanly.
        finished = Target(
            core_id="core1",
            address="t1",
            name="t1",
            state="finished",
            cwd=str(tmp_path),
            labels={"hcc.managed": "1", "hcc.group": "grp"},
        )
        c_fin = repo.enqueue_command(
            actor="cli",
            terminal_key="core1:t1",
            action="keys",
            payload={"keys": ["enter"]},
        )
        res_fin = process_pending_commands(_FakeClient(finished), repo, CommanderConfig(), reg)
        fin_row = next(r for r in res_fin if r["id"] == c_fin.id)
        assert fin_row["status"] == "failed"
        assert "HC_FINISHED" in fin_row["error"]
