"""Read-only native transcript resolver and parser for agy, claude, and codex."""

from __future__ import annotations

import difflib
import json
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from hc_commander.domain.models import Target
from hc_commander.domain.screen_blocks import (
    RenderPart,
    RenderTurn,
    ScreenView,
    with_revision,
)

__all__ = [
    "load_terminal_transcript",
    "parse_agy_jsonl",
    "parse_claude_jsonl",
    "parse_codex_jsonl",
    "clear_transcript_cache",
]

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_AGY_META_TAG_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.DOTALL,
)
_CLAUDE_CMD_MSG_RE = re.compile(r"<command-message>(.*?)</command-message>", re.DOTALL)
_CODEX_BOILERPLATE_RE = re.compile(
    r"^(?:# AGENTS\.md instructions|<environment_context>|<permissions\b|<collaboration_mode>)",
    re.IGNORECASE,
)
_AGY_GENERIC_ERROR_RE = re.compile(
    r"^(?:Command exited with code [1-9]\d*|Error:|Traceback \(most recent call last\)"
    r"|Tool execution failed)",
    re.MULTILINE,
)

_MAX_TAIL_BYTES = 4 * 1024 * 1024
_MAX_INPUT_CHARS = 4000
_MAX_OUTPUT_CHARS = 8000
_MAX_DIFF_CHARS = 12000
_CACHE_CAPACITY = 32

_cache_lock = threading.Lock()
_transcript_cache: OrderedDict[tuple[str, int, int, int, int, int], ScreenView] = OrderedDict()


def clear_transcript_cache() -> None:
    """Clear the in-memory parsed transcript cache (used by tests)."""
    with _cache_lock:
        _transcript_cache.clear()


def _cap_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n... ({omitted} chars truncated)"


def _safe_regular_file(path: Path, allowed_roots: Sequence[Path]) -> Path | None:
    """Resolve realpath and verify the file stays inside one of allowed_roots."""
    try:
        resolved = Path(os.path.realpath(path))
        if not resolved.is_file():
            return None
        for root in allowed_roots:
            root_resolved = Path(os.path.realpath(root))
            try:
                resolved.relative_to(root_resolved)
                return resolved
            except ValueError:
                continue
        return None
    except OSError:
        return None


def _read_jsonl_tail(
    path: Path,
    *,
    max_bytes: int = _MAX_TAIL_BYTES,
) -> tuple[list[dict[str, Any]], bool]:
    """Read JSONL records from the tail of a file in read-only mode."""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        truncated = size > max_bytes
        if truncated:
            fh.seek(size - max_bytes)
        else:
            fh.seek(0)
        raw = fh.read()

    if truncated:
        nl = raw.find(b"\n")
        raw = raw[nl + 1 :] if nl >= 0 else b""

    records: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            # An agent may be mid-write on the final line; skip safely.
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records, truncated


def _read_proc_environ(pid: int) -> dict[str, str]:
    env: dict[str, str] = {}
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return env
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        text = entry.decode("utf-8", errors="replace")
        eq = text.find("=")
        if eq > 0:
            key = text[:eq]
            if key not in env:
                env[key] = text[eq + 1 :]
    return env


def _collect_pid_tree(root_pid: int, *, max_depth: int = 2, max_pids: int = 16) -> list[int]:
    pids: list[int] = [root_pid]
    seen = {root_pid}
    frontier = [root_pid]
    for _ in range(max_depth):
        nxt: list[int] = []
        for pid in frontier:
            task_dir = Path(f"/proc/{pid}/task")
            try:
                threads = list(task_dir.iterdir())
            except OSError:
                continue
            for thread in threads:
                try:
                    children_txt = (thread / "children").read_text(encoding="utf-8")
                except OSError:
                    continue
                for tok in children_txt.split():
                    if not tok.isdigit():
                        continue
                    child_pid = int(tok)
                    if child_pid not in seen:
                        seen.add(child_pid)
                        pids.append(child_pid)
                        nxt.append(child_pid)
                        if len(pids) >= max_pids:
                            return pids
        frontier = nxt
        if not frontier:
            break
    return pids


