"""Pure domain models, screen parser, and prompt detector for web screen rendering."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from typing import Literal

from hc_commander.domain.models import to_jsonable

__all__ = [
    "RenderPart",
    "RenderTurn",
    "PromptOption",
    "DetectedPrompt",
    "ScreenView",
    "compute_view_revision",
    "with_revision",
    "normalize_agent_flavor",
    "strip_ansi",
    "parse_screen_to_turns",
    "detect_screen_prompt",
]

PartKind = Literal["markdown", "thinking", "tool", "code", "diff", "status", "raw"]
TurnRole = Literal["user", "assistant", "system", "terminal"]
PromptKind = Literal["approval", "choice", "confirm"]
PromptAction = Literal["keys", "send"]
OptionStyle = Literal["primary", "default", "danger"]
ViewSource = Literal["transcript", "screen", "raw"]

_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")

_RULE_LINE_RE = re.compile(r"^\s*[─━═\-]{6,}\s*$")
_BOX_BORDER_RE = re.compile(r"^\s*[╭╰┌└│├┤╮╯┐┘].*[╮╯┐┘│]?$")
_ASCII_LOGO_RE = re.compile(r"^[\s▄▀█▌▐░▒▓]+$")

_AGY_USER_RE = re.compile(r"^>\s?(.*)$")
_AGY_THOUGHT_RE = re.compile(r"^○\s+Thought\b(.*)$")
_AGY_TOOL_RE = re.compile(
    r"^●\s+(Explored|Ran|Used|Edited|Read|Searched|Wrote|Listed|Created|Deleted|Checked|Called|Fetched)\b(.*)$"
)
_AGY_MORE_ACTIONS_RE = re.compile(r"^…\s+\d+\s+more\s+actions?\b.*$")

_CLAUDE_USER_RE = re.compile(r"^❯\s?(.*)$")
_CLAUDE_BULLET_RE = re.compile(r"^●\s+(.*)$")
_CLAUDE_WORKED_RE = re.compile(r"^[✻✳✶✢·]\s+((?:Worked|Crunched|Brewed|Cooked|Baked|Thought)\b.*)$")
_CLAUDE_INDENT_TOOL_RE = re.compile(
    r"^\s{2,}(Read|Ran|Edited|Wrote|Pushed|Searched|Fetched|Listed|Created|Deleted|Updated|Checked)\s+.+$"
)

_CODEX_USER_RE = re.compile(r"^[›>]\s?(.*)$")
_CODEX_BULLET_RE = re.compile(r"^•\s+(.*)$")

_SHELL_PROMPT_RE = re.compile(r"^(?:[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+:[^\s$#]*\s*)?[$#%]\s+(.+)$")

_CHROME_LINE_RE = re.compile(
    r"^(?:"
    r"\[[^\]]*\]\s*│"
    r"|⏵"
    r"|⣾"
    r"|█"
    r"|Context\s"
    r"|Usage\s"
    r"|[·•]\s*\d+\s*shell"
    r"|\?\s+for\s+shortcuts"
    r"|Esc\s+to\s+(?:interrupt|cancel)"
    r"|ctrl\+o\s+to\s+expand"
    r"|shift\+tab\s+to\s+"
    r"|Press\s+Ctrl\+C"
    r"|[↑↓←→/]+\s+to\s+navigate\b"
    r")"
)

_NUMBERED_OPT_RE = re.compile(r"^\s*(?:([❯›>])\s*)?(\d+)\.\s+(.+?)\s*$")
_YN_BRACKET_RE = re.compile(r"(\[[yYnN]/[yYnN]\]|\([yYnN]/[yYnN]\))")
_APPROVAL_QUESTION_RE = re.compile(
    r"(?:Do you want to proceed|Allow\b.*\?|Approve\b.*\?|Continue\?\s*\[|Confirm\?)",
    re.IGNORECASE,
)
_PRESS_ENTER_RE = re.compile(r"\b(?:press|hit)\s+(?:enter|return)\s+to\s+continue\b", re.IGNORECASE)
_IDLE_TAIL_RE = re.compile(r"^\s*(?:[❯›>$%#]|>)\s*$")


@dataclass(frozen=True)
class RenderPart:
    """Single structured block inside a conversation or terminal turn."""

    kind: PartKind
    id: str = ""
    text: str = ""
    language: str = ""
    name: str = ""
    summary: str = ""
    input_text: str = ""
    output_text: str = ""
    diff: str = ""
    error: bool = False
    state: str = ""


@dataclass(frozen=True)
class RenderTurn:
    """Single conversational or command turn."""

    id: str
    role: TurnRole
    ts: str | None = None
    model: str | None = None
    parts: tuple[RenderPart, ...] = ()


@dataclass(frozen=True)
class PromptOption:
    """Clickable option mapped to an authenticated terminal input action."""

    label: str
    action: PromptAction
    keys: tuple[str, ...] = ()
    text: str = ""
    style: OptionStyle = "default"


@dataclass(frozen=True)
class DetectedPrompt:
    """Interactive prompt detected at the bottom of a terminal screen."""

    kind: PromptKind
    title: str
    detail: str = ""
    options: tuple[PromptOption, ...] = ()
    fingerprint: str = ""


@dataclass(frozen=True)
class ScreenView:
    """Normalized browser-renderable representation of a terminal screen or transcript."""

    source: ViewSource
    agent: str = ""
    turns: tuple[RenderTurn, ...] = ()
    prompt: DetectedPrompt | None = None
    chrome: tuple[str, ...] = ()
    fallback_reason: str | None = None
    truncated: bool = False
    total_turns: int = 0
    model: str | None = None
    revision: str = ""


def strip_ansi(text: str) -> str:
    """Remove ANSI OSC/CSI/ESC escape sequences and normalize CRLF."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _ANSI_OSC_RE.sub("", cleaned)
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _ANSI_ESC_RE.sub("", cleaned)
    return cleaned


