"""Unit tests for domain models, triage helpers, and state transitions."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from hc_commander.config import is_within_active_hours, parse_config_text
from hc_commander.domain.keys import (
    check_keys_preconditions,
    normalize_key_delay_ms,
    normalize_key_sequence,
    normalize_keys_if_status,
)
from hc_commander.domain.models import (
    AgentStatus,
    CloseAudit,
    CloseCheckItem,
    CommanderError,
    FirstMessageInfo,
    Target,
    WaitState,
    classify_attention_state,
    resolve_wait_state,
)
from hc_commander.domain.state_machine import record_auto_outcome, transition_decision
from hc_commander.domain.triage import (
    build_check_prompt,
    compute_handled_key,
    normalize_screen_tail,
    parse_check_response,
    policy_fingerprint,
    should_skip_triage,
)


def _target(**overrides) -> Target:
    base = {
        "core_id": "core1",
        "address": "t1",
        "name": "worker",
        "state": "live",
        "cwd": "/tmp/repo",
        "labels": {"hcc.managed": "1", "hcc.group": "grp", "hcc.role": "lead"},
    }
    base.update(overrides)
    return Target(**base)


def test_target_effective_status_and_attention_rank() -> None:
    blocked = _target(status=AgentStatus(state="blocked", kind="permission", msg="Allow?"))
    unsent = _target(first_message=FirstMessageInfo(sent=False, reason="trust_dialog"))
    done = _target(status=AgentStatus(state="done"))
    idle = _target(status=AgentStatus(state="idle"))
    working = _target(status=AgentStatus(state="working"))
    unreported = _target()
    finished = _target(state="finished", status=AgentStatus(state="done"))

    assert blocked.effective_status == "blocked"
    assert unsent.effective_status == "first_message_unsent"
    assert unreported.effective_status == "unreported"
    assert finished.effective_status == "finished"

    assert blocked.attention_rank == 0
    assert unsent.attention_rank == 0
    assert done.attention_rank < idle.attention_rank < working.attention_rank
    assert working.attention_rank < unreported.attention_rank < finished.attention_rank


def test_close_audit_combine_precedence() -> None:
    allow = CloseAudit.combine((CloseCheckItem("a", "ALLOW", "ok"),))
    record = CloseAudit.combine(
        (CloseCheckItem("a", "ALLOW", "ok"), CloseCheckItem("b", "RECORD", "note"))
    )
    hold = CloseAudit.combine(
        (CloseCheckItem("b", "RECORD", "note"), CloseCheckItem("c", "HOLD", "dirty"))
    )
    assert allow.verdict == "ALLOW"
    assert record.verdict == "RECORD"
    assert hold.verdict == "HOLD"


def test_normalize_screen_tail_strips_ansi_and_limits_lines() -> None:
    raw = "\x1b]7501;state=working\x07\x1b[32mhello\x1b[0m   world\n\nline2\nline3\n"
    assert normalize_screen_tail(raw, max_lines=2) == "line2\nline3"
    assert normalize_screen_tail(raw, max_lines=5) == "hello world\nline2\nline3"


def test_handled_key_changes_when_policy_or_signals_change() -> None:
    fp1 = policy_fingerprint(["rule a"])
    fp2 = policy_fingerprint(["rule b"])
    k1 = compute_handled_key("tail", "idle", 1, fp1, "", "sig1")
    k2 = compute_handled_key("tail", "idle", 1, fp2, "", "sig1")
    k3 = compute_handled_key("tail", "idle", 1, fp1, "", "sig2")
    assert k1 != k2
    assert k1 != k3


def test_should_skip_triage_reasons() -> None:
    live = _target(status=AgentStatus(state="idle"))
    assert should_skip_triage(
        _target(state="finished"),
        paused=False,
        excluded=False,
        breaker_tripped=False,
        in_cooldown=False,
        prev_handled_key=None,
        new_handled_key="k",
    ) == (True, "finished")
    assert should_skip_triage(
        live,
        paused=True,
        excluded=False,
        breaker_tripped=False,
        in_cooldown=False,
        prev_handled_key=None,
        new_handled_key="k",
    ) == (True, "paused")
    assert should_skip_triage(
        _target(status=AgentStatus(state="working")),
        paused=False,
        excluded=False,
        breaker_tripped=False,
        in_cooldown=False,
        prev_handled_key=None,
        new_handled_key="k",
    ) == (True, "working")
    assert should_skip_triage(
        live,
        paused=False,
        excluded=False,
        breaker_tripped=False,
        in_cooldown=False,
        prev_handled_key="same",
        new_handled_key="same",
    ) == (True, "unchanged")
    assert should_skip_triage(
        live,
        paused=False,
        excluded=False,
        breaker_tripped=False,
        in_cooldown=False,
        prev_handled_key="old",
        new_handled_key="new",
    ) == (False, "")


def test_check_prompt_and_response_parser() -> None:
    prompt = build_check_prompt([{"terminal_key": "c:t1"}], ["Never deploy."], locale="en")
    assert "Never deploy." in prompt
    fenced = (
        "```json\n"
        + json.dumps(
            {
                "overview": "1 item needs review.",
                "items": [
                    {
                        "terminal_key": "c:t1",
                        "kind": "decision",
                        "summary": "Confirm deploy",
                        "recommendation": "Wait",
                    }
                ],
            }
        )
        + "\n```"
    )
    parsed = parse_check_response(fenced)
    assert parsed["overview"] == "1 item needs review."
    assert parsed["items"][0]["verdict"].kind == "decision"


def test_circuit_breaker_and_decision_transitions() -> None:
    b1 = record_auto_outcome(0, False, max_consecutive=2, is_auto_send=True)
    b2 = record_auto_outcome(b1.consecutive, b1.tripped, max_consecutive=2, is_auto_send=True)
    b3 = record_auto_outcome(b2.consecutive, b2.tripped, max_consecutive=2, is_auto_send=False)
    assert (b1.consecutive, b1.tripped) == (1, False)
    assert (b2.consecutive, b2.tripped) == (2, True)
    assert (b3.consecutive, b3.tripped) == (0, False)

    assert transition_decision("open", "resolve") == "resolved"
    assert transition_decision("resolved", "reopen") == "open"
    with pytest.raises(CommanderError) as exc:
        transition_decision("resolved", "dismiss")
    assert exc.value.code == "INVALID_DECISION_TRANSITION"


def test_wait_state_classification_and_resolution() -> None:
    sig_wait = WaitState(kind="ci", label="CI #3", detail="Running tests", signature="ci:1")
    resolved = resolve_wait_state(
        sig_wait,
        None,
        "2026-12-22T01:00:00+00:00",
        None,
        effective_status="done",
    )
    assert resolved == {
        "kind": "ci",
        "label": "CI #3",
        "detail": "Running tests",
        "signature": "ci:1",
        "since": "2026-12-22T01:00:00+00:00",
        "url": "",
    }
    assert (
        resolve_wait_state(
            sig_wait,
            None,
            None,
            None,
            effective_status="working",
        )
        is None
    )

    assert classify_attention_state(
        state="live", effective_status="done", open_decisions=1, wait_state=resolved
    ) == ("needs_decision", 0)
    assert classify_attention_state(
        state="live", effective_status="done", paused=True, pause_reason="escalate"
    ) == ("needs_decision", 0)
    assert classify_attention_state(
        state="live",
        effective_status="done",
        paused=True,
        pause_reason="cubrid:no_tc_pr_manual_merge",
        wait_state=resolved,
    ) == ("needs_decision", 0)
    assert classify_attention_state(
        state="live", effective_status="done", paused=True, pause_reason="core:regex_forbid"
    ) == ("needs_decision", 0)
    assert classify_attention_state(
        state="live", effective_status="working", wait_state=resolved
    ) == ("working", 1)
    assert classify_attention_state(state="live", effective_status="done", wait_state=resolved) == (
        "waiting_external",
        2,
    )
    assert classify_attention_state(
        state="live", effective_status="done", paused=True, pause_reason="manual"
    ) == ("paused", 3)
    assert classify_attention_state(
        state="live", effective_status="done", paused=True, pause_reason="manual: note"
    ) == ("paused", 3)
    assert classify_attention_state(
        state="live", effective_status="done", paused=True, pause_reason="debugging locally"
    ) == ("paused", 3)
    assert classify_attention_state(state="live", effective_status="done") == ("done", 4)
    assert classify_attention_state(state="finished", effective_status="done") == ("finished", 6)


def test_notifications_config_and_active_hours() -> None:
    cfg = parse_config_text(
        """
