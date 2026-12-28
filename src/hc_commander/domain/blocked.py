"""Pure domain logic for blocked terminal menu detection and safe dispatch planning."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from hc_commander.domain.models import Target
from hc_commander.domain.screen_blocks import strip_ansi

__all__ = [
    "BlockedQuestionMenu",
    "BlockedDispatchPlan",
    "get_blocked_kind",
    "detect_blocked_question_menu",
    "plan_blocked_dispatch",
]

_RULE_LINE_RE = re.compile(r"^\s*[─━═\-]{6,}\s*$")
_HC_FOOTER_RE = re.compile(r"^\s*\[hc\]\s+")
_NAV_FOOTER_RE = re.compile(
    r"(?:\bto navigate\b|\benter to select\b|\besc to cancel\b|\bto switch\b)",
    re.IGNORECASE,
)
_MULTI_QUESTION_RE = re.compile(r"(?:←/→|\bto switch\b)", re.IGNORECASE)
_NUMBERED_OPT_RE = re.compile(r"^\s*(?:([❯›▸>])\s*)?(\d+)\.\s+(.+?)\s*$")
_OTHER_LABEL_RE = re.compile(r"^(?:type something else|other)\b", re.IGNORECASE)


@dataclass(frozen=True)
class BlockedQuestionMenu:
    """Detected interactive numbered menu on a blocked (question) terminal."""

    option_numbers: tuple[int, ...]
    option_labels: tuple[str, ...]
    active_number: int | None
    other_number: int | None
    multi_question: bool = False


@dataclass(frozen=True)
class BlockedDispatchPlan:
    """Deterministic dispatch plan for sending input to a terminal."""

    mode: Literal["send", "keys", "reject"]
    text: str = ""
    force: bool = False
    keys: tuple[str, ...] = ()
    reason: str = ""
    error_code: str = ""
    fix: str = ""
    menu_choice: int | None = None


def get_blocked_kind(target: Target) -> str:
    """Return normalized status.kind (e.g. 'question', 'permission', 'auth') or ''."""
    if target.status is None or not target.status.kind:
        return ""
    return target.status.kind.strip().lower()


def detect_blocked_question_menu(screen_text: str) -> BlockedQuestionMenu | None:
    """Parse an active numbered question menu (such as Claude AskUserQuestion) from screen text."""
    if not screen_text:
        return None
    cleaned = strip_ansi(screen_text)
    lines = [
        line.rstrip()
        for line in cleaned.splitlines()
        if line.strip() and not _HC_FOOTER_RE.match(line)
    ]
    if not lines:
        return None

    tail = lines[-40:]
    last_rule = -1
    for idx, line in enumerate(tail):
        if _RULE_LINE_RE.match(line):
            last_rule = idx
    region = tail[last_rule + 1 :] if 0 <= last_rule < len(tail) - 1 else tail
    if not region:
        return None

    has_nav_footer = False
    multi_question = False
    while region and _NAV_FOOTER_RE.search(region[-1]):
        footer_line = region.pop()
        has_nav_footer = True
        if _MULTI_QUESTION_RE.search(footer_line):
            multi_question = True
    if not has_nav_footer:
        for line in region[-3:]:
            if _NAV_FOOTER_RE.search(line):
                has_nav_footer = True
                if _MULTI_QUESTION_RE.search(line):
                    multi_question = True
                break

    if not region:
        return None

    opt_runs: list[tuple[int, str, int, str]] = []
    for idx, line in enumerate(region):
        m = _NUMBERED_OPT_RE.match(line)
        if m:
            opt_runs.append((idx, m.group(1) or "", int(m.group(2)), m.group(3).strip()))

    if len(opt_runs) < 2:
        return None

    block: list[tuple[int, str, int, str]] = [opt_runs[-1]]
    for item in reversed(opt_runs[:-1]):
        if block[0][0] - item[0] <= 6 and item[2] == block[0][2] - 1:
            block.insert(0, item)
        else:
            break

    if len(block) < 2 or block[0][2] != 1:
        return None
    if block[-1][0] < len(region) - 10:
        return None

    active_positions = [pos for pos, (_, cur, _, _) in enumerate(block) if cur]
    if len(active_positions) != 1 and not has_nav_footer:
        return None

    active_number = block[active_positions[0]][2] if len(active_positions) == 1 else None
    other_number: int | None = None
    for _, _, num, label in block:
        if _OTHER_LABEL_RE.search(label):
            other_number = num
            break

    return BlockedQuestionMenu(
        option_numbers=tuple(num for _, _, num, _ in block),
        option_labels=tuple(label for _, _, _, label in block),
        active_number=active_number,
        other_number=other_number,
        multi_question=multi_question,
    )


def plan_blocked_dispatch(
    target: Target,
    text: str,
    *,
    force: bool = False,
    screen_text: str = "",
) -> BlockedDispatchPlan:
    """Choose safe dispatch mode (send, keys, or fail-closed reject) for a target."""
    if target.effective_status != "blocked":
        return BlockedDispatchPlan(mode="send", text=text, force=force)

    blocked_kind = get_blocked_kind(target)
    runtime_app = ((target.status.app if target.status else "") or target.launcher or "").strip()
    runtime_app = runtime_app.lower()

    if blocked_kind != "question":
        kind_label = blocked_kind or "waiting"
        if force:
            return BlockedDispatchPlan(
                mode="send",
                text=text,
                force=True,
                reason=f"forced send to blocked ({kind_label}) terminal",
            )
        return BlockedDispatchPlan(
            mode="reject",
            error_code="HC_BLOCKED",
            reason=f"{target.address} is blocked ({kind_label})",
            fix=(
                f"Inspect {target.address} (`hcc read {target.address}`), respond using "
                "terminal keys or attach, or retry with --force / force=true to "
                "intentionally paste text into the dialog."
            ),
        )

    cleaned = text.strip()
    menu = detect_blocked_question_menu(screen_text) if screen_text else None
    is_claude_tui = runtime_app in ("claude-code", "claude")
    is_single_digit = len(cleaned) == 1 and cleaned in "123456789"

    if is_single_digit:
        choice_num = int(cleaned)
        if menu is not None:
            if choice_num not in menu.option_numbers:
                valid = ", ".join(str(n) for n in menu.option_numbers)
                return BlockedDispatchPlan(
                    mode="reject",
                    error_code="INVALID_MENU_CHOICE",
                    reason=(
                        f"option {choice_num} is not in the active question menu on "
                        f"{target.address} (valid: {valid})"
                    ),
                    fix=(
                        "Reply with one of the displayed option numbers or open the "
                        "terminal to answer directly."
                    ),
                )
            if menu.active_number is not None:
                delta = menu.option_numbers.index(choice_num) - menu.option_numbers.index(
                    menu.active_number
                )
                if delta == 0:
                    keys: tuple[str, ...] = ("enter",)
                elif delta > 0:
                    keys = tuple(["down"] * delta + ["enter"])
                else:
                    keys = tuple(["up"] * (-delta) + ["enter"])
                return BlockedDispatchPlan(
                    mode="keys",
                    keys=keys,
                    menu_choice=choice_num,
                    reason=f"select option {choice_num} in blocked (question) menu",
                )
            return BlockedDispatchPlan(
                mode="keys",
                keys=(cleaned,),
                menu_choice=choice_num,
                reason=f"press option key {choice_num} in blocked (question) menu",
            )

        if is_claude_tui:
            return BlockedDispatchPlan(
                mode="keys",
                keys=(cleaned,),
                menu_choice=choice_num,
                reason=f"press option key {choice_num} on claude-code blocked (question) dialog",
            )

        return BlockedDispatchPlan(
            mode="send",
            text=text,
            force=True,
            menu_choice=choice_num,
            reason=f"answer blocked (question) prompt with option {choice_num}",
        )

    if force:
        return BlockedDispatchPlan(
            mode="send",
            text=text,
            force=True,
            reason="forced text send to blocked (question) terminal",
        )

    if menu is not None or is_claude_tui:
        if cleaned.startswith("/"):
            cmd_tok = cleaned.split()[0]
            return BlockedDispatchPlan(
                mode="reject",
                error_code="HC_BLOCKED_QUESTION_MENU",
                reason=(
                    f"{target.address} is blocked (question) on an interactive menu; "
                    f"slash command '{cmd_tok}' cannot run until the question dialog is "
                    "answered or dismissed"
                ),
                fix=(
                    "Answer with an option number (e.g. 1, 2), press Esc in the terminal "
                    "to cancel the menu, or retry with force=true to intentionally paste text."
                ),
            )
        opts_hint = ", ".join(str(n) for n in menu.option_numbers) if menu else "1, 2"
        return BlockedDispatchPlan(
            mode="reject",
            error_code="HC_BLOCKED_QUESTION_MENU",
            reason=(
                f"{target.address} is blocked (question) on an interactive menu; "
                "free-text cannot be pasted without force"
            ),
            fix=(
                f"Reply with an option number ({opts_hint}), open the terminal to use "
                "'Type something else' or keys, or retry with force=true to force-paste text."
            ),
        )

    if cleaned.startswith("/"):
        cmd_tok = cleaned.split()[0]
        return BlockedDispatchPlan(
            mode="reject",
            error_code="HC_BLOCKED_QUESTION_MENU",
            reason=(
                f"{target.address} is blocked (question); slash command '{cmd_tok}' "
                "cannot be sent without force while waiting on a question"
            ),
            fix=(
                "Answer the question first, dismiss it with Esc, or retry with --force / "
                "force=true."
            ),
        )

    return BlockedDispatchPlan(
        mode="send",
        text=text,
        force=True,
        reason="answer non-menu blocked (question) prompt",
    )
