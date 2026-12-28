"""Unit tests for blocked terminal menu detection and dispatch planning."""

from __future__ import annotations

from hc_commander.domain.blocked import (
    detect_blocked_question_menu,
    get_blocked_kind,
    plan_blocked_dispatch,
)
from hc_commander.domain.models import AgentStatus, Target


def _target(
    *,
    address: str = "t8t",
    state: str = "live",
    status_state: str = "blocked",
    status_kind: str | None = "question",
    app: str = "claude-code",
    launcher: str | None = "claude",
) -> Target:
    labels = {"hcc.managed": "1", "hcc.group": "grp"}
    if launcher:
        labels["hcc.launcher"] = launcher
    return Target(
        core_id="c1",
        address=address,
        name=address,
        state=state,
        cwd="/tmp/repo",
        labels=labels,
        status=AgentStatus(state=status_state, kind=status_kind, app=app),
        reported=True,
    )


def test_detect_blocked_question_menu_handles_claude_multiline_single_and_tabbed_menus() -> None:
    single_screen = """
────────────────────────────────────────────────────────────────────
  Ask · 머지 여부

  │ PR #9454는 CI, 승인, 충돌 검사를 모두 통과했습니다.
  ❯ 1. 답변 후 머지 (Recommended)
       지금은 머지하지 않습니다. 코멘트에 답하면 다시 진행합니다.
    2. 지금 머지
       답변 없이 바로 squash 머지하고 정리까지 진행합니다.
    3. Type something else

  ↑/↓ to navigate · enter to select · esc to cancel
[hc] only its screen: it is blocked; history is not scrolled in this state
"""
    menu = detect_blocked_question_menu(single_screen)
    assert menu is not None
    assert menu.option_numbers == (1, 2, 3)
    assert menu.active_number == 1
    assert menu.other_number == 3
    assert menu.multi_question is False

    tabbed_screen = """
────────────────────────────────────────────────────────────────────
  Ask  stale base   승인 코멘트   Submit

  │ PR #9462의 강제 병합 요청이 stale base로 막혀 있습니다.
    1. /run all 한 번 실행 (Recommended)
       최신 develop과 합쳐 다시 빌드·테스트합니다.
  ❯ 2. 실행하지 않고 멈춤
       CI를 실행하지 않고 현재 상태로 둡니다.
    3. Type something else

  ↑/↓ to navigate · ←/→ to switch · enter to select · esc to cancel
"""
    tabbed = detect_blocked_question_menu(tabbed_screen)
    assert tabbed is not None
    assert tabbed.option_numbers == (1, 2, 3)
    assert tabbed.active_number == 2
    assert tabbed.other_number == 3
    assert tabbed.multi_question is True

    assert detect_blocked_question_menu("Please type your reason:\n> ") is None


def test_plan_blocked_dispatch_covers_question_menu_text_and_non_question_dialogs() -> None:
    menu_screen = """
────────────────────────────────────────
  Ask · Choice
  ❯ 1. Recommended option
       Details line 1
    2. Alternative option
       Details line 2
    3. Type something else
  ↑/↓ to navigate · enter to select · esc to cancel
"""
    t_q = _target(status_state="blocked", status_kind="question", app="claude-code")

    # Non-blocked passes straight through.
    t_done = _target(status_state="done", status_kind=None)
    assert plan_blocked_dispatch(t_done, "/merge 1").mode == "send"

    # Question menu + single digit selects relative keystrokes cleanly.
    p1 = plan_blocked_dispatch(t_q, "1", screen_text=menu_screen)
    assert p1.mode == "keys" and p1.keys == ("enter",) and p1.menu_choice == 1

    p2 = plan_blocked_dispatch(t_q, "2", screen_text=menu_screen)
    assert p2.mode == "keys" and p2.keys == ("down", "enter") and p2.menu_choice == 2

    # Cursor on option 2 -> selecting 1 moves up.
    menu_cur2 = menu_screen.replace("❯ 1.", "  1.").replace("  2.", "❯ 2.")
    p1_up = plan_blocked_dispatch(t_q, "1", screen_text=menu_cur2)
    assert p1_up.mode == "keys" and p1_up.keys == ("up", "enter")

    # Out-of-range digit rejects cleanly.
    p_bad_num = plan_blocked_dispatch(t_q, "9", screen_text=menu_screen)
    assert p_bad_num.mode == "reject" and p_bad_num.error_code == "INVALID_MENU_CHOICE"

    # Claude question without parsed menu falls back to direct key press for single digit.
    p_fallback_digit = plan_blocked_dispatch(t_q, "1", screen_text="Waiting for answer")
    assert p_fallback_digit.mode == "keys" and p_fallback_digit.keys == ("1",)

    # Unforced slash command or free-text on an interactive menu fails closed with guidance.
    p_slash = plan_blocked_dispatch(t_q, "/cubrid-pr-merge 9462", screen_text=menu_screen)
    assert p_slash.mode == "reject"
    assert p_slash.error_code == "HC_BLOCKED_QUESTION_MENU"
    assert "/cubrid-pr-merge" in p_slash.reason
    assert "force=true" in p_slash.fix

    p_prose = plan_blocked_dispatch(t_q, "please merge now", screen_text=menu_screen)
    assert p_prose.mode == "reject"
    assert p_prose.error_code == "HC_BLOCKED_QUESTION_MENU"
    assert "1, 2, 3" in p_prose.fix

    # Explicit force=True pastes text when requested.
    p_forced = plan_blocked_dispatch(t_q, "please merge now", force=True, screen_text=menu_screen)
    assert p_forced.mode == "send" and p_forced.force is True

    # Non-Claude generic blocked (question) prompt without menu accepts plain text with force=True,
    # while still rejecting unforced slash commands.
    t_generic_q = _target(
        status_state="blocked", status_kind="question", app="custom", launcher=None
    )
    p_gen_text = plan_blocked_dispatch(t_generic_q, "yes proceed", screen_text="Reason?")
    assert p_gen_text.mode == "send" and p_gen_text.force is True
    p_gen_slash = plan_blocked_dispatch(t_generic_q, "/ship", screen_text="Reason?")
    assert p_gen_slash.mode == "reject" and p_gen_slash.error_code == "HC_BLOCKED_QUESTION_MENU"

    # Non-question blocked dialogs (permission, auth, unspecified) fail closed unless force=True.
    for kind in ("permission", "auth", None, ""):
        t_perm = _target(status_state="blocked", status_kind=kind)
        assert get_blocked_kind(t_perm) == (kind or "")
        p_reject = plan_blocked_dispatch(t_perm, "1", force=False)
        assert p_reject.mode == "reject" and p_reject.error_code == "HC_BLOCKED"
        p_allow = plan_blocked_dispatch(t_perm, "1", force=True)
        assert p_allow.mode == "send" and p_allow.force is True