[core]
event_decide_debounce_seconds = 15

[notifications]
reminder_minutes = [60, 30, 30]
active_hours_start = 10
active_hours_end = 22
"""
    )
    assert cfg.core.event_decide_debounce_seconds == 15
    assert cfg.notifications.reminder_minutes == (30, 60)
    assert cfg.notifications.active_hours_start == 10
    assert cfg.notifications.active_hours_end == 22

    tz = UTC
    assert is_within_active_hours(datetime(2026, 12, 22, 9, 59, tzinfo=tz), 10, 22) is False
    assert is_within_active_hours(datetime(2026, 12, 22, 10, 0, tzinfo=tz), 10, 22) is True
    assert is_within_active_hours(datetime(2026, 12, 22, 21, 59, tzinfo=tz), 10, 22) is True
    assert is_within_active_hours(datetime(2026, 12, 22, 22, 0, tzinfo=tz), 10, 22) is False
    assert is_within_active_hours(datetime(2026, 12, 22, 3, 0, tzinfo=tz), 0, 24) is True
    assert is_within_active_hours(datetime(2026, 12, 22, 23, 0, tzinfo=tz), 22, 6) is True
    assert is_within_active_hours(datetime(2026, 12, 22, 12, 0, tzinfo=tz), 22, 6) is False


def test_keys_domain_normalization_and_preconditions() -> None:
    assert normalize_key_sequence([" down ", "submit", "Submit", "ctrl+c", "Enter"]) == [
        "down",
        "enter",
        "enter",
        "ctrl+c",
        "Enter",
    ]
    for bad in ([], ["a"] * 21, [123], [""], ["   "], ["x" * 33], ["bad key"], "enter"):
        with pytest.raises(CommanderError) as exc_info:
            normalize_key_sequence(bad)
        assert exc_info.value.code == "INVALID_KEYS"

    assert normalize_key_delay_ms(None) == 0
    assert normalize_key_delay_ms(0) == 0
    assert normalize_key_delay_ms(5000) == 5000
    for bad_delay in (True, False, -1, 5001, "100", 1.5):
        with pytest.raises(CommanderError) as exc_info:
            normalize_key_delay_ms(bad_delay)
        assert exc_info.value.code == "INVALID_DELAY_MS"

    assert normalize_keys_if_status(None) is None
    assert normalize_keys_if_status("") is None
    assert normalize_keys_if_status("blocked") == "blocked"
    with pytest.raises(CommanderError) as exc_info:
        normalize_keys_if_status("bogus")
    assert exc_info.value.code == "INVALID_STATUS"

    blocked_target = _target(status=AgentStatus(state="blocked"))
    check_keys_preconditions(blocked_target)
    check_keys_preconditions(blocked_target, if_status="blocked")
    with pytest.raises(CommanderError) as exc_mismatch:
        check_keys_preconditions(blocked_target, if_status="idle")
    assert exc_mismatch.value.code == "STATUS_MISMATCH"

    finished_target = _target(state="finished", status=AgentStatus(state="done"))
    with pytest.raises(CommanderError) as exc_fin:
        check_keys_preconditions(finished_target)
    assert exc_fin.value.code == "HC_FINISHED"
