"""Unit tests for script-mode LLM argv building, cancellation, and fallbacks."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from hc_commander.config import LlmLauncherSpec, parse_config_text
from hc_commander.domain.models import CommanderError
from hc_commander.plugins.builtins import (
    build_script_llm_argv,
    invoke_script_llm,
    invoke_script_llm_with_fallback,
    resolve_script_llm_candidates,
)


def test_parse_config_fallback_launchers() -> None:
    cfg = parse_config_text(
        """
[llm]
check_launcher = "ai-agent"
decider_launcher = "ai-agent"
fallback_launchers = ["codex", "agy"]

[llm.launchers.ai-agent]
protocol = "claude_print"
executable = "ai-agent"
command = ["ai-agent", "-q", "--"]
default_model = "sonnet"
default_effort = "low"
stdin_prompt = true
"""
    )
    assert cfg.llm.fallback_launchers == ("codex", "agy")
    spec = cfg.llm.launchers["ai-agent"]
    assert spec.command == ("ai-agent", "-q", "--")
    assert spec.default_model == "sonnet"
    assert spec.default_effort == "low"


def test_build_script_llm_argv_claude_print_lightweight_flags_and_prefix(tmp_path: Path) -> None:
    schema_file = tmp_path / "schema.json"
    schema_file.write_text('{"type":"object"}', encoding="utf-8")

    spec = LlmLauncherSpec(
        name="ai-agent",
        protocol="claude_print",
        executable="ai-agent",
        command=("ai-agent", "-q", "--"),
        default_model="sonnet",
        default_effort="low",
        stdin_prompt=True,
    )
    argv = build_script_llm_argv(spec, prompt="hi", schema_path=schema_file)
    assert argv[:4] == ["ai-agent", "-q", "--", "-p"]
    for flag in (
        "--tools",
        "--no-session-persistence",
        "--disable-slash-commands",
        "--strict-mcp-config",
        "--setting-sources",
    ):
        assert flag in argv
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert argv[argv.index("--effort") + 1] == "low"


def test_invoke_script_llm_cancels_child_promptly(tmp_path: Path) -> None:
    script = tmp_path / "slow_llm.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    spec = LlmLauncherSpec(
        name="slow",
        protocol="argv_json",
        executable=sys.executable,
        command=(sys.executable, str(script)),
        stdin_prompt=False,
    )
    cancel_ev = threading.Event()
    timer = threading.Timer(0.15, cancel_ev.set)
    timer.start()
    t0 = time.monotonic()
    try:
        with pytest.raises(CommanderError) as exc_info:
            invoke_script_llm(
                spec,
                prompt="hi",
                schema={"type": "object"},
                timeout=30,
                cancel_event=cancel_ev,
            )
    finally:
        timer.cancel()
    elapsed = time.monotonic() - t0
    assert exc_info.value.code == "LLM_CANCELLED"
    assert elapsed < 3.0


def test_invoke_script_llm_with_fallback_and_no_fallback_on_cancel(tmp_path: Path) -> None:
    fail_script = tmp_path / "fail.py"
    fail_script.write_text("import sys; sys.stderr.write('rate limit\\n'); sys.exit(1)\n")
    ok_script = tmp_path / "ok.py"
    ok_script.write_text(
        "import json, sys\nprint(json.dumps({'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )

    cfg = parse_config_text(
        f"""
[llm]
decider_launcher = "primary"
fallback_launchers = ["secondary"]

[llm.launchers.primary]
protocol = "argv_json"
executable = "{sys.executable}"
command = ["{sys.executable}", "{fail_script}"]
default_model = "sonnet"
stdin_prompt = false

[llm.launchers.secondary]
protocol = "argv_json"
executable = "{sys.executable}"
command = ["{sys.executable}", "{ok_script}", "{{model}}"]
default_model = "gpt-fallback"
stdin_prompt = false
"""
    )
    candidates = resolve_script_llm_candidates(cfg, "primary")
    assert [c.name for c in candidates] == ["primary", "secondary"]

    res = invoke_script_llm_with_fallback(
        cfg,
        launcher="primary",
        prompt="hello",
        schema={"type": "object"},
        model=None,
    )
    assert res.launcher == "secondary"
    assert res.model == "gpt-fallback"
    assert len(res.attempts) == 1
    assert res.attempts[0]["launcher"] == "primary"
    assert json.loads(res.raw_text)["argv"] == ["gpt-fallback"]

    # Pre-cancelled event must raise LLM_CANCELLED without trying secondary.
    cancel_ev = threading.Event()
    cancel_ev.set()
    with pytest.raises(CommanderError) as exc_info:
        invoke_script_llm_with_fallback(
            cfg,
            launcher="primary",
            prompt="hello",
            schema={"type": "object"},
            cancel_event=cancel_ev,
        )
    assert exc_info.value.code == "LLM_CANCELLED"


def test_resolve_interactive_launcher_forwards_model_and_effort() -> None:
    from hc_commander.plugins.api import PluginRegistry
    from hc_commander.plugins.builtins import resolve_interactive_launcher

    reg = PluginRegistry()
    agy_plan = resolve_interactive_launcher("agy", reg, model="gemini-4-neon-high", effort="xhigh")
    assert agy_plan.argv == ("agy", "--model", "gemini-4-neon-high", "--effort", "xhigh")

    claude_plan = resolve_interactive_launcher("claude", reg, model="opus", effort="high")
    assert claude_plan.argv == ("claude", "--model", "opus", "--effort", "high")

    codex_plan = resolve_interactive_launcher("codex", reg, model="o3", effort="high")
    assert codex_plan.argv == ("codex", "--no-daemon", "--model", "o3")

    shell_plan = resolve_interactive_launcher("shell", reg, model="ignored", effort="high")
    assert shell_plan.argv == ("/bin/sh",)
    assert shell_plan.is_shell is True
