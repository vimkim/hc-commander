"""Unit tests for pure screen parser and prompt detector."""

from __future__ import annotations

from hc_commander.domain.screen_blocks import (
    detect_screen_prompt,
    parse_screen_to_turns,
    strip_ansi,
)


def test_strip_ansi_removes_osc_and_csi() -> None:
    raw = "\x1b]0;title\x07\x1b[32mhello\x1b[0m\r\nworld\x1b[?25h"
    assert strip_ansi(raw) == "hello\nworld"


def test_parse_agy_screen_extracts_banner_user_thought_tools_and_prose() -> None:
    sample = """
      ▄▀▀▄        Antigravity CLI 1.6.1
     ▀▀▀▀▀▀       user@example.com
    ~/repo

────────────────────────────────────────────────────────────
> Check PR #42 and fix the broken test
  Also keep changes small.

○ Thought for 12s (Inspecting repository)
● Explored 2 files (README.md, src/app.py)
● Ran (pytest -q)
… 3 more actions …

  All checks pass after fixing the parser.

  - Updated `src/app.py`
  - Verified with `pytest -q`
"""
    view = parse_screen_to_turns(sample, app="antigravity")
    assert view.source == "screen"
    assert view.agent == "agy"
    assert view.revision
    assert any("Antigravity CLI" in c for c in view.chrome)
    assert len(view.turns) == 2

    user_turn, assistant_turn = view.turns
    assert user_turn.role == "user"
    assert "Check PR #42" in user_turn.parts[0].text
    assert "Also keep changes small." in user_turn.parts[0].text

    assert assistant_turn.role == "assistant"
    kinds = [p.kind for p in assistant_turn.parts]
    assert "thinking" in kinds
    assert "tool" in kinds
    assert "status" in kinds
    assert "markdown" in kinds
    md_text = "\n".join(p.text for p in assistant_turn.parts if p.kind == "markdown")
    assert "All checks pass" in md_text


def test_parse_claude_screen_handles_prompt_tools_and_footer_chrome() -> None:
    sample = """
  Read 1 file

● Static analysis found 0 new issues.

✻ Worked for 3s · done 7:19 AM

● Background command "Run tests" completed (exit code 1: failed)

  Ran 1 shell command

❯ Fix the failing unit test

● Applying the patch now.

⏵ accept edits on (shift+tab to cycle)
Context 42%
"""
    view = parse_screen_to_turns(sample, app="claude-code")
    assert view.agent == "claude"
    assert any(c.startswith("⏵") for c in view.chrome)
    assert any(c.startswith("Context ") for c in view.chrome)

    roles = [t.role for t in view.turns]
    assert roles == ["assistant", "user", "assistant"]
    first_parts = view.turns[0].parts
    assert any(p.kind == "tool" and p.error for p in first_parts)
    assert any(p.kind == "status" and "Worked for 3s" in p.text for p in first_parts)
    assert view.turns[1].parts[0].text == "Fix the failing unit test"
    assert any(
        p.kind == "markdown" and "Applying the patch now." in p.text for p in view.turns[2].parts
    )


def test_parse_codex_and_generic_shell_screens() -> None:
    codex_sample = """
› Summarize git status
• Ran git status -sb
• Working tree is clean.
"""
    cview = parse_screen_to_turns(codex_sample, app="codex")
    assert cview.agent == "codex"
    assert [t.role for t in cview.turns] == ["user", "assistant"]
    assert [p.kind for p in cview.turns[1].parts] == ["tool", "markdown"]

    shell_sample = """
user@dev2:~/repo$ git diff
diff --git a/foo.py b/foo.py
--- a/foo.py
+++ b/foo.py
@@ -1,2 +1,2 @@
-old = 1
+new = 2
"""
    sview = parse_screen_to_turns(shell_sample)
    assert sview.agent == ""
    assert [t.role for t in sview.turns] == ["user", "terminal"]
    assert sview.turns[1].parts[0].kind == "diff"
    assert "+new = 2" in sview.turns[1].parts[0].diff


def test_detect_screen_prompt_numbered_menu_and_navigation_keys() -> None:
    screen = """
● Needs permission to run command

────────────────────────────────────────
Allow running rm -rf build/?
  1. Yes
❯ 2. Yes, and don't ask again
  3. No
Esc to cancel
"""
    prompt = detect_screen_prompt(screen, app="claude")
    assert prompt is not None
    assert prompt.kind == "choice"
    assert prompt.title == "Allow running rm -rf build/?"
    assert len(prompt.options) == 3
    assert prompt.options[0].keys == ("up", "enter")
    assert prompt.options[1].keys == ("enter",)
    assert prompt.options[2].keys == ("down", "enter")
    assert prompt.options[2].style == "danger"


def test_detect_screen_prompt_yn_and_press_enter_and_negatives() -> None:
    yn_prompt = detect_screen_prompt("About to overwrite file. Proceed? [y/N]")
    assert yn_prompt is not None
    assert yn_prompt.kind == "approval"
    assert [o.text for o in yn_prompt.options] == ["y", "n"]

    enter_prompt = detect_screen_prompt("Done.\nPress Enter to continue")
    assert enter_prompt is not None
    assert enter_prompt.kind == "confirm"
    assert enter_prompt.options[0].keys == ("enter",)

    # Idle prompt at bottom must not trigger false positive even if scrollback had y/n.
    idle_screen = "Proceed? [y/N]\ny\nDone.\n────────────\n❯ \n"
    assert detect_screen_prompt(idle_screen) is None


def test_detect_screen_prompt_handles_multiline_ask_user_question_menu() -> None:
    screen = """
────────────────────────────────────────
  Ask · Merge decision
  ❯ 1. Wait for reply (Recommended)
       Keep PR open until reviewer responds.
       Extra detail line.
    2. Merge now
       Immediately squash and resolve JIRA.
    3. Type something else
  ↑/↓ to navigate · enter to select · esc to cancel
"""
    prompt = detect_screen_prompt(screen, app="claude-code")
    assert prompt is not None
    assert prompt.kind == "choice"
    assert len(prompt.options) == 3
    assert prompt.options[0].keys == ("enter",)
    assert prompt.options[1].keys == ("down", "enter")
    assert prompt.options[2].keys == ("down", "down", "enter")
