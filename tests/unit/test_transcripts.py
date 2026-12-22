"""Unit tests for read-only native agent transcript resolution and parsing."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hc_commander.domain.models import AgentStatus, ForegroundInfo, Target
from hc_commander.transport import transcripts
from hc_commander.transport.transcripts import (
    clear_transcript_cache,
    load_terminal_transcript,
    parse_agy_jsonl,
    parse_claude_jsonl,
    parse_codex_jsonl,
)


def _make_target(
    *,
    address: str = "t1",
    state: str = "live",
    pid: int = 12345,
    fg_name: str = "agy",
    app: str = "antigravity",
) -> Target:
    return Target(
        core_id="core1",
        address=address,
        name=None,
        state=state,
        cwd="/tmp/repo",
        labels={},
        status=AgentStatus(state="idle", app=app),
        foreground=ForegroundInfo(pid=pid, name=fg_name, argv=(fg_name,), cwd="/tmp/repo"),
    )


def test_parse_agy_jsonl_cleans_tags_and_matches_generic_outputs() -> None:
    records = [
        {
            "type": "USER_INPUT",
            "created_at": "2026-12-22T01:00:00Z",
            "content": (
                "<USER_REQUEST>\nFix the bug\n</USER_REQUEST>\n"
                "<ADDITIONAL_METADATA>\nignore\n</ADDITIONAL_METADATA>"
            ),
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-22T01:00:02Z",
            "model": "gemini-4-neon-high",
            "thinking": "Let me inspect the failing file.",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                {
                    "name": "edit_file",
                    "args": {"Path": "/tmp/a.py", "Target": "x = 1", "Replacement": "x = 2"},
                },
            ],
            "content": "Updated `a.py` and verified.",
        },
        {
            "type": "GENERIC",
            "content": (
                "Created At: 2026-12-22T01:00:03Z\n"
                "Completed At: 2026-12-22T01:00:04Z\n"
                "Command exited with code 1\nAssertionError"
            ),
        },
        {
            "type": "GENERIC",
            "content": (
                "Created At: 2026-12-22T01:00:05Z\nCompleted At: 2026-12-22T01:00:05Z\nApplied edit"
            ),
        },
    ]
    view = parse_agy_jsonl(records)
    assert view.source == "transcript"
    assert view.agent == "agy"
    assert view.model == "gemini-4-neon-high"
    assert len(view.turns) == 2
    assert view.turns[0].parts[0].text == "Fix the bug"

    aparts = view.turns[1].parts
    assert [p.kind for p in aparts] == ["thinking", "tool", "tool", "markdown"]
    assert aparts[1].error is True
    assert aparts[1].state == "error"
    assert "AssertionError" in aparts[1].output_text
    assert aparts[2].error is False
    assert "+x = 2" in aparts[2].diff
    assert aparts[3].text == "Updated `a.py` and verified."


def test_parse_claude_jsonl_pairs_tool_results_and_skips_sidechains() -> None:
    records = [
        {
            "type": "user",
            "timestamp": "2026-12-22T02:00:00Z",
            "isSidechain": False,
            "message": {"role": "user", "content": "Inspect foo.py"},
        },
        {
            "type": "assistant",
            "timestamp": "2026-12-22T02:00:01Z",
            "isSidechain": True,
            "message": {"role": "assistant", "content": [{"type": "text", "text": "sidechain"}]},
        },
        {
            "type": "assistant",
            "timestamp": "2026-12-22T02:00:02Z",
            "isSidechain": False,
            "message": {
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [
                    {"type": "thinking", "thinking": "Check line 10"},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Edit",
                        "input": {
                            "file_path": "/repo/foo.py",
                            "old_string": "return 1",
                            "new_string": "return 2",
                        },
                    },
                ],
            },
        },
        {
            "type": "user",
            "timestamp": "2026-12-22T02:00:03Z",
            "isSidechain": False,
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": "File updated",
                        "is_error": False,
                    }
                ],
            },
        },
        {
            "type": "assistant",
            "timestamp": "2026-12-22T02:00:04Z",
            "isSidechain": False,
            "message": {
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [{"type": "text", "text": "Done updating `foo.py`."}],
            },
        },
    ]
    view = parse_claude_jsonl(records)
    assert view.agent == "claude"
    assert view.model == "claude-opus-4-6"
    assert len(view.turns) == 2
    assert view.turns[0].parts[0].text == "Inspect foo.py"
    aparts = view.turns[1].parts
    assert [p.kind for p in aparts] == ["thinking", "tool", "markdown"]
    assert aparts[1].state == "ok"
    assert aparts[1].output_text == "File updated"
    assert "+return 2" in aparts[1].diff


def test_parse_codex_jsonl_skips_boilerplate_and_pairs_calls() -> None:
    records = [
        {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
        {
            "type": "response_item",
            "timestamp": "2026-12-22T03:00:00Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": "<environment_context>...</environment_context>",
                    },
                    {"type": "input_text", "text": "Run unit tests"},
                ],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "Running pytest"}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "call_1",
                "name": "exec_command",
                "arguments": '{"cmd":"pytest -q"}',
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": "Exit code: 0\n5 passed",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "All 5 tests passed."}],
            },
        },
    ]
    view = parse_codex_jsonl(records)
    assert view.agent == "codex"
    assert view.model == "gpt-5.4"
    assert len(view.turns) == 2
    assert view.turns[0].parts[0].text == "Run unit tests"
    assert [p.kind for p in view.turns[1].parts] == ["thinking", "tool", "markdown"]
    assert view.turns[1].parts[1].state == "ok"
    assert "5 passed" in view.turns[1].parts[1].output_text


def test_load_terminal_transcript_remote_and_non_live_fail_open() -> None:
    clear_transcript_cache()
    remote = _make_target(address="box/t1")
    view, reason = load_terminal_transcript(remote)
    assert view is None and reason == "remote_terminal"

    finished = _make_target(state="finished")
    view, reason = load_terminal_transcript(finished)
    assert view is None and reason == "not_live"


def test_load_terminal_transcript_agy_symlink_escape_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_transcript_cache()
    outside = tmp_path / "secret.jsonl"
    outside.write_text('{"type":"USER_INPUT","content":"secret"}\n', encoding="utf-8")

    agy_root = tmp_path / "agy_root"
    sid = "11111111-2222-3333-4444-555555555555"
    lock_file = agy_root / "presence" / f"{sid}.lock"
    lock_file.parent.mkdir(parents=True)
    lock_file.write_text("", encoding="utf-8")

    logs_dir = agy_root / "brain" / sid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    os.symlink(outside, logs_dir / "transcript.jsonl")

    monkeypatch.setattr(transcripts, "_iter_proc_fd_targets", lambda pid: [str(lock_file)])
    view, reason = load_terminal_transcript(_make_target())
    assert view is None
    assert reason == "agy_transcript_missing"


def test_load_terminal_transcript_claude_tail_malformed_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_transcript_cache()
    config_dir = tmp_path / "claude"
    sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    sessions_dir = config_dir / "sessions"
    projects_dir = config_dir / "projects" / "-tmp-repo"
    sessions_dir.mkdir(parents=True)
    projects_dir.mkdir(parents=True)

    (sessions_dir / "999.json").write_text(
        json.dumps({"sessionId": sid, "cwd": "/tmp/repo"}), encoding="utf-8"
    )
    jsonl_path = projects_dir / f"{sid}.jsonl"
    lines = [
        json.dumps(
            {
                "type": "user",
                "message": {"role": "user", "content": f"Prompt {i}"},
            }
        )
        for i in range(6)
    ]
    # Add trailing half-written JSON line as happens during active append.
    lines.append('{"type": "assistant", "partial": ')
    jsonl_path.write_text("\n".join(lines), encoding="utf-8")

    monkeypatch.setattr(
        transcripts, "_read_proc_environ", lambda pid: {"CLAUDE_CONFIG_DIR": str(config_dir)}
    )
    monkeypatch.setattr(transcripts, "_collect_pid_tree", lambda pid: [pid])

    target = _make_target(pid=999, fg_name="claude", app="claude-code")
    view1, reason1 = load_terminal_transcript(target, max_turns=3)
    assert reason1 is None
    assert view1 is not None
    assert view1.total_turns == 6
    assert view1.truncated is True
    assert len(view1.turns) == 3
    assert view1.turns[-1].parts[0].text == "Prompt 5"

    # Second call hits cache with identical object/revision.
    view2, reason2 = load_terminal_transcript(target, max_turns=3)
    assert reason2 is None
    assert view2 is view1