def _iter_proc_fd_targets(pid: int) -> list[str]:
    targets: list[str] = []
    for candidate_pid in _collect_pid_tree(pid):
        fd_dir = Path(f"/proc/{candidate_pid}/fd")
        try:
            entries = list(fd_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                targets.append(os.readlink(entry))
            except OSError:
                continue
    return targets


def _format_tool_input(args: Any) -> str:
    if args is None:
        return ""
    if isinstance(args, str):
        return _cap_text(args.strip(), _MAX_INPUT_CHARS)
    try:
        rendered = json.dumps(args, ensure_ascii=False, indent=2)
    except TypeError:
        rendered = str(args)
    return _cap_text(rendered, _MAX_INPUT_CHARS)


def _summarize_tool(name: str, args: Any) -> str:
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
            if isinstance(parsed, Mapping):
                args = parsed
        except json.JSONDecodeError:
            first = args.strip().splitlines()[0] if args.strip() else ""
            return first[:120]
    if not isinstance(args, Mapping):
        return name

    for key in (
        "CommandLine",
        "command",
        "cmd",
        "Path",
        "file_path",
        "path",
        "Query",
        "query",
        "pattern",
        "url",
        "toolSummary",
        "Description",
        "description",
    ):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            first_line = val.strip().splitlines()[0]
            return first_line[:120]
    for key, val in args.items():
        if isinstance(val, str) and val.strip():
            return f"{key}: {val.strip().splitlines()[0][:100]}"
    return name


def _unified_diff(old: str, new: str, *, path_label: str = "file") -> str:
    if old == new:
        return ""
    diff_lines = list(
        difflib.unified_diff(
            old.splitlines(),
            new.splitlines(),
            fromfile=f"a/{path_label}",
            tofile=f"b/{path_label}",
            lineterm="",
            n=3,
        )
    )
    if not diff_lines:
        return ""
    return _cap_text("\n".join(diff_lines), _MAX_DIFF_CHARS)


def _extract_tool_diff(name: str, args: Any) -> str:
    if isinstance(args, str):
        if name == "apply_patch" or "*** Begin Patch" in args:
            return _cap_text(args.strip(), _MAX_DIFF_CHARS)
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return ""
    if not isinstance(args, Mapping):
        return ""

    path_label = (
        str(args.get("file_path") or args.get("Path") or args.get("path") or "file").strip()
        or "file"
    )
    # Keep basename/short suffix if absolute to stay readable.
    if len(path_label) > 64 and "/" in path_label:
        path_label = "/".join(path_label.rsplit("/", 2)[-2:])

    if isinstance(args.get("old_string"), str) and isinstance(args.get("new_string"), str):
        return _unified_diff(args["old_string"], args["new_string"], path_label=path_label)
    if isinstance(args.get("Target"), str) and isinstance(args.get("Replacement"), str):
        return _unified_diff(args["Target"], args["Replacement"], path_label=path_label)
    if isinstance(args.get("TargetContent"), str) and isinstance(
        args.get("ReplacementContent"), str
    ):
        return _unified_diff(
            args["TargetContent"], args["ReplacementContent"], path_label=path_label
        )
    return ""


def _clean_agy_user_text(raw: str) -> str:
    m = _USER_REQUEST_RE.search(raw)
    if m:
        return m.group(1).strip()
    cleaned = _AGY_META_TAG_RE.sub("", raw).strip()
    return cleaned


def _clean_agy_generic_output(raw: str) -> str:
    lines = raw.splitlines()
    while lines and lines[0].startswith(("Created At:", "Completed At:")):
        lines.pop(0)
    return "\n".join(lines).strip()


def parse_agy_jsonl(
    records: Sequence[Mapping[str, Any]],
    *,
    max_turns: int = 80,
    truncated: bool = False,
) -> ScreenView:
    """Convert Antigravity transcript.jsonl records into a normalized ScreenView."""
    turns: list[RenderTurn] = []
    cur_parts: list[RenderPart] = []
    cur_ts: str | None = None
    cur_model: str | None = None
    pending_tool_indices: list[int] = []
    latest_model: str | None = None

    def flush_assistant() -> None:
        nonlocal cur_ts, cur_model
        if cur_parts:
            turns.append(
                RenderTurn(
                    id=f"turn-{len(turns)}",
                    role="assistant",
                    ts=cur_ts,
                    model=cur_model,
                    parts=tuple(cur_parts),
                )
            )
            cur_parts.clear()
        pending_tool_indices.clear()
        cur_ts = None
        cur_model = None

    for rec in records:
        rtype = str(rec.get("type", ""))
        ts = rec.get("created_at")
        ts_str = ts if isinstance(ts, str) and ts else None

        if rtype == "USER_INPUT":
            flush_assistant()
            text = _clean_agy_user_text(str(rec.get("content", "")))
            if text:
                turns.append(
                    RenderTurn(
                        id=f"turn-{len(turns)}",
                        role="user",
                        ts=ts_str,
                        parts=(RenderPart(kind="markdown", text=text),),
                    )
                )
            continue

        if rtype == "PLANNER_RESPONSE":
            if cur_ts is None:
                cur_ts = ts_str
            model = rec.get("model")
            if isinstance(model, str) and model:
                cur_model = model
                latest_model = model
            thinking = rec.get("thinking")
            if isinstance(thinking, str) and thinking.strip():
                cur_parts.append(
                    RenderPart(
                        kind="thinking",
                        summary="Thinking",
                        text=_cap_text(thinking.strip(), _MAX_OUTPUT_CHARS),
                    )
                )
            tool_calls = rec.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, Mapping):
                        continue
                    tname = str(tc.get("name", "tool") or "tool")
                    args = tc.get("args")
                    part_idx = len(cur_parts)
                    cur_parts.append(
                        RenderPart(
                            kind="tool",
                            name=tname,
                            summary=_summarize_tool(tname, args),
                            input_text=_format_tool_input(args),
                            diff=_extract_tool_diff(tname, args),
                            state="ok",
                        )
                    )
                    pending_tool_indices.append(part_idx)
            content = rec.get("content")
            if isinstance(content, str) and content.strip():
                cur_parts.append(RenderPart(kind="markdown", text=content.strip()))
            continue

        if rtype == "GENERIC":
            raw_out = str(rec.get("content", ""))
            cleaned_out = _clean_agy_generic_output(raw_out)
            if not cleaned_out:
                continue
            is_err = bool(_AGY_GENERIC_ERROR_RE.search(cleaned_out[:300]))
            if pending_tool_indices:
                idx = pending_tool_indices.pop(0)
                part = cur_parts[idx]
                cur_parts[idx] = replace(
                    part,
                    output_text=_cap_text(cleaned_out, _MAX_OUTPUT_CHARS),
                    error=is_err,
                    state="error" if is_err else "ok",
                )
            else:
                cur_parts.append(
                    RenderPart(
                        kind="tool",
                        name="output",
                        summary=cleaned_out.splitlines()[0][:120],
                        output_text=_cap_text(cleaned_out, _MAX_OUTPUT_CHARS),
                        error=is_err,
                        state="error" if is_err else "ok",
                    )
                )
            continue

    flush_assistant()
    total = len(turns)
    was_truncated = truncated or total > max_turns
    kept = turns[-max_turns:] if total > max_turns else turns
    return with_revision(
        ScreenView(
            source="transcript",
            agent="agy",
            turns=tuple(kept),
            truncated=was_truncated,
            total_turns=total,
            model=latest_model,
        )
    )


