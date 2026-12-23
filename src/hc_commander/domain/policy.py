"""Deterministic PolicyGuard chain and built-in regex forbid guard."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from hc_commander.domain.models import GuardDecision, Target

__all__ = [
    "PolicyGuardLike",
    "RegexForbidGuard",
    "evaluate_guards",
    "format_guard_recommendation",
]


class PolicyGuardLike(Protocol):
    """Minimal protocol satisfied by PolicyGuard plugins and built-in guards."""

    guard_id: str

    def evaluate_action(
        self,
        target: Target,
        *,
        text: str,
        action: str,
        signals: Mapping[str, Any],
    ) -> GuardDecision: ...


class RegexForbidGuard:
    """Built-in configurable guard that blocks outgoing sends matching regex patterns."""

    def __init__(
        self,
        patterns: Sequence[str],
        *,
        guard_id: str = "core:regex_forbid",
        verdict: str = "deny",
    ) -> None:
        self.guard_id = guard_id
        self._verdict = "escalate" if verdict == "escalate" else "deny"
        self._compiled: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
            (pattern, re.compile(pattern)) for pattern in patterns if pattern
        )

    def prompt_fragments(self, target: Target, signals: Mapping[str, Any]) -> list[str]:
        if not self._compiled:
            return []
        lines = [f"- Never send commands matching: `{raw}`" for raw, _ in self._compiled]
        return ["Forbidden send patterns:\n" + "\n".join(lines)]

    def evaluate_action(
        self,
        target: Target,
        *,
        text: str,
        action: str,
        signals: Mapping[str, Any],
    ) -> GuardDecision:
        for raw, pattern in self._compiled:
            if pattern.search(text):
                return GuardDecision(
                    verdict=self._verdict,  # type: ignore[arg-type]
                    rule_id=self.guard_id,
                    reason=f"matched forbidden pattern: {raw}",
                )
        return GuardDecision(verdict="allow", rule_id=self.guard_id, reason="")


_PRECEDENCE = {"allow": 0, "rewrite": 1, "defer": 2, "escalate": 3, "deny": 4}


def evaluate_guards(
    guards: Sequence[PolicyGuardLike],
    target: Target,
    *,
    text: str,
    action: str,
    signals: Mapping[str, Any] | None = None,
) -> GuardDecision:
    """Run all guards fail-closed with precedence deny > escalate > defer > rewrite > allow.

    When a guard returns ``rewrite``, subsequent guards inspect the rewritten text.
    """
    ctx_signals: Mapping[str, Any] = signals if signals is not None else {}
    current_text = text
    was_rewritten = False
    best: GuardDecision | None = None

    for guard in guards:
        guard_id = getattr(guard, "guard_id", guard.__class__.__name__)
        try:
            decision = guard.evaluate_action(
                target,
                text=current_text,
                action=action,
                signals=ctx_signals,
            )
        except Exception as exc:
            decision = GuardDecision(
                verdict="escalate",
                rule_id=f"{guard_id}:error",
                reason=f"guard raised {type(exc).__name__}: {exc}",
            )

        if decision.verdict == "rewrite" and decision.rewritten_text is not None:
            current_text = decision.rewritten_text
            was_rewritten = True

        if best is None or _PRECEDENCE[decision.verdict] >= _PRECEDENCE[best.verdict]:
            if decision.verdict != "allow" or best is None:
                best = decision

        if decision.verdict == "deny":
            return decision

    if best is None:
        return GuardDecision(verdict="allow", rule_id="core:none", reason="")

    if best.verdict == "allow" and was_rewritten:
        return GuardDecision(
            verdict="rewrite",
            rule_id="core:rewrite",
            reason="rewritten by policy guard",
            rewritten_text=current_text,
        )

    if best.verdict == "rewrite":
        return GuardDecision(
            verdict="rewrite",
            rule_id=best.rule_id,
            reason=best.reason,
            rewritten_text=current_text,
        )

    return best


def format_guard_recommendation(
    guard: GuardDecision,
    *,
    has_reply_prompt: bool = False,
) -> str:
    """Build clear human-facing guidance for a policy guard escalation or denial."""
    reason = guard.reason.strip().rstrip(".")
    if guard.verdict == "deny":
        prefix = f"Blocked by policy guard '{guard.rule_id}'"
        base = f"{prefix}: {reason}." if reason else f"{prefix}."
        return (
            f"{base} This action cannot be sent automatically; review the terminal and "
            "handle manually or resolve this decision."
        )
    prefix = f"Policy guard '{guard.rule_id}' requires approval"
    base = f"{prefix}: {reason}." if reason else f"{prefix}."
    if has_reply_prompt:
        return (
            f"{base} Review the terminal and use Send suggested to approve the blocked "
            "reply, Reply with an alternative, or Resolve to dismiss."
        )
    return (
        f"{base} Review the terminal and handle manually, send an alternative via Reply, "
        "or Resolve this decision."
    )
