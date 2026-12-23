"""Unit tests for the auto-decider cycle, fail-closed guards, breaker, and archiving."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from hc_commander.config import CommanderConfig, CoreConfig, NotificationsConfig
from hc_commander.domain.models import (
    AgentStatus,
    GuardDecision,
    NotificationEvent,
    SignalBatch,
    SignalEntry,
    Target,
    TriageHint,
    TriageVerdict,
    WaitState,
)
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime.check import run_check
from hc_commander.runtime.decider import (
    archive_stale_decisions,
    collect_global_policy_fragments,
    reconcile_terminal_activity,
    run_decide_cycle,
    run_decision_reminders,
)
from hc_commander.store.repo import StateRepo


class _FakeClient:
    core_id = "core1"

    def __init__(self, targets: list[Target], screen: str = "ready >") -> None:
        self._targets = {t.address: t for t in targets}
        self._screen = screen
        self.sent: list[tuple[str, str, str | None]] = []
        self.keys_sent: list[tuple[str, list[str]]] = []

    def list_terminals(self, *, all: bool = False, labels=None) -> list[Target]:
        return list(self._targets.values())

    def get_terminal(self, terminal: str) -> Target:
        return self._targets[terminal]

    def read_terminal(self, terminal: str, *, lines: int = 0) -> dict[str, Any]:
        return {"text": self._screen}

    def keys_terminal(self, terminal: str, keys) -> dict[str, Any]:
        self.keys_sent.append((terminal, list(keys)))
        return {"turn": 1}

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
        self.sent.append((terminal, text, if_status))
        return {"turn": 1, "started": True}


class _DenyGuard:
    guard_id = "test:no_deploy"

    def prompt_fragments(self, target: Target, signals) -> list[str]:
        return ["Never run deploy."]

    def evaluate_action(self, target: Target, *, text: str, action: str, signals) -> GuardDecision:
        if "deploy" in text:
            return GuardDecision("deny", self.guard_id, "deploy blocked")
        return GuardDecision("allow", self.guard_id, "")


class _RecordingNotifier:
    name = "rec"

    def __init__(self) -> None:
        self.events: list[NotificationEvent] = []

    def send(self, event: NotificationEvent) -> None:
        self.events.append(event)


def _target(addr: str = "t1", status: str = "idle", turn: int = 1) -> Target:
    return Target(
        core_id="core1",
        address=addr,
        name=addr,
        state="live",
        cwd="/tmp/repo",
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.role": "lead"},
        status=AgentStatus(state=status),
        reported=True,
        turn=turn,
    )


def test_decider_skips_when_unchanged_and_no_candidates(tmp_path: Path) -> None:
    cfg = CommanderConfig(core=CoreConfig(max_consecutive_auto=2))
    reg = PluginRegistry()
    client = _FakeClient([_target(status="working")])
    with StateRepo(tmp_path / "state.db") as repo:
        calls = 0

        def _llm(_prompt: str) -> str:
            nonlocal calls
            calls += 1
            return json.dumps({"decisions": []})

        res = run_decide_cycle(client, repo, cfg, reg, llm_invoker=_llm)
        assert res["skipped_llm"] is True
        assert res["reason"] == "no_candidates"
        assert calls == 0


def test_decider_guard_blocks_send_escalates_and_notifies(tmp_path: Path) -> None:
    cfg = CommanderConfig(core=CoreConfig(max_consecutive_auto=3))
    notifier = _RecordingNotifier()
    reg = PluginRegistry()
    reg.register_policy_guard(_DenyGuard())
    reg.register_notifier(notifier)
    client = _FakeClient([_target()])

    with StateRepo(tmp_path / "state.db") as repo:
        res = run_decide_cycle(
            client,
            repo,
            cfg,
            reg,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t1",
                            "action": "send",
                            "summary": "Wants to deploy",
                            "recommendation": "Approve",
                            "reply_prompt": "run deploy now",
                        }
                    ]
                }
            ),
        )
        assert res["outcomes"][0]["outcome"] == "guard_escalated"
        assert client.sent == []
        row = repo.get_terminal("core1:t1")
        assert row is not None and row["paused"] == 1
        decs = repo.list_decisions(status="open")
        assert len(decs) == 1
        assert decs[0].recommendation == "Approve"
        assert decs[0].reply_prompt == ""
        assert len(notifier.events) == 1
        assert notifier.events[0].kind == "auto_guard_escalate"


def test_decider_circuit_breaker_trips_on_consecutive_sends(tmp_path: Path) -> None:
    cfg = CommanderConfig(core=CoreConfig(max_consecutive_auto=2))
    notifier = _RecordingNotifier()
    reg = PluginRegistry()
    reg.register_notifier(notifier)

    with StateRepo(tmp_path / "state.db") as repo:
        for turn in (1, 2):
            client = _FakeClient([_target(turn=turn)], screen=f"turn {turn}")
            res = run_decide_cycle(
                client,
                repo,
                cfg,
                reg,
                llm_invoker=lambda _p: json.dumps(
                    {
                        "decisions": [
                            {
                                "terminal_key": "core1:t1",
                                "action": "send",
                                "summary": "Continue tests",
                                "reply_prompt": "continue",
                            }
                        ]
                    }
                ),
            )
            assert res["outcomes"][0]["outcome"] == "sent"
            assert client.sent[0][2] == "idle"
        assert res["outcomes"][0]["breaker_tripped"] is True
        row = repo.get_terminal("core1:t1")
        assert row is not None and row["breaker_tripped"] == 1 and row["paused"] == 1
        assert any(e.kind == "circuit_breaker" for e in notifier.events)


def test_decider_re_escalation_and_auto_send_dismiss_superseded_decisions(tmp_path: Path) -> None:
    cfg = CommanderConfig(core=CoreConfig(max_consecutive_auto=5))
    reg = PluginRegistry()

    with StateRepo(tmp_path / "state.db") as repo:
        client1 = _FakeClient([_target(turn=1)], screen="first prompt")
        r1 = run_decide_cycle(
            client1,
            repo,
            cfg,
            reg,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t1",
                            "action": "escalate",
                            "category": "plan_approval",
                            "summary": "Initial escalation",
                        }
                    ]
                }
            ),
        )
        d1_id = r1["outcomes"][0]["decision_id"]
        assert [d.id for d in repo.list_decisions(status="open")] == [d1_id]

        # Resume and re-escalate on updated context/category -> old decision is dismissed.
        repo.upsert_terminal("core1:t1", paused=False, pause_reason="")
        client2 = _FakeClient([_target(turn=1)], screen="updated policy prompt")
        r2 = run_decide_cycle(
            client2,
            repo,
            cfg,
            reg,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t1",
                            "action": "escalate",
                            "category": "design_choice",
                            "summary": "Re-escalated decision",
                        }
                    ]
                }
            ),
        )
        d2_id = r2["outcomes"][0]["decision_id"]
        assert d2_id != d1_id
        assert [d.id for d in repo.list_decisions(status="open")] == [d2_id]
        dismissed = {d.id: d for d in repo.list_decisions(status="dismissed")}
        assert d1_id in dismissed
        assert f"#{d2_id}" in dismissed[d1_id].resolution_note

        # Resume and auto-send -> remaining open decision for terminal_key is dismissed.
        repo.upsert_terminal("core1:t1", paused=False, pause_reason="")
        client3 = _FakeClient([_target(turn=1)], screen="standing auto policy prompt")
        r3 = run_decide_cycle(
            client3,
            repo,
            cfg,
            reg,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t1",
                            "action": "send",
                            "summary": "Auto approved",
                            "reply_prompt": "Proceed",
                        }
                    ]
                }
            ),
        )
        assert r3["outcomes"][0]["outcome"] == "sent"
        assert repo.list_decisions(status="open") == []


def test_archive_stale_decisions(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    old_iso = (now - timedelta(hours=30)).isoformat(timespec="seconds")
    recent_iso = (now - timedelta(hours=2)).isoformat(timespec="seconds")

    with StateRepo(tmp_path / "state.db") as repo:
        repo.upsert_terminal("core1:old", finished_at=old_iso)
        repo.upsert_terminal("core1:recent", finished_at=recent_iso)
        repo.upsert_decision(
            dedupe_key="d-old",
            terminal_key="core1:old",
            group_key="g",
            summary="old decision",
        )
        repo.upsert_decision(
            dedupe_key="d-recent",
            terminal_key="core1:recent",
            group_key="g",
            summary="recent decision",
        )
        archived = archive_stale_decisions(repo, live_keys=set(), stale_hours=24, now=now)
        assert archived == 1
        open_decs = repo.list_decisions(status="open")
        dismissed = repo.list_decisions(status="dismissed")
        assert [d.dedupe_key for d in open_decs] == ["d-recent"]
        assert [d.dedupe_key for d in dismissed] == ["d-old"]
        assert dismissed[0].resolution_note == "auto-archived: terminal closed"


def test_decider_send_clears_if_idle_when_live_terminal_is_done(tmp_path: Path) -> None:
    cfg = CommanderConfig(core=CoreConfig(max_consecutive_auto=3))
    reg = PluginRegistry()
    client = _FakeClient([_target(status="done", turn=1)], screen="finished >")

    with StateRepo(tmp_path / "state.db") as repo:
        res = run_decide_cycle(
            client,
            repo,
            cfg,
            reg,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t1",
                            "action": "send",
                            "summary": "Continue",
                            "reply_prompt": "next step",
                        }
                    ]
                }
            ),
        )
    assert res["outcomes"][0]["outcome"] == "sent"
    assert client.sent == [("t1", "next step", None)]


def test_reconcile_resolves_escalate_and_guard_on_working_or_turn_advance(tmp_path: Path) -> None:
    now = datetime(2026, 12, 21, 11, 0, 0, tzinfo=UTC)
    with StateRepo(tmp_path / "state.db") as repo:
        repo.upsert_terminal(
            "core1:t1",
            group_key="grp",
            paused=True,
            pause_reason="escalate",
            last_turn=2,
            last_status="done",
        )
        d_esc = repo.upsert_decision(
            dedupe_key="escalate:core1:t1:h1",
            terminal_key="core1:t1",
            group_key="grp",
            summary="Need confirmation",
            terminal_turn=2,
            terminal_status="done",
        )
        d_guard = repo.upsert_decision(
            dedupe_key="auto-guard:cubrid:no_merge:core1:t1",
            terminal_key="core1:t1",
            group_key="grp",
            category="policy",
            summary="Merge blocked",
            terminal_turn=2,
            terminal_status="done",
        )

        # Case 1: direct reply switches terminal to working (even before turn increments).
        client_working = _FakeClient([_target(status="working", turn=2)])
        res1 = reconcile_terminal_activity(client_working, repo, now=now)
        assert len(res1) == 2
        assert all(item["unpaused"] is True for item in res1)
        assert repo.list_decisions(status="open") == []
        resolved = {d.id: d for d in repo.list_decisions(status="resolved")}
        assert resolved[d_esc.id].resolution_note == "auto-resolved: answered directly in terminal"
        assert (
            resolved[d_guard.id].resolution_note == "auto-resolved: answered directly in terminal"
        )
        trow = repo.get_terminal("core1:t1")
        assert trow is not None
        assert trow["paused"] == 0
        assert trow["pause_reason"] == ""
        assert trow["last_user_activity_at"] == now.isoformat(timespec="seconds")
        audit_actions = [a["action"] for a in repo.list_audit()]
        assert "decision_auto_resolve" in audit_actions
        assert "auto_unpause" in audit_actions

        # Case 2: fast reply finishes before daemon polls (done turn=2 -> done turn=3).
        repo.upsert_terminal(
            "core1:t1",
            paused=True,
            pause_reason="cubrid:no_merge_2",
            last_turn=2,
            last_status="done",
        )
        d_fast = repo.upsert_decision(
            dedupe_key="auto-guard:cubrid:no_merge_2:core1:t1",
            terminal_key="core1:t1",
            group_key="grp",
            category="policy",
            summary="Merge blocked again",
            terminal_turn=2,
            terminal_status="done",
        )
        client_done = _FakeClient([_target(status="done", turn=3)])
        res2 = reconcile_terminal_activity(client_done, repo, now=now + timedelta(seconds=5))
        assert res2 == [
            {
                "terminal_key": "core1:t1",
                "decision_id": d_fast.id,
                "reason": "turn_advanced",
                "unpaused": True,
            }
        ]
        trow2 = repo.get_terminal("core1:t1")
        assert trow2 is not None and trow2["paused"] == 0 and trow2["last_turn"] == 3


def test_reconcile_edge_cases_and_preservations(tmp_path: Path) -> None:
    now = datetime(2026, 12, 21, 11, 5, 0, tzinfo=UTC)
    with StateRepo(tmp_path / "state.db") as repo:
        # Pre-migration / legacy decision (terminal_turn=None, terminal_status="")
        repo.upsert_terminal(
            "core1:legacy",
            group_key="grp",
            paused=True,
            pause_reason="escalate",
            last_turn=4,
            last_status="done",
        )
        d_legacy = repo.upsert_decision(
            dedupe_key="legacy-1",
            terminal_key="core1:legacy",
            group_key="grp",
            summary="Legacy decision",
        )

        # Decision created while terminal was already working at turn=5
        repo.upsert_terminal("core1:work", group_key="grp", last_turn=5, last_status="working")
        d_work = repo.upsert_decision(
            dedupe_key="work-1",
            terminal_key="core1:work",
            group_key="grp",
            summary="Created while working",
            terminal_turn=5,
            terminal_status="working",
        )

        # Manual pause must NOT be unpaused
        repo.upsert_terminal(
            "core1:manual",
            group_key="grp",
            paused=True,
            pause_reason="debugging locally",
            last_turn=1,
            last_status="done",
        )

        # Circuit breaker must NOT be auto-resolved or unpaused
        repo.upsert_terminal(
            "core1:brk",
            group_key="grp",
            paused=True,
            pause_reason="circuit_breaker",
            breaker_tripped=True,
            last_turn=2,
            last_status="done",
        )
        d_brk = repo.upsert_decision(
            dedupe_key="breaker:core1:brk",
            terminal_key="core1:brk",
            group_key="grp",
            category="circuit_breaker",
            summary="Circuit breaker tripped",
            terminal_turn=2,
            terminal_status="done",
        )

        # Global decision with empty terminal_key must remain untouched
        d_global = repo.upsert_decision(
            dedupe_key="ops:health",
            terminal_key="",
            group_key=None,
            category="ops_health",
            summary="Global alert",
        )

        client_same = _FakeClient(
            [
                _target("legacy", status="done", turn=4),
                _target("work", status="working", turn=5),
                _target("manual", status="working", turn=2),
                _target("brk", status="working", turn=3),
            ]
        )
        res_same = reconcile_terminal_activity(client_same, repo, now=now)
        assert res_same == []
        open_ids = {d.id for d in repo.list_decisions(status="open")}
        assert open_ids == {d_legacy.id, d_work.id, d_brk.id, d_global.id}
        manual_row = repo.get_terminal("core1:manual")
        assert manual_row is not None and manual_row["paused"] == 1
        assert manual_row["pause_reason"] == "debugging locally"
        brk_row = repo.get_terminal("core1:brk")
        assert brk_row is not None and brk_row["paused"] == 1 and brk_row["breaker_tripped"] == 1

        # Now legacy transitions to working and work advances to turn=6 -> both resolve.
        client_next = _FakeClient(
            [
                _target("legacy", status="working", turn=4),
                _target("work", status="done", turn=6),
                _target("manual", status="done", turn=2),
                _target("brk", status="done", turn=3),
            ]
        )
        res_next = reconcile_terminal_activity(client_next, repo, now=now + timedelta(seconds=10))
        resolved_ids = {r["decision_id"] for r in res_next}
        assert resolved_ids == {d_legacy.id, d_work.id}
        remaining_open = {d.id for d in repo.list_decisions(status="open")}
        assert remaining_open == {d_brk.id, d_global.id}

        # Reopening d_legacy pins it to current turn/status (4, working); poll stays no-op.
        repo.update_decision_status(d_legacy.id, "reopen", note="reopened")
        res_reopen = reconcile_terminal_activity(
            _FakeClient([_target("legacy", status="working", turn=4)]),
            repo,
            now=now + timedelta(seconds=20),
        )
        assert res_reopen == []
        assert any(d.id == d_legacy.id for d in repo.list_decisions(status="open"))


def test_decider_retriggers_guard_reopens_auto_resolved_decision(tmp_path: Path) -> None:
    cfg = CommanderConfig(core=CoreConfig(max_consecutive_auto=3, user_cooldown_seconds=0))
    reg = PluginRegistry()
    reg.register_policy_guard(_DenyGuard())
    t1_turn1 = _FakeClient([_target(status="done", turn=1)], screen="turn 1 >")

    with StateRepo(tmp_path / "state.db") as repo:
        res1 = run_decide_cycle(
            t1_turn1,
            repo,
            cfg,
            reg,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t1",
                            "action": "send",
                            "summary": "Wants deploy 1",
                            "reply_prompt": "run deploy",
                        }
                    ]
                }
            ),
        )
        assert res1["outcomes"][0]["outcome"] == "guard_escalated"
        first_id = res1["outcomes"][0]["decision_id"]

        # Direct reply resolves and unpauses on turn 2.
        t1_turn2_work = _FakeClient([_target(status="working", turn=2)], screen="working >")
        reconcile_terminal_activity(t1_turn2_work, repo)
        assert repo.list_decisions(status="open") == []

        # Same guard triggers again on turn 2 (done): must reopen the decision.
        t1_turn2_done = _FakeClient([_target(status="done", turn=2)], screen="turn 2 done >")
        res2 = run_decide_cycle(
            t1_turn2_done,
            repo,
            cfg,
            reg,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t1",
                            "action": "send",
                            "summary": "Wants deploy 2",
                            "reply_prompt": "run deploy again",
                        }
                    ]
                }
            ),
        )
        assert res2["outcomes"][0]["outcome"] == "guard_escalated"
        open_decs = repo.list_decisions(status="open")
        assert len(open_decs) == 1
        assert open_decs[0].id == first_id
        assert open_decs[0].terminal_turn == 2
        assert open_decs[0].terminal_status == "done"


def test_decider_defer_wait_external_and_empty_reply_notification(tmp_path: Path) -> None:
    class _DeferGuard:
        guard_id = "test:mutex"

        def prompt_fragments(self, target: Target, signals) -> list[str]:
            return []

        def evaluate_action(
            self, target: Target, *, text: str, action: str, signals
        ) -> GuardDecision:
            return GuardDecision("defer", self.guard_id, "orchestrator active")

    notifier = _RecordingNotifier()
    reg = PluginRegistry()
    reg.register_notifier(notifier)
    reg.register_policy_guard(_DeferGuard())
    cfg = CommanderConfig(core=CoreConfig(user_cooldown_seconds=0))

    with StateRepo(tmp_path / "state.db") as repo:
        res_defer = run_decide_cycle(
            _FakeClient([_target(status="done", turn=1)], screen="ready >"),
            repo,
            cfg,
            reg,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t1",
                            "action": "send",
                            "summary": "Continue",
                            "reply_prompt": "continue",
                        }
                    ]
                }
            ),
        )
        assert res_defer["outcomes"][0]["outcome"] == "guard_deferred"
        assert repo.list_decisions(status="open") == []
        assert notifier.events == []
        trow = repo.get_terminal("core1:t1")
        assert trow is not None and trow["paused"] == 0
        assert trow["wait_state_json"] is not None

        # wait_external stores wait_kind/wait_label
        reg2 = PluginRegistry()
        reg2.register_notifier(notifier)
        res_wait = run_decide_cycle(
            _FakeClient([_target(addr="t2", status="done", turn=1)], screen="waiting CI"),
            repo,
            cfg,
            reg2,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t2",
                            "action": "wait_external",
                            "summary": "Waiting on CI run",
                            "wait_kind": "ci",
                            "wait_label": "CI running",
                        }
                    ]
                }
            ),
        )
        assert res_wait["outcomes"][0]["outcome"] == "wait_external"
        t2_wait = json.loads(repo.get_terminal("core1:t2")["wait_state_json"])
        assert t2_wait["kind"] == "ci" and t2_wait["label"] == "CI running"

        # empty reply escalation now notifies
        res_empty = run_decide_cycle(
            _FakeClient([_target(addr="t3", status="done", turn=1)], screen="question?"),
            repo,
            cfg,
            reg2,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t3",
                            "action": "send",
                            "summary": "Missing reply prompt",
                            "reply_prompt": "",
                        }
                    ]
                }
            ),
        )
        assert res_empty["outcomes"][0]["outcome"] == "escalated_empty_reply"
        assert len(notifier.events) == 1
        assert notifier.events[0].kind == "escalate"


def test_decider_wait_signature_change_wakes_candidate(tmp_path: Path) -> None:
    class _DynSignal:
        plugin_id = "dyn"

        def __init__(self) -> None:
            self.wait: WaitState | None = WaitState(
                kind="ci", label="CI #1", signature="ci:running"
            )

        def collect(self, targets):
            entries = {}
            for t in targets:
                entries[t.terminal_key] = SignalEntry(
                    target_key=t.terminal_key, wait_state=self.wait
                )
            return SignalBatch(plugin_id=self.plugin_id, entries=entries)

    sig = _DynSignal()
    reg = PluginRegistry()
    reg.register_signal_provider(sig)
    cfg = CommanderConfig(core=CoreConfig(user_cooldown_seconds=0))
    client = _FakeClient([_target(status="done", turn=1)], screen="same screen")
    calls = 0

    def _llm(_p: str) -> str:
        nonlocal calls
        calls += 1
        return json.dumps(
            {
                "decisions": [
                    {
                        "terminal_key": "core1:t1",
                        "action": "wait_external" if sig.wait else "noop",
                        "summary": "Wait" if sig.wait else "Done",
                    }
                ]
            }
        )

    with StateRepo(tmp_path / "state.db") as repo:
        run_decide_cycle(client, repo, cfg, reg, llm_invoker=_llm)
        assert calls == 1
        # Unchanged wait signature -> skipped at 0 tokens.
        res_skip = run_decide_cycle(client, repo, cfg, reg, llm_invoker=_llm)
        assert res_skip["skipped_llm"] is True
        assert calls == 1
        # Signature cleared (CI finished) -> wakes up immediately.
        sig.wait = None
        run_decide_cycle(client, repo, cfg, reg, llm_invoker=_llm)
        assert calls == 2


def test_run_decision_reminders_active_hours_and_milestones(tmp_path: Path) -> None:
    kst = timezone(timedelta(hours=9))
    notifier = _RecordingNotifier()
    reg = PluginRegistry()
    reg.register_notifier(notifier)
    cfg = CommanderConfig(
        notifications=NotificationsConfig(
            reminder_minutes=(30, 60),
            active_hours_start=10,
            active_hours_end=22,
        )
    )
    with StateRepo(tmp_path / "state.db") as repo:
        dec = repo.upsert_decision(
            dedupe_key="rem-1",
            terminal_key="core1:t1",
            group_key="grp",
            summary="Merge PR?",
        )
        created_dt = datetime.fromisoformat(dec.created_at)
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=UTC)
        created_kst = created_dt.astimezone(kst)

        # Quiet hours (e.g., 08:00 local, even if >60m elapsed): suppressed.
        quiet_dt = (created_kst + timedelta(hours=2)).replace(hour=8, minute=0)
        if quiet_dt <= created_kst + timedelta(minutes=65):
            quiet_dt += timedelta(days=1)
        assert run_decision_reminders(repo, cfg, reg, now=quiet_dt) == []
        assert notifier.events == []

        # Active hours (e.g., 10:05 local on same or next day): fires single highest milestone (60m)
        # and marks both 30 and 60 so 30m does not re-fire.
        active_dt = quiet_dt.replace(hour=10, minute=5)
        sent = run_decision_reminders(repo, cfg, reg, now=active_dt)
        assert len(sent) == 1
        assert sent[0]["milestone_minutes"] == 60
        assert sent[0]["marked"] == [30, 60]
        assert len(notifier.events) == 1
        assert notifier.events[0].kind == "decision_reminder"

        # Subsequent tick -> no duplicate reminders.
        assert run_decision_reminders(repo, cfg, reg, now=active_dt + timedelta(minutes=10)) == []


def test_global_policy_fragments_do_not_leak_first_target(tmp_path: Path) -> None:
    class _LeakCheckGuard:
        guard_id = "test:leak_check"

        def prompt_fragments(self, target: Target, signals) -> list[str]:
            if target.address:
                return [f"LEAKED:{target.address}"]
            return ["GLOBAL_ONLY"]

        def evaluate_action(self, target, *, text: str, action: str, signals) -> GuardDecision:
            return GuardDecision("allow", self.guard_id, "")

    cfg = CommanderConfig()
    reg = PluginRegistry()
    reg.register_policy_guard(_LeakCheckGuard())
    frags, warnings = collect_global_policy_fragments(cfg, reg)
    assert warnings == []
    assert frags == ["GLOBAL_ONLY"]

    client = _FakeClient([_target("t1", status="done", turn=1)], screen="done >")
    with StateRepo(tmp_path / "state.db") as repo:
        res_decide = run_decide_cycle(client, repo, cfg, reg, dry_run=True)
        assert "GLOBAL_ONLY" in res_decide["prompt"]
        assert "LEAKED:t1" not in res_decide["prompt"]

        res_check = run_check(client, repo, cfg, reg, dry_run=True)
        assert "GLOBAL_ONLY" in res_check["prompt"]
        assert "LEAKED:t1" not in res_check["prompt"]


def test_triage_hint_skips_non_urgent_and_never_skips_blocked(tmp_path: Path) -> None:
    class _HintGuard:
        guard_id = "test:hint"

        def triage_hint(self, target: Target, signals) -> TriageHint | None:
            return TriageHint(
                skip=True,
                reason="test:auto_wait",
                verdict=TriageVerdict(
                    kind="wait_external",
                    summary="Waiting on external job",
                    category="test_wait",
                ),
            )

        def evaluate_action(self, target, *, text: str, action: str, signals) -> GuardDecision:
            return GuardDecision("allow", self.guard_id, "")

    cfg = CommanderConfig()
    reg = PluginRegistry()
    reg.register_policy_guard(_HintGuard())

    idle_target = _target("t_idle", status="done", turn=1)
    blocked_target = _target("t_blk", status="blocked", turn=1)
    client = _FakeClient([idle_target, blocked_target], screen="ready >")

    with StateRepo(tmp_path / "state.db") as repo:
        calls = 0

        def _llm(_prompt: str) -> str:
            nonlocal calls
            calls += 1
            return json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t_blk",
                            "action": "escalate",
                            "summary": "Blocked needs human",
                        }
                    ]
                }
            )

        res = run_decide_cycle(client, repo, cfg, reg, llm_invoker=_llm)
        assert calls == 1
        assert res["candidate_count"] == 1
        assert {"terminal_key": "core1:t_idle", "reason": "test:auto_wait"} in res["skipped"]
        idle_row = repo.get_terminal("core1:t_idle")
        assert idle_row is not None and idle_row["triage_json"] is not None
        assert json.loads(idle_row["triage_json"])["kind"] == "wait_external"
        assert res["outcomes"][0]["terminal_key"] == "core1:t_blk"
        assert "elapsed_ms" in res
        audit = repo.list_audit(limit=5)
        decide_rows = [a for a in audit if a["action"] == "decide_cycle"]
        assert len(decide_rows) == 1
        assert decide_rows[0]["outcome"] == "ok"
        assert decide_rows[0]["detail"]["launcher"] == "custom"
        assert decide_rows[0]["detail"]["candidate_count"] == 1


def test_decider_auto_trusts_folder_prompt_zero_token_and_dedupes(tmp_path: Path) -> None:
    trusted_root = tmp_path / "gh"
    repo_dir = trusted_root / "hc-commander-cubrid"
    repo_dir.mkdir(parents=True)
    cfg = CommanderConfig(
        core=CoreConfig(
            max_consecutive_auto=5,
            trusted_cwd_prefixes=(str(trusted_root),),
        )
    )
    reg = PluginRegistry()
    screen = (
        f"Accessing workspace:\n"
        f"{repo_dir}\n"
        f"Quick safety check: Is this a project you created or one you trust?\n"
        f"1. Yes, I trust this folder\n"
        f"❯ 2. No, exit\n"
    )
    target = Target(
        core_id="core1",
        address="t65",
        name="t65",
        state="live",
        cwd=str(repo_dir),
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.role": "worker"},
        status=AgentStatus(state="blocked"),
        reported=True,
        turn=0,
    )
    client = _FakeClient([target], screen=screen)

    with StateRepo(tmp_path / "state.db") as repo:
        calls = 0

        def _llm(_prompt: str) -> str:
            nonlocal calls
            calls += 1
            return json.dumps({"decisions": []})

        dry = run_decide_cycle(client, repo, cfg, reg, dry_run=True, llm_invoker=_llm)
        assert dry["skipped_llm"] is True
        assert dry["reason"] == "auto_trust_only"
        assert client.keys_sent == []
        assert calls == 0
        assert len(dry["auto_trust"]) == 1
        assert dry["auto_trust"][0]["keys"] == ["up", "enter"]

        res = run_decide_cycle(client, repo, cfg, reg, llm_invoker=_llm)
        assert calls == 0
        assert res["skipped_llm"] is True
        assert res["reason"] == "auto_trust_only"
        assert client.keys_sent == [("t65", ["up", "enter"])]
        assert res["outcomes"][0]["outcome"] == "keys_sent"
        assert res["outcomes"][0]["tool"] == "claude"
        assert repo.list_decisions(status="open") == []

        # Second cycle with unchanged screen skips via handled_key and does not resend keys.
        res2 = run_decide_cycle(client, repo, cfg, reg, llm_invoker=_llm)
        assert calls == 0
        assert client.keys_sent == [("t65", ["up", "enter"])]
        assert {"terminal_key": "core1:t65", "reason": "unchanged"} in res2["skipped"]


def test_decider_does_not_auto_trust_untrusted_cwd(tmp_path: Path) -> None:
    trusted_root = tmp_path / "gh"
    untrusted_dir = tmp_path / "outside"
    trusted_root.mkdir()
    untrusted_dir.mkdir()
    cfg = CommanderConfig(core=CoreConfig(trusted_cwd_prefixes=(str(trusted_root),)))
    reg = PluginRegistry()
    screen = (
        f"Accessing workspace:\n"
        f"{untrusted_dir}\n"
        f"Quick safety check: Is this a project you created or one you trust?\n"
        f"1. Yes, I trust this folder\n"
        f"❯ 2. No, exit\n"
    )
    target = Target(
        core_id="core1",
        address="t66",
        name="t66",
        state="live",
        cwd=str(untrusted_dir),
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.role": "worker"},
        status=AgentStatus(state="blocked"),
        reported=True,
        turn=0,
    )
    client = _FakeClient([target], screen=screen)

    with StateRepo(tmp_path / "state.db") as repo:
        calls = 0

        def _llm(_prompt: str) -> str:
            nonlocal calls
            calls += 1
            return json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t66",
                            "action": "escalate",
                            "summary": "Untrusted folder prompt needs human approval",
                        }
                    ]
                }
            )

        res = run_decide_cycle(client, repo, cfg, reg, llm_invoker=_llm)
        assert calls == 1
        assert client.keys_sent == []
        assert res["outcomes"][0]["outcome"] == "escalated"


def test_decider_separates_recommendation_and_reply_prompt(tmp_path: Path) -> None:
    from hc_commander.domain.triage import build_check_prompt
    from hc_commander.runtime.decider import build_decide_prompt

    decide_prompt = build_decide_prompt([{"terminal_key": "core1:t1"}], [])
    check_prompt = build_check_prompt([{"terminal_key": "core1:t1"}], [])
    for prompt in (decide_prompt, check_prompt):
        assert "recommendation" in prompt
        assert "HUMAN" in prompt
        assert "reply_prompt" in prompt
        assert "AGENT" in prompt

    class _EscalateGuard:
        guard_id = "test:esc_deploy"

        def evaluate_action(
            self, target: Target, *, text: str, action: str, signals
        ) -> GuardDecision:
            return GuardDecision("escalate", self.guard_id, "needs human confirmation")

    cfg = CommanderConfig(core=CoreConfig(max_consecutive_auto=3))

    # Guard escalate preserves both recommendation and verbatim reply_prompt.
    reg_esc = PluginRegistry()
    reg_esc.register_policy_guard(_EscalateGuard())
    with StateRepo(tmp_path / "esc.db") as repo:
        run_decide_cycle(
            _FakeClient([_target()]),
            repo,
            cfg,
            reg_esc,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t1",
                            "action": "send",
                            "summary": "Wants to deploy",
                            "recommendation": "Verify staging checklist before approving",
                            "reply_prompt": "run deploy now",
                        }
                    ]
                }
            ),
        )
        dec = repo.list_decisions(status="open")[0]
        assert dec.recommendation == "Verify staging checklist before approving"
        assert dec.reply_prompt == "run deploy now"

    # action='escalate' stores human-only recommendation with empty reply_prompt,
    # or preserves a concrete verbatim reply_prompt when provided.
    reg = PluginRegistry()
    with StateRepo(tmp_path / "escalate.db") as repo:
        run_decide_cycle(
            _FakeClient([_target("t1"), _target("t2")]),
            repo,
            cfg,
            reg,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t1",
                            "action": "escalate",
                            "summary": "Need choice",
                            "recommendation": "Compare option A and B in plan.md.",
                            "reply_prompt": "",
                        },
                        {
                            "terminal_key": "core1:t2",
                            "action": "escalate",
                            "summary": "Ready for phase 2",
                            "recommendation": "Review plan.md then approve.",
                            "reply_prompt": "confirmed-issue-flow implement CBRD-1",
                        },
                    ]
                }
            ),
        )
        by_term = {d.terminal_key: d for d in repo.list_decisions(status="open")}
        assert by_term["core1:t1"].recommendation == "Compare option A and B in plan.md."
        assert by_term["core1:t1"].reply_prompt == ""
        assert by_term["core1:t2"].recommendation == "Review plan.md then approve."
        assert by_term["core1:t2"].reply_prompt == "confirmed-issue-flow implement CBRD-1"


def test_decider_prompt_suggested_replies_and_guard_metadata(tmp_path: Path) -> None:
    from hc_commander.runtime.decider import (
        DECIDE_RESPONSE_SCHEMA,
        build_decide_prompt,
        parse_decide_response,
    )

    # Schema exposes optional suggested_replies without adding it to required fields.
    item_schema = DECIDE_RESPONSE_SCHEMA["properties"]["decisions"]["items"]
    assert "suggested_replies" in item_schema["properties"]
    assert "suggested_replies" not in item_schema["required"]

    prompt = build_decide_prompt([{"terminal_key": "core1:t1"}], [])
    assert "MUST populate reply_prompt" in prompt
    assert "suggested_replies" in prompt
    assert "Option A vs Option B" in prompt

    # parse_decide_response validates, trims, deduplicates, and caps suggested_replies to 3.
    parsed = parse_decide_response(
        json.dumps(
            {
                "decisions": [
                    {
                        "terminal_key": "core1:t1",
                        "action": "escalate",
                        "summary": "Choose branch strategy",
                        "recommendation": "Pick Option A for speed or Option B for clean history.",
                        "reply_prompt": "",
                        "suggested_replies": [
                            {"label": "  Option A: Now  ", "prompt": "  proceed with option A  "},
                            {"label": "Invalid empty prompt", "prompt": "   "},
                            {"label": "", "prompt": "missing label"},
                            {"label": "Dup prompt", "prompt": "proceed with option A"},
                            {"label": "Option B: Wait", "prompt": "wait for upstream merge"},
                            {"label": "Option C: Skip", "prompt": "skip this change"},
                            {"label": "Option D: Overflow", "prompt": "should be capped"},
                        ],
                    },
                    {
                        "terminal_key": "core1:t2",
                        "action": "escalate",
                        "summary": "No quick choices provided",
                    },
                ]
            }
        )
    )
    assert parsed[0]["suggested_replies"] == [
        {"label": "Option A: Now", "prompt": "proceed with option A"},
        {"label": "Option B: Wait", "prompt": "wait for upstream merge"},
        {"label": "Option C: Skip", "prompt": "skip this change"},
    ]
    assert parsed[1]["suggested_replies"] == []

    cfg = CommanderConfig(core=CoreConfig(max_consecutive_auto=3))

    # escalate stores validated suggested_replies in detail["suggested_replies"].
    with StateRepo(tmp_path / "suggested.db") as repo:
        run_decide_cycle(
            _FakeClient([_target("t1"), _target("t2")]),
            repo,
            cfg,
            PluginRegistry(),
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t1",
                            "action": "escalate",
                            "summary": "Pick approach A or B",
                            "recommendation": "Option A is faster; Option B avoids rebasing.",
                            "reply_prompt": "choose option A",
                            "suggested_replies": [
                                {"label": "Option A", "prompt": "choose option A"},
                                {"label": "Option B", "prompt": "choose option B"},
                            ],
                        },
                        {
                            "terminal_key": "core1:t2",
                            "action": "escalate",
                            "summary": "Manual external check",
                            "recommendation": "Inspect dashboard manually.",
                            "reply_prompt": "",
                        },
                    ]
                }
            ),
        )
        by_term = {d.terminal_key: d for d in repo.list_decisions(status="open")}
        d1_detail = json.loads(by_term["core1:t1"].detail_json)
        assert d1_detail["suggested_replies"] == [
            {"label": "Option A", "prompt": "choose option A"},
            {"label": "Option B", "prompt": "choose option B"},
        ]
        d2_detail = json.loads(by_term["core1:t2"].detail_json)
        assert "suggested_replies" not in d2_detail

    # Guard escalate fills blank recommendation & preserves reply_prompt;
    # guard deny fills recommendation & ALWAYS clears reply_prompt.
    class _EscalateNoRecGuard:
        guard_id = "test:esc_policy"

        def evaluate_action(
            self, target: Target, *, text: str, action: str, signals
        ) -> GuardDecision:
            return GuardDecision("escalate", self.guard_id, "explicit human approval required.")

    class _DenyNoRecGuard:
        guard_id = "test:deny_policy"

        def evaluate_action(
            self, target: Target, *, text: str, action: str, signals
        ) -> GuardDecision:
            return GuardDecision("deny", self.guard_id, "destructive command forbidden.")

    reg_esc = PluginRegistry()
    reg_esc.register_policy_guard(_EscalateNoRecGuard())
    with StateRepo(tmp_path / "guard_esc.db") as repo:
        run_decide_cycle(
            _FakeClient([_target("t3")]),
            repo,
            cfg,
            reg_esc,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t3",
                            "action": "send",
                            "summary": "Run merge command",
                            "reply_prompt": "run merge now",
                        }
                    ]
                }
            ),
        )
        dec_esc = repo.list_decisions(status="open")[0]
        assert dec_esc.reply_prompt == "run merge now"
        assert "test:esc_policy" in dec_esc.recommendation
        assert "explicit human approval required" in dec_esc.recommendation
        assert "Send suggested" in dec_esc.recommendation

    reg_deny = PluginRegistry()
    reg_deny.register_policy_guard(_DenyNoRecGuard())
    with StateRepo(tmp_path / "guard_deny.db") as repo:
        run_decide_cycle(
            _FakeClient([_target("t4")]),
            repo,
            cfg,
            reg_deny,
            llm_invoker=lambda _p: json.dumps(
                {
                    "decisions": [
                        {
                            "terminal_key": "core1:t4",
                            "action": "send",
                            "summary": "Run destructive wipe",
                            "reply_prompt": "rm -rf /tmp/data",
                        }
                    ]
                }
            ),
        )
        dec_deny = repo.list_decisions(status="open")[0]
        assert dec_deny.reply_prompt == ""
        assert "test:deny_policy" in dec_deny.recommendation
        assert "destructive command forbidden" in dec_deny.recommendation
        assert "cannot be sent automatically" in dec_deny.recommendation