def _claude_content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        chunks: list[str] = []
        for item in content:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, Mapping) and item.get("type") == "text":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    chunks.append(txt.strip())
        return "\n\n".join(chunks).strip()
    return ""


def _clean_claude_user_text(raw: str) -> str:
    stripped = raw.strip()
    if not stripped:
        return ""
    if stripped.startswith("<local-command-caveat>") or stripped.startswith("<system-reminder>"):
        return ""
    m_cmd = _CLAUDE_CMD_MSG_RE.search(stripped)
    if m_cmd and "<command-name>" in stripped:
        return m_cmd.group(1).strip()
    return stripped


def parse_claude_jsonl(
    records: Sequence[Mapping[str, Any]],
    *,
    max_turns: int = 80,
    truncated: bool = False,
) -> ScreenView:
    """Convert Claude Code session JSONL records into a normalized ScreenView."""
    turns: list[RenderTurn] = []
    cur_parts: list[RenderPart] = []
    cur_ts: str | None = None
    cur_model: str | None = None
    latest_model: str | None = None
    # Map tool_use_id -> (turn_index_or_-1, part_index)
    tool_locations: dict[str, tuple[int, int]] = {}

    def flush_assistant() -> None:
        nonlocal cur_ts, cur_model
        if cur_parts:
            turn_idx = len(turns)
            # Re-point active tool locations from -1 (current buffer) to concrete turn index.
            for tid, (t_i, p_i) in list(tool_locations.items()):
                if t_i == -1:
                    tool_locations[tid] = (turn_idx, p_i)
            turns.append(
                RenderTurn(
                    id=f"turn-{turn_idx}",
                    role="assistant",
                    ts=cur_ts,
                    model=cur_model,
                    parts=tuple(cur_parts),
                )
            )
            cur_parts.clear()
        cur_ts = None
        cur_model = None

    def attach_tool_result(tool_use_id: str, output: str, is_error: bool) -> None:
        loc = tool_locations.get(tool_use_id)
        if loc is None:
            return
        t_idx, p_idx = loc
        capped = _cap_text(output, _MAX_OUTPUT_CHARS)
        state = "error" if is_error else "ok"
        if t_idx == -1 and 0 <= p_idx < len(cur_parts):
            cur_parts[p_idx] = replace(
                cur_parts[p_idx],
                output_text=capped,
                error=is_error,
                state=state,
            )
        elif 0 <= t_idx < len(turns):
            turn = turns[t_idx]
            if 0 <= p_idx < len(turn.parts):
                parts_list = list(turn.parts)
                parts_list[p_idx] = replace(
                    parts_list[p_idx],
                    output_text=capped,
                    error=is_error,
                    state=state,
                )
                turns[t_idx] = replace(turn, parts=tuple(parts_list))

    for rec in records:
        if rec.get("isSidechain") is True:
            continue
        rtype = str(rec.get("type", ""))
        ts = rec.get("timestamp")
        ts_str = ts if isinstance(ts, str) and ts else None
        msg = rec.get("message")
        if not isinstance(msg, Mapping):
            continue

        if rtype == "user":
            content = msg.get("content")
            if isinstance(content, str):
                text = _clean_claude_user_text(content)
                if text:
                    flush_assistant()
                    turns.append(
                        RenderTurn(
                            id=f"turn-{len(turns)}",
                            role="user",
                            ts=ts_str,
                            parts=(RenderPart(kind="markdown", text=text),),
                        )
                    )
            elif isinstance(content, list):
                user_texts: list[str] = []
                for item in content:
                    if not isinstance(item, Mapping):
                        continue
                    itype = item.get("type")
                    if itype == "tool_result":
                        tid = str(item.get("tool_use_id", ""))
                        out_txt = _claude_content_to_text(item.get("content"))
                        attach_tool_result(tid, out_txt, bool(item.get("is_error")))
                    elif itype == "text":
                        cleaned = _clean_claude_user_text(str(item.get("text", "")))
                        if cleaned:
                            user_texts.append(cleaned)
                if user_texts:
                    flush_assistant()
                    turns.append(
                        RenderTurn(
                            id=f"turn-{len(turns)}",
                            role="user",
                            ts=ts_str,
                            parts=(RenderPart(kind="markdown", text="\n\n".join(user_texts)),),
                        )
                    )
            continue

        if rtype == "assistant":
            if cur_ts is None:
                cur_ts = ts_str
            model = msg.get("model")
            if isinstance(model, str) and model and model != "<synthetic>":
                cur_model = model
                latest_model = model
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, Mapping):
                    continue
                itype = item.get("type")
                if itype == "thinking":
                    ttext = str(item.get("thinking", "")).strip()
                    if ttext:
                        cur_parts.append(
                            RenderPart(
                                kind="thinking",
                                summary="Thinking",
                                text=_cap_text(ttext, _MAX_OUTPUT_CHARS),
                            )
                        )
                elif itype == "text":
                    txt = str(item.get("text", "")).strip()
                    if txt:
                        cur_parts.append(RenderPart(kind="markdown", text=txt))
                elif itype == "tool_use":
                    tid = str(item.get("id", ""))
                    tname = str(item.get("name", "tool") or "tool")
                    inp = item.get("input")
                    p_idx = len(cur_parts)
                    cur_parts.append(
                        RenderPart(
                            kind="tool",
                            id=tid,
                            name=tname,
                            summary=_summarize_tool(tname, inp),
                            input_text=_format_tool_input(inp),
                            diff=_extract_tool_diff(tname, inp),
                            state="pending",
                        )
                    )
                    if tid:
                        tool_locations[tid] = (-1, p_idx)

    flush_assistant()
    total = len(turns)
    was_truncated = truncated or total > max_turns
    kept = turns[-max_turns:] if total > max_turns else turns
    return with_revision(
        ScreenView(
            source="transcript",
            agent="claude",
            turns=tuple(kept),
            truncated=was_truncated,
            total_turns=total,
            model=latest_model,
        )
    )


