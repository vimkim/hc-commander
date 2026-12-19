"""Pure state transitions for circuit breakers and sticky decisions."""

from __future__ import annotations

from dataclasses import dataclass

from hc_commander.domain.models import CommanderError, DecisionStatus

__all__ = [
    "BreakerState",
    "record_auto_outcome",
    "transition_decision",
]

_DECISION_TRANSITIONS: dict[tuple[DecisionStatus, str], DecisionStatus] = {
    ("open", "resolve"): "resolved",
    ("open", "dismiss"): "dismissed",
    ("resolved", "reopen"): "open",
    ("dismissed", "reopen"): "open",
}


@dataclass(frozen=True)
class BreakerState:
    """Immutable snapshot of a terminal's auto-send circuit breaker."""

    consecutive: int
    tripped: bool


def record_auto_outcome(
    consecutive: int,
    tripped: bool,
    *,
    max_consecutive: int,
    is_auto_send: bool,
) -> BreakerState:
    """Advance or reset the consecutive auto-send breaker."""
    if not is_auto_send:
        return BreakerState(consecutive=0, tripped=False)
    next_count = consecutive + 1
    should_trip = tripped or (max_consecutive > 0 and next_count >= max_consecutive)
    return BreakerState(consecutive=next_count, tripped=should_trip)


def transition_decision(current_status: DecisionStatus, action: str) -> DecisionStatus:
    """Return the next decision status or raise CommanderError on illegal transition."""
    key = (current_status, action)
    if key not in _DECISION_TRANSITIONS:
        raise CommanderError(
            "INVALID_DECISION_TRANSITION",
            f"cannot apply action '{action}' to decision in status '{current_status}'",
            details={"current_status": current_status, "action": action},
        )
    return _DECISION_TRANSITIONS[key]
