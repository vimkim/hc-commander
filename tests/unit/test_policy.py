"""Unit tests for deterministic PolicyGuard evaluation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hc_commander.domain.models import GuardDecision, Target
from hc_commander.domain.policy import RegexForbidGuard, evaluate_guards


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