def parse_codex_jsonl(
    records: Sequence[Mapping[str, Any]],
    *,
    max_turns: int = 80,
    truncated: bool = False,
) -> ScreenView:
    """Convert Codex rollout JSONL records into a normalized ScreenView."""
    turns: list[RenderTurn] = []
    cur_parts: list[RenderPart] = []
    cur_ts: str | None = None
    latest_model: str | None = None
    tool_locations: dict[str, tuple[int, int]] = {}

    def flush_assistant() -> None:
        nonlocal cur_ts
        if cur_parts:
            turn_idx = len(turns)
            for cid, (t_i, p_i) in list(tool_locations.items()):
                if t_i == -1:
                    tool_locations[cid] = (turn_idx, p_i)
            turns.append(
                RenderTurn(
                    id=f"turn-{turn_idx}",
                    role="assistant",
                    ts=cur_ts,
                    model=latest_model,
                    parts=tuple(cur_parts),
                )
            )
            cur_parts.clear()
        cur_ts = None

    def attach_output(call_id: str, output: str) -> None:
        loc = tool_locations.get(call_id)
        if loc is None:
            return
        t_idx, p_idx = loc
        capped = _cap_text(output, _MAX_OUTPUT_CHARS)
        is_err = "Exit code: " in output[:200] and "Exit code: 0" not in output[:200]
        state = "error" if is_err else "ok"
        if t_idx == -1 and 0 <= p_idx < len(cur_parts):
            cur_parts[p_idx] = replace(
                cur_parts[p_idx],
                output_text=capped,
                error=is_err,
                state=state,
            )
        elif 0 <= t_idx < len(turns):
            turn = turns[t_idx]
            if 0 <= p_idx < len(turn.parts):
                parts_list = list(turn.parts)
                parts_list[p_idx] = replace(
                    parts_list[p_idx],
                    output_text=capped,
                    error=is_err,
                    state=state,
                )
                turns[t_idx] = replace(turn, parts=tuple(parts_list))

    for rec in records:
        rtype = str(rec.get("type", ""))
        ts = rec.get("timestamp")
        ts_str = ts if isinstance(ts, str) and ts else None
        payload = rec.get("payload")
        if not isinstance(payload, Mapping):
            continue

        if rtype == "turn_context":
            model = payload.get("model")
            if isinstance(model, str) and model:
                latest_model = model
            continue

        if rtype != "response_item":
            continue

        ptype = str(payload.get("type", ""))
        if ptype == "message":
            role = str(payload.get("role", ""))
            content = payload.get("content")
            texts: list[str] = []
            if isinstance(content, list):
                for item in content:
                    if not isinstance(item, Mapping):
                        continue
                    txt = item.get("text")
                    if not isinstance(txt, str):
                        continue
                    stripped = txt.strip()
                    if not stripped:
                        continue
                    if role == "user" and _CODEX_BOILERPLATE_RE.match(stripped):
                        continue
                    texts.append(stripped)
            elif isinstance(content, str) and content.strip():
                texts.append(content.strip())

            joined = "\n\n".join(texts).strip()
            if not joined:
                continue
            if role == "user":
                flush_assistant()
                turns.append(
                    RenderTurn(
                        id=f"turn-{len(turns)}",
                        role="user",
                        ts=ts_str,
                        parts=(RenderPart(kind="markdown", text=joined),),
                    )
                )
            elif role == "assistant":
                if cur_ts is None:
                    cur_ts = ts_str
                cur_parts.append(RenderPart(kind="markdown", text=joined))
            continue

        if ptype == "reasoning":
            summary_items = payload.get("summary")
            chunks: list[str] = []
            if isinstance(summary_items, list):
                for item in summary_items:
                    if isinstance(item, Mapping) and isinstance(item.get("text"), str):
                        chunks.append(item["text"].strip())
            if chunks:
                if cur_ts is None:
                    cur_ts = ts_str
                cur_parts.append(
                    RenderPart(
                        kind="thinking",
                        summary="Reasoning",
                        text=_cap_text("\n\n".join(chunks), _MAX_OUTPUT_CHARS),
                    )
                )
            continue

        if ptype in {"function_call", "custom_tool_call"}:
            if cur_ts is None:
                cur_ts = ts_str
            cid = str(payload.get("call_id", ""))
            tname = str(payload.get("name", "tool") or "tool")
            raw_args = (
                payload.get("arguments") if ptype == "function_call" else payload.get("input")
            )
            p_idx = len(cur_parts)
            cur_parts.append(
                RenderPart(
                    kind="tool",
                    id=cid,
                    name=tname,
                    summary=_summarize_tool(tname, raw_args),
                    input_text=_format_tool_input(raw_args),
                    diff=_extract_tool_diff(tname, raw_args),
                    state="pending",
                )
            )
            if cid:
                tool_locations[cid] = (-1, p_idx)
            continue

        if ptype in {"function_call_output", "custom_tool_call_output"}:
            cid = str(payload.get("call_id", ""))
            out_raw = payload.get("output")
            out_str = out_raw if isinstance(out_raw, str) else _format_tool_input(out_raw)
            if cid:
                attach_output(cid, out_str)

    flush_assistant()
    total = len(turns)
    was_truncated = truncated or total > max_turns
    kept = turns[-max_turns:] if total > max_turns else turns
    return with_revision(
        ScreenView(
            source="transcript",
            agent="codex",
            turns=tuple(kept),
            truncated=was_truncated,
            total_turns=total,
            model=latest_model,
        )
    )


