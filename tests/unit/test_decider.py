"""Unit tests for the auto-decider cycle, fail-closed guards, breaker, and archiving."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hc_commander.config import CommanderConfig, CoreConfig
from hc_commander.domain.models import (
    AgentStatus,
    GuardDecision,
    NotificationEvent,
    Target,
)
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime.decider import archive_stale_decisions, run_decide_cycle
from hc_commander.store.repo import StateRepo


class _FakeClient:
    core_id = "core1"

    def __init__(self, targets: list[Target], screen: str = "ready >") -> None:
        self._targets = {t.address: t for t in targets}
        self._screen = screen
        self.sent: list[tuple[str, str, str | None]] = []

    def list_terminals(self, *, all: bool = False, labels=None) -> list[Target]:
        return list(self._targets.values())

    def get_terminal(self, terminal: str) -> Target:
        return self._targets[terminal]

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
        assert len(repo.list_decisions(status="open")) == 1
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