def normalize_agent_flavor(app: str, text: str = "") -> str:
    """Normalize app metadata or screen heuristics to a short agent identifier."""
    lowered = app.strip().lower()
    if lowered in {"antigravity", "agy"}:
        return "agy"
    if lowered in {"claude-code", "claude"}:
        return "claude"
    if lowered in {"codex", "openai-codex"}:
        return "codex"
    if lowered:
        return lowered
    if "Antigravity CLI" in text or _AGY_THOUGHT_RE.search(text):
        return "agy"
    if "Claude Code" in text or "❯" in text or _CLAUDE_WORKED_RE.search(text):
        return "claude"
    if "OpenAI Codex" in text or "› " in text:
        return "codex"
    return ""


def compute_view_revision(view: ScreenView) -> str:
    """Compute a stable 16-hex digest over the view content excluding revision itself."""
    payload = {
        "source": view.source,
        "agent": view.agent,
        "turns": to_jsonable(view.turns),
        "prompt": to_jsonable(view.prompt),
        "chrome": list(view.chrome),
        "fallback_reason": view.fallback_reason,
        "truncated": view.truncated,
        "total_turns": view.total_turns,
        "model": view.model,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def with_revision(view: ScreenView) -> ScreenView:
    """Return a copy of ScreenView with normalized part IDs and computed revision."""
    normalized_turns: list[RenderTurn] = []
    for t_idx, turn in enumerate(view.turns):
        turn_id = turn.id or f"turn-{t_idx}"
        parts: list[RenderPart] = []
        for p_idx, part in enumerate(turn.parts):
            part_id = part.id or f"{turn_id}-part-{p_idx}"
            parts.append(replace(part, id=part_id) if part.id != part_id else part)
        normalized_turns.append(replace(turn, id=turn_id, parts=tuple(parts)))
    updated = replace(
        view,
        turns=tuple(normalized_turns),
        total_turns=view.total_turns or len(normalized_turns),
    )
    return replace(updated, revision=compute_view_revision(updated))


def _is_banner_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    if _ASCII_LOGO_RE.match(stripped):
        return True
    if "Antigravity CLI" in stripped or "Claude Code" in stripped:
        return True
    if stripped.startswith(("kim", "Orchestrator", "~/")) and (
        "(" in stripped or "Antigravity" in stripped
    ):
        return True
    return False


def _is_chrome_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    if _CHROME_LINE_RE.match(stripped):
        return True
    if stripped.startswith("───") or _RULE_LINE_RE.match(stripped):
        return False
    return False


def _join_wrapped_prose(lines: list[str], *, strip_indent: int = 0) -> str:
    """Clean uniform indentation while preserving markdown lists, headings, and code."""
    cleaned: list[str] = []
    for line in lines:
        if (
            strip_indent > 0
            and len(line) >= strip_indent
            and line[:strip_indent] == " " * strip_indent
        ):
            cleaned.append(line[strip_indent:])
        else:
            cleaned.append(line.rstrip())
    return "\n".join(cleaned).strip()


def _split_diff_and_prose(lines: list[str], *, strip_indent: int = 0) -> list[RenderPart]:
    """Split text lines into markdown and unified diff RenderParts."""
    parts: list[RenderPart] = []
    prose_buf: list[str] = []
    diff_buf: list[str] = []
    in_diff = False

    def flush_prose() -> None:
        text = _join_wrapped_prose(prose_buf, strip_indent=strip_indent)
        prose_buf.clear()
        if text:
            parts.append(RenderPart(kind="markdown", text=text))

    def flush_diff() -> None:
        diff_text = "\n".join(diff_buf).strip("\n")
        diff_buf.clear()
        if diff_text:
            parts.append(RenderPart(kind="diff", diff=diff_text))

    for raw in lines:
        line = (
            raw[strip_indent:] if (strip_indent > 0 and raw.startswith(" " * strip_indent)) else raw
        )
        stripped = line.strip()
        if stripped.startswith("diff --git ") or (
            not in_diff and line.startswith("--- ") and len(lines) > 1
        ):
            flush_prose()
            in_diff = True
            diff_buf.append(line.rstrip())
            continue
        if in_diff:
            if (
                line.startswith(
                    ("+++ ", "--- ", "@@ ", "+", "-", " ", "index ", "new file", "deleted file")
                )
                or stripped == ""
            ):
                diff_buf.append(line.rstrip())
                continue
            flush_diff()
            in_diff = False
        prose_buf.append(raw)

    if in_diff:
        flush_diff()
    flush_prose()
    return parts


def _parse_agy_screen(lines: list[str], chrome: list[str]) -> list[RenderTurn]:
    turns: list[RenderTurn] = []
    current_parts: list[RenderPart] = []
    prose_buf: list[str] = []

    def flush_prose() -> None:
        if prose_buf:
            current_parts.extend(_split_diff_and_prose(prose_buf, strip_indent=2))
            prose_buf.clear()

    def flush_assistant() -> None:
        flush_prose()
        if current_parts:
            turns.append(
                RenderTurn(id=f"turn-{len(turns)}", role="assistant", parts=tuple(current_parts))
            )
            current_parts.clear()

    idx = 0
    # Capture top ASCII logo / Antigravity CLI header block before the first rule/prompt.
    if any(_is_banner_line(line) for line in lines[:10]):
        while idx < len(lines) and idx < 12:
            stripped = lines[idx].strip()
            if _RULE_LINE_RE.match(stripped) or _AGY_USER_RE.match(lines[idx]):
                break
            if stripped:
                chrome.append(stripped)
            idx += 1

    while idx < len(lines):
        raw = lines[idx]
        stripped = raw.strip()

        if _RULE_LINE_RE.match(stripped):
            idx += 1
            continue
        if _is_chrome_line(raw):
            chrome.append(stripped)
            idx += 1
            continue

        m_user = _AGY_USER_RE.match(raw)
        if m_user:
            flush_assistant()
            user_lines = [m_user.group(1)]
            idx += 1
            while idx < len(lines):
                nxt = lines[idx]
                nxt_stripped = nxt.strip()
                if not nxt_stripped:
                    break
                if (
                    _RULE_LINE_RE.match(nxt_stripped)
                    or _AGY_USER_RE.match(nxt)
                    or _AGY_THOUGHT_RE.match(nxt_stripped)
                    or _AGY_TOOL_RE.match(nxt_stripped)
                ):
                    break
                if nxt.startswith("  "):
                    user_lines.append(nxt[2:].rstrip())
                    idx += 1
                else:
                    break
            user_text = "\n".join(line for line in user_lines if line is not None).strip()
            if user_text:
                turns.append(
                    RenderTurn(
                        id=f"turn-{len(turns)}",
                        role="user",
                        parts=(RenderPart(kind="markdown", text=user_text),),
                    )
                )
            continue

        m_thought = _AGY_THOUGHT_RE.match(stripped)
        if m_thought:
            flush_prose()
            summary = f"Thought{m_thought.group(1)}".strip()
            current_parts.append(RenderPart(kind="thinking", summary=summary, text=summary))
            idx += 1
            continue

        m_tool = _AGY_TOOL_RE.match(stripped)
        if m_tool:
            flush_prose()
            verb = m_tool.group(1)
            detail = m_tool.group(2).strip()
            current_parts.append(
                RenderPart(
                    kind="tool",
                    name=verb,
                    summary=f"{verb} {detail}".strip(),
                    state="ok",
                )
            )
            idx += 1
            continue

        if _AGY_MORE_ACTIONS_RE.match(stripped):
            flush_prose()
            current_parts.append(RenderPart(kind="status", text=stripped))
            idx += 1
            continue

        prose_buf.append(raw)
        idx += 1

    flush_assistant()
    return turns


def _parse_claude_screen(lines: list[str], chrome: list[str]) -> list[RenderTurn]:
    turns: list[RenderTurn] = []
    current_parts: list[RenderPart] = []
    prose_buf: list[str] = []

    def flush_prose() -> None:
        if prose_buf:
            current_parts.extend(_split_diff_and_prose(prose_buf, strip_indent=2))
            prose_buf.clear()

    def flush_assistant() -> None:
        flush_prose()
        if current_parts:
            turns.append(
                RenderTurn(id=f"turn-{len(turns)}", role="assistant", parts=tuple(current_parts))
            )
            current_parts.clear()

    idx = 0
    while idx < len(lines) and (not lines[idx].strip() or _BOX_BORDER_RE.match(lines[idx])):
        if lines[idx].strip():
            chrome.append(lines[idx].strip())
        idx += 1

    while idx < len(lines):
        raw = lines[idx]
        stripped = raw.strip()

        if _RULE_LINE_RE.match(stripped):
            idx += 1
            continue
        if _is_chrome_line(raw):
            chrome.append(stripped)
            idx += 1
            continue

        m_user = _CLAUDE_USER_RE.match(stripped)
        if m_user:
            flush_assistant()
            user_lines = [m_user.group(1)]
            idx += 1
            while idx < len(lines):
                nxt = lines[idx]
                nxt_stripped = nxt.strip()
                if not nxt_stripped or _RULE_LINE_RE.match(nxt_stripped) or _is_chrome_line(nxt):
                    break
                if _CLAUDE_USER_RE.match(nxt_stripped) or _CLAUDE_BULLET_RE.match(nxt_stripped):
                    break
                user_lines.append(nxt_stripped)
                idx += 1
            user_text = "\n".join(user_lines).strip()
            if user_text:
                turns.append(
                    RenderTurn(
                        id=f"turn-{len(turns)}",
                        role="user",
                        parts=(RenderPart(kind="markdown", text=user_text),),
                    )
                )
            continue

        m_worked = _CLAUDE_WORKED_RE.match(stripped)
        if m_worked:
            flush_prose()
            current_parts.append(RenderPart(kind="status", text=m_worked.group(1).strip()))
            idx += 1
            continue

        m_bullet = _CLAUDE_BULLET_RE.match(stripped)
        if m_bullet:
            body = m_bullet.group(1)
            if body.startswith("Background command "):
                flush_prose()
                is_err = "exit code 1" in body or "failed" in body.lower()
                current_parts.append(
                    RenderPart(
                        kind="tool",
                        name="Background",
                        summary=body,
                        error=is_err,
                        state="error" if is_err else "ok",
                    )
                )
            else:
                prose_buf.append(f"  {body}")
            idx += 1
            continue

        m_indent_tool = _CLAUDE_INDENT_TOOL_RE.match(raw)
        if m_indent_tool:
            flush_prose()
            current_parts.append(
                RenderPart(
                    kind="tool",
                    name=m_indent_tool.group(1),
                    summary=stripped,
                    state="ok",
                )
            )
            idx += 1
            continue

        prose_buf.append(raw)
        idx += 1

    flush_assistant()
    return turns


def _parse_codex_screen(lines: list[str], chrome: list[str]) -> list[RenderTurn]:
    turns: list[RenderTurn] = []
    current_parts: list[RenderPart] = []
    prose_buf: list[str] = []

    def flush_prose() -> None:
        if prose_buf:
            current_parts.extend(_split_diff_and_prose(prose_buf, strip_indent=2))
            prose_buf.clear()

    def flush_assistant() -> None:
        flush_prose()
        if current_parts:
            turns.append(
                RenderTurn(id=f"turn-{len(turns)}", role="assistant", parts=tuple(current_parts))
            )
            current_parts.clear()

    for raw in lines:
        stripped = raw.strip()
        if _RULE_LINE_RE.match(stripped):
            continue
        if _is_chrome_line(raw):
            chrome.append(stripped)
            continue
        m_user = _CODEX_USER_RE.match(raw)
        if m_user:
            flush_assistant()
            text = m_user.group(1).strip()
            if text:
                turns.append(
                    RenderTurn(
                        id=f"turn-{len(turns)}",
                        role="user",
                        parts=(RenderPart(kind="markdown", text=text),),
                    )
                )
            continue
        m_bullet = _CODEX_BULLET_RE.match(stripped)
        if m_bullet:
            body = m_bullet.group(1)
            if body.startswith(("Ran ", "Edited ", "Read ", "Explored ")):
                flush_prose()
                current_parts.append(
                    RenderPart(
                        kind="tool",
                        name=body.split(" ", 1)[0],
                        summary=body,
                        state="ok",
                    )
                )
            else:
                prose_buf.append(f"  {body}")
            continue
        prose_buf.append(raw)

    flush_assistant()
    return turns


def _parse_generic_screen(lines: list[str]) -> list[RenderTurn]:
    turns: list[RenderTurn] = []
    out_buf: list[str] = []

    def flush_output() -> None:
        nonlocal out_buf
        text = "\n".join(out_buf).strip("\n")
        out_buf = []
        if not text:
            return
        if "diff --git " in text or ("\n--- " in f"\n{text}" and "\n@@ " in f"\n{text}"):
            parts = _split_diff_and_prose(text.splitlines())
            mapped = [
                p if p.kind == "diff" else RenderPart(kind="code", text=p.text) for p in parts
            ]
            turns.append(RenderTurn(id=f"turn-{len(turns)}", role="terminal", parts=tuple(mapped)))
        else:
            turns.append(
                RenderTurn(
                    id=f"turn-{len(turns)}",
                    role="terminal",
                    parts=(RenderPart(kind="code", text=text),),
                )
            )

    for raw in lines:
        m_cmd = _SHELL_PROMPT_RE.match(raw)
        if m_cmd:
            flush_output()
            turns.append(
                RenderTurn(
                    id=f"turn-{len(turns)}",
                    role="user",
                    parts=(RenderPart(kind="code", language="bash", text=raw.strip()),),
                )
            )
            continue
        out_buf.append(raw.rstrip())

    flush_output()
    return turns


def parse_screen_to_turns(
    text: str,
    *,
    app: str = "",
    cols: int = 0,
    fallback_reason: str | None = None,
) -> ScreenView:
    """Parse plain-text terminal screen + history into a structured ScreenView."""
    del cols  # reserved for future line-unwrapping heuristics
    cleaned = strip_ansi(text)
    lines = cleaned.splitlines()
    agent = normalize_agent_flavor(app, cleaned)
    chrome: list[str] = []

    if agent == "agy":
        turns = _parse_agy_screen(lines, chrome)
    elif agent == "claude":
        turns = _parse_claude_screen(lines, chrome)
    elif agent == "codex":
        turns = _parse_codex_screen(lines, chrome)
    else:
        turns = _parse_generic_screen(lines)

    prompt = detect_screen_prompt(cleaned, app=agent)
    return with_revision(
        ScreenView(
            source="screen",
            agent=agent,
            turns=tuple(turns),
            prompt=prompt,
            chrome=tuple(dict.fromkeys(c for c in chrome if c)),
            fallback_reason=fallback_reason,
            truncated=False,
            total_turns=len(turns),
        )
    )


def _prompt_fingerprint(kind: str, title: str, options: tuple[PromptOption, ...]) -> str:
    raw = json.dumps(
        {
            "kind": kind,
            "title": title,
            "options": [to_jsonable(o) for o in options],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def detect_screen_prompt(text: str, *, app: str = "") -> DetectedPrompt | None:
    """Conservatively detect an active approval or choice prompt in the bottom tail."""
    del app
    cleaned = strip_ansi(text)
    raw_lines = [line.rstrip() for line in cleaned.splitlines()]
    # Keep at most the last 30 non-empty lines so scrollback cannot trigger false positives.
    non_empty_indices = [i for i, line in enumerate(raw_lines) if line.strip()]
    if not non_empty_indices:
        return None
    tail_start = non_empty_indices[-min(len(non_empty_indices), 30)]
    tail = raw_lines[tail_start:]

    # Trim trailing TUI footer chrome lines from consideration.
    while tail and (
        not tail[-1].strip() or _is_chrome_line(tail[-1]) or _RULE_LINE_RE.match(tail[-1])
    ):
        tail.pop()
    if not tail:
        return None

    # If the very last visible line is an empty idle prompt, there is no active prompt.
    if _IDLE_TAIL_RE.match(tail[-1]):
        return None

    # Focus on lines after the last rule inside the tail if present.
    last_rule = -1
    for i, line in enumerate(tail):
        if _RULE_LINE_RE.match(line):
            last_rule = i
    region = tail[last_rule + 1 :] if last_rule >= 0 and last_rule < len(tail) - 1 else tail
    region = [line for line in region if line.strip()]
    if not region:
        return None

    # Pattern A: Numbered choice menu with a cursor marker on one option (e.g., ❯ 1. Yes).
    opt_runs: list[tuple[int, str, int, str]] = []  # (idx, cursor, num, label)
    for idx, line in enumerate(region):
        m = _NUMBERED_OPT_RE.match(line)
        if m:
            opt_runs.append((idx, m.group(1) or "", int(m.group(2)), m.group(3).strip()))

    if len(opt_runs) >= 2:
        # Take the last contiguous block of numbered items.
        block: list[tuple[int, str, int, str]] = [opt_runs[-1]]
        for item in reversed(opt_runs[:-1]):
            if block[0][0] - item[0] <= 6 and item[2] == block[0][2] - 1:
                block.insert(0, item)
            else:
                break
        active_positions = [pos for pos, (_, cur, _, _) in enumerate(block) if cur]
        if len(block) >= 2 and len(active_positions) == 1 and block[-1][0] >= len(region) - 10:
            active_pos = active_positions[0]
            first_opt_idx = block[0][0]
            header_lines = region[max(0, first_opt_idx - 4) : first_opt_idx]
            title = header_lines[-1].strip() if header_lines else "Select an option"
            detail = "\n".join(line.strip() for line in header_lines[:-1])
            options: list[PromptOption] = []
            for pos, (_, _cur, num, label) in enumerate(block):
                delta = pos - active_pos
                if delta == 0:
                    keys: tuple[str, ...] = ("enter",)
                elif delta > 0:
                    keys = tuple(["down"] * delta + ["enter"])
                else:
                    keys = tuple(["up"] * (-delta) + ["enter"])
                lower = label.lower()
                style: OptionStyle = (
                    "danger"
                    if lower.startswith(("no", "cancel", "reject", "deny", "abort"))
                    else ("primary" if pos == 0 else "default")
                )
                options.append(
                    PromptOption(
                        label=f"{num}. {label}",
                        action="keys",
                        keys=keys,
                        style=style,
                    )
                )
            opts_tuple = tuple(options)
            return DetectedPrompt(
                kind="choice",
                title=title,
                detail=detail,
                options=opts_tuple,
                fingerprint=_prompt_fingerprint("choice", title, opts_tuple),
            )

    # Pattern B: Explicit Yes/No or approval prompt in the last 3 lines.
    last_lines = region[-3:]
    joined_tail = " ".join(line.strip() for line in last_lines)
    last_line = region[-1].strip()
    if _YN_BRACKET_RE.search(last_line) or (
        _APPROVAL_QUESTION_RE.search(joined_tail) and last_line.endswith("?")
    ):
        title = last_line
        detail = "\n".join(line.strip() for line in region[-4:-1])
        opts_tuple = (
            PromptOption(label="Yes", action="send", text="y", style="primary"),
            PromptOption(label="No", action="send", text="n", style="danger"),
        )
        return DetectedPrompt(
            kind="approval",
            title=title,
            detail=detail,
            options=opts_tuple,
            fingerprint=_prompt_fingerprint("approval", title, opts_tuple),
        )

    # Pattern C: Press Enter to continue.
    if _PRESS_ENTER_RE.search(last_line):
        opts_tuple = (
            PromptOption(label="Continue", action="keys", keys=("enter",), style="primary"),
        )
        return DetectedPrompt(
            kind="confirm",
            title=last_line,
            options=opts_tuple,
            fingerprint=_prompt_fingerprint("confirm", last_line, opts_tuple),
        )

    return None
