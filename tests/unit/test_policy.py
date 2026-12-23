"""Unit tests for deterministic PolicyGuard evaluation."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hc_commander.config import CommanderConfig
from hc_commander.domain.models import GuardDecision, Target
from hc_commander.domain.policy import RegexForbidGuard, evaluate_guards
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime.ops import send_target, spawn_target
from hc_commander.store.repo import StateRepo


def _target() -> Target:
    return Target(
        core_id="c",
        address="t1",
        name="t1",
        state="live",
        cwd="/tmp",
        labels={"hcc.managed": "1"},
    )


class _RewriteGuard:
    guard_id = "test:rewrite"

    def evaluate_action(
        self, target: Target, *, text: str, action: str, signals: Mapping[str, Any]
    ) -> GuardDecision:
        if "BAD" in text:
            return GuardDecision("rewrite", self.guard_id, "sanitized", rewritten_text="SAFE")
        return GuardDecision("allow", self.guard_id, "")


class _RaisingGuard:
    guard_id = "test:boom"

    def evaluate_action(
        self, target: Target, *, text: str, action: str, signals: Mapping[str, Any]
    ) -> GuardDecision:
        raise RuntimeError("boom")


def test_regex_forbid_guard_blocks_and_allows() -> None:
    guard = RegexForbidGuard([r"git push --force(?!-with-lease)\b"])
    blocked = guard.evaluate_action(
        _target(), text="git push --force origin main", action="send", signals={}
    )
    allowed = guard.evaluate_action(
        _target(), text="git push --force-with-lease", action="send", signals={}
    )
    assert blocked.verdict == "deny"
    assert allowed.verdict == "allow"


def test_evaluate_guards_chains_rewrites_and_fails_closed() -> None:
    target = _target()
    # Rewrite feeds into subsequent guard.
    res = evaluate_guards(
        [_RewriteGuard(), RegexForbidGuard([r"^SAFE$"])],
        target,
        text="run BAD",
        action="send",
    )
    assert res.verdict == "deny"

    # Exceptions fail closed to escalate.
    err_res = evaluate_guards([_RaisingGuard()], target, text="hello", action="send")
    assert err_res.verdict == "escalate"
    assert err_res.rule_id == "test:boom:error"

    # Standalone rewrite preserves rewritten_text.
    rw = evaluate_guards([_RewriteGuard()], target, text="BAD", action="send")
    assert rw.verdict == "rewrite"
    assert rw.rewritten_text == "SAFE"


def test_spawn_and_send_propagate_actor_into_guard_signals(tmp_path: Path) -> None:
    class _ActorGuard:
        guard_id = "test:actor"

        def __init__(self) -> None:
            self.seen: list[tuple[str, str | None]] = []

        def prompt_fragments(self, target: Target, signals: Mapping[str, Any]) -> list[str]:
            return []

        def evaluate_action(
            self, target: Target, *, text: str, action: str, signals: Mapping[str, Any]
        ) -> GuardDecision:
            self.seen.append((action, signals.get("actor")))
            return GuardDecision("allow", self.guard_id, "")

    class _FakeClient:
        core_id = "c1"

        def __init__(self) -> None:
            self._t = _target()

        def list_terminals(self, *, all: bool = False, labels=None) -> list[Target]:
            return []

        def get_terminal(self, terminal: str) -> Target:
            return self._t

        def run_terminal(self, **kwargs: Any) -> Target:
            return self._t

        def send_terminal(self, terminal: str, text: str, **kwargs: Any) -> dict[str, Any]:
            return {"turn": 1, "started": True}

    guard = _ActorGuard()
    reg = PluginRegistry()
    reg.register_policy_guard(guard)
    cfg = CommanderConfig()
    client = _FakeClient()

    with StateRepo(tmp_path / "state.db") as repo:
        spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="grp",
            cwd=str(tmp_path),
            launcher="shell",
            prompt="hello",
            actor="svc-actor",
        )
        send_target(
            client,
            repo,
            cfg,
            reg,
            terminal="t1",
            text="follow-up",
            actor="svc-actor",
        )

    assert guard.seen == [("spawn_prompt", "svc-actor"), ("send", "svc-actor")]


def test_evaluate_guards_defer_precedence() -> None:
    class _DeferGuard:
        guard_id = "test:defer"

        def evaluate_action(
            self, target: Target, *, text: str, action: str, signals: Mapping[str, Any]
        ) -> GuardDecision:
            return GuardDecision("defer", self.guard_id, "orchestrator running")

    class _EscalateGuard:
        guard_id = "test:esc"

        def evaluate_action(
            self, target: Target, *, text: str, action: str, signals: Mapping[str, Any]
        ) -> GuardDecision:
            return GuardDecision("escalate", self.guard_id, "needs human")

    target = _target()
    # defer > rewrite > allow
    res_defer = evaluate_guards([_RewriteGuard(), _DeferGuard()], target, text="BAD", action="send")
    assert res_defer.verdict == "defer"
    # escalate > defer
    res_esc = evaluate_guards([_DeferGuard(), _EscalateGuard()], target, text="ok", action="send")
    assert res_esc.verdict == "escalate"
    # deny > escalate > defer
    res_deny = evaluate_guards(
        [_DeferGuard(), _EscalateGuard(), RegexForbidGuard([r"ok"])],
        target,
        text="ok",
        action="send",
    )
    assert res_deny.verdict == "deny"