def _detect_agent_kind(target: Target) -> str:
    app = (target.status.app if target.status else "").strip().lower()
    if app in {"antigravity", "agy"}:
        return "agy"
    if app in {"claude-code", "claude"}:
        return "claude"
    if app in {"codex", "openai-codex"}:
        return "codex"
    fg = target.foreground
    if fg is not None:
        name = os.path.basename(fg.name).lower()
        if name == "agy":
            return "agy"
        if name == "claude":
            return "claude"
        if name == "codex":
            return "codex"
        for tok in fg.argv[:3]:
            base = os.path.basename(tok).lower()
            if base in {"agy", "claude", "codex"}:
                return base
    return ""


def _resolve_agy_transcript(pid: int) -> tuple[Path | None, str | None]:
    lock_candidates: set[Path] = set()
    for target in _iter_proc_fd_targets(pid):
        if "/presence/" not in target or not target.endswith(".lock"):
            continue
        p = Path(target)
        if p.parent.name != "presence" or not _UUID_RE.match(p.stem):
            continue
        try:
            resolved = Path(os.path.realpath(p))
        except OSError:
            continue
        if (
            resolved.parent.name == "presence"
            and _UUID_RE.match(resolved.stem)
            and resolved.is_file()
        ):
            lock_candidates.add(resolved)

    if not lock_candidates:
        return None, "agy_lock_not_found"
    if len(lock_candidates) > 1:
        return None, "agy_ambiguous_lock"

    lock_path = next(iter(lock_candidates))
    root = lock_path.parent.parent
    sid = lock_path.stem
    logs_dir = root / "brain" / sid / ".system_generated" / "logs"
    allowed = [root / "brain"]
    for fname in ("transcript.jsonl", "transcript_full.jsonl"):
        candidate = _safe_regular_file(logs_dir / fname, allowed)
        if candidate is not None:
            return candidate, None
    return None, "agy_transcript_missing"


def _claude_project_dir_key(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _resolve_claude_transcript(pid: int) -> tuple[Path | None, str | None]:
    env = _read_proc_environ(pid)
    config_raw = env.get("CLAUDE_CONFIG_DIR", "").strip()
    config_dir = Path(config_raw) if config_raw else (Path.home() / ".claude")
    sessions_root = config_dir / "sessions"
    projects_root = config_dir / "projects"

    session_file: Path | None = None
    for candidate_pid in _collect_pid_tree(pid):
        cand = _safe_regular_file(sessions_root / f"{candidate_pid}.json", [sessions_root])
        if cand is not None:
            session_file = cand
            break
    if session_file is None:
        return None, "claude_session_file_missing"

    try:
        meta = json.loads(session_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, "claude_session_unreadable"

    sid = str(meta.get("sessionId", "") or "")
    if not _UUID_RE.match(sid):
        return None, "claude_invalid_session_id"

    cwd = str(meta.get("cwd", "") or "")
    if cwd:
        encoded = _claude_project_dir_key(cwd)
        direct = _safe_regular_file(projects_root / encoded / f"{sid}.jsonl", [projects_root])
        if direct is not None:
            return direct, None

    matches: list[Path] = []
    try:
        for proj in projects_root.iterdir():
            if not proj.is_dir():
                continue
            cand = _safe_regular_file(proj / f"{sid}.jsonl", [projects_root])
            if cand is not None:
                matches.append(cand)
                if len(matches) > 1:
                    return None, "claude_ambiguous_transcript"
    except OSError:
        return None, "claude_projects_unreadable"

    if len(matches) == 1:
        return matches[0], None
    return None, "claude_transcript_missing"


def _resolve_codex_transcript(pid: int) -> tuple[Path | None, str | None]:
    env = _read_proc_environ(pid)
    codex_raw = env.get("CODEX_HOME", "").strip()
    codex_home = Path(codex_raw) if codex_raw else (Path.home() / ".codex")
    sessions_root = codex_home / "sessions"

    candidates: set[Path] = set()
    for target in _iter_proc_fd_targets(pid):
        name = os.path.basename(target)
        if not (name.startswith("rollout-") and name.endswith(".jsonl")):
            continue
        safe = _safe_regular_file(Path(target), [sessions_root])
        if safe is not None:
            candidates.add(safe)
    if not candidates:
        return None, "codex_rollout_not_open"
    if len(candidates) > 1:
        return None, "codex_ambiguous_rollout"
    return next(iter(candidates)), None


def load_terminal_transcript(
    target: Target,
    *,
    max_turns: int = 80,
) -> tuple[ScreenView | None, str | None]:
    """Resolve and parse an agent's on-disk JSONL transcript in read-only mode.

    Returns ``(ScreenView, None)`` on success, or ``(None, fallback_reason)`` on
    any missing binding, remote terminal, or unreadable store (fail-open).
    """
    if "/" in target.address:
        return None, "remote_terminal"
    if target.state != "live":
        return None, "not_live"
    fg = target.foreground
    if fg is None or fg.pid <= 0:
        return None, "no_foreground_pid"

    agent = _detect_agent_kind(target)
    if not agent:
        return None, "unsupported_agent"

    try:
        if agent == "agy":
            path, reason = _resolve_agy_transcript(fg.pid)
        elif agent == "claude":
            path, reason = _resolve_claude_transcript(fg.pid)
        elif agent == "codex":
            path, reason = _resolve_codex_transcript(fg.pid)
        else:
            return None, "unsupported_agent"
    except OSError:
        return None, "transcript_probe_error"

    if path is None:
        return None, reason or "transcript_not_found"

    try:
        st = path.stat()
    except OSError:
        return None, "transcript_stat_failed"

    clamped_turns = max(1, min(int(max_turns), 200))
    cache_key = (str(path), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, clamped_turns)
    with _cache_lock:
        cached = _transcript_cache.get(cache_key)
        if cached is not None:
            _transcript_cache.move_to_end(cache_key)
            return cached, None

    try:
        records, truncated = _read_jsonl_tail(path)
    except OSError:
        return None, "transcript_read_failed"

    if agent == "agy":
        view = parse_agy_jsonl(records, max_turns=clamped_turns, truncated=truncated)
    elif agent == "claude":
        view = parse_claude_jsonl(records, max_turns=clamped_turns, truncated=truncated)
    else:
        view = parse_codex_jsonl(records, max_turns=clamped_turns, truncated=truncated)

    if not view.turns:
        return None, "transcript_empty"

    with _cache_lock:
        _transcript_cache[cache_key] = view
        _transcript_cache.move_to_end(cache_key)
        while len(_transcript_cache) > _CACHE_CAPACITY:
            _transcript_cache.popitem(last=False)

    return view, None
