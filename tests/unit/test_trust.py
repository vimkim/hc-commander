"""Unit tests for folder-trust pre-configuration and zero-token prompt detection."""

from __future__ import annotations

import json
import stat
from pathlib import Path

from hc_commander.runtime.trust import (
    collect_trusted_cwd_paths,
    detect_folder_trust_prompt,
    ensure_claude_trusted_cwd,
    inject_agy_trust_args,
    inject_codex_trust_args,
    resolve_claude_state_path,
)


def test_collect_trusted_cwd_paths_deduplicates_symlinks(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)

    assert collect_trusted_cwd_paths(f"{real_dir}/") == [str(real_dir.resolve())]
    assert collect_trusted_cwd_paths(str(link_dir)) == [
        str(link_dir),
        str(real_dir.resolve()),
    ]


def test_inject_agy_trust_args_respects_existing_settings(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()

    injected = inject_agy_trust_args(["agy", "--model", "x"], str(work))
    idx = injected.index("--settings")
    assert json.loads(injected[idx + 1]) == {"trustedWorkspaces": [str(work.resolve())]}

    assert inject_agy_trust_args(["agy", "--settings", "{}"], str(work)) == [
        "agy",
        "--settings",
        "{}",
    ]
    assert inject_agy_trust_args(["agy", "--settings={}"], str(work)) == [
        "agy",
        "--settings={}",
    ]


def test_inject_codex_trust_args_adds_and_deduplicates(tmp_path: Path) -> None:
    real_dir = tmp_path / "real space"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)

    argv = inject_codex_trust_args(["codex", "--no-daemon"], str(link_dir))
    expected_link = f'projects.{json.dumps(str(link_dir))}.trust_level="trusted"'
    expected_real = f'projects.{json.dumps(str(real_dir.resolve()))}.trust_level="trusted"'
    assert argv == [
        "codex",
        "--no-daemon",
        "-c",
        expected_link,
        "-c",
        expected_real,
    ]

    # Does not duplicate an already-provided override.
    argv2 = inject_codex_trust_args(argv, str(link_dir))
    assert argv2 == argv


def test_resolve_claude_state_path_honors_env_and_home(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    assert resolve_claude_state_path(
        env={"CLAUDE_CONFIG_DIR": str(cfg_dir)},
        home=tmp_path / "home",
    ) == (cfg_dir / ".claude.json")
    assert resolve_claude_state_path(
        env={"CLAUDE_CONFIG_DIR": "   "},
        home=tmp_path / "home",
    ) == (tmp_path / "home" / ".claude.json")


def test_ensure_claude_trusted_cwd_creates_preserves_and_guards(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "claude-cfg"
    work = tmp_path / "work" / "repo"
    work.mkdir(parents=True)
    env = {"CLAUDE_CONFIG_DIR": str(cfg_dir)}

    assert ensure_claude_trusted_cwd(str(work), env=env) is True
    state_file = cfg_dir / ".claude.json"
    assert state_file.exists()
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    data = json.loads(state_file.read_text(encoding="utf-8"))
    assert data["projects"][str(work.resolve())] == {"hasTrustDialogAccepted": True}

    # Idempotent second call returns False without rewriting.
    assert ensure_claude_trusted_cwd(str(work), env=env) is False

    # Preserves existing keys in project entry and top-level state.
    work2 = tmp_path / "work" / "repo2"
    work2.mkdir(parents=True)
    link2 = tmp_path / "work" / "link2"
    link2.symlink_to(work2)
    state_file.write_text(
        json.dumps(
            {
                "theme": "light",
                "projects": {
                    str(work2.resolve()): {
                        "hasTrustDialogAccepted": False,
                        "allowedTools": ["Read"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    state_file.chmod(0o640)
    assert ensure_claude_trusted_cwd(str(link2), env=env) is True
    updated = json.loads(state_file.read_text(encoding="utf-8"))
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o640
    assert updated["theme"] == "light"
    assert updated["projects"][str(work2.resolve())] == {
        "hasTrustDialogAccepted": True,
        "allowedTools": ["Read"],
    }
    assert updated["projects"][str(link2)] == {"hasTrustDialogAccepted": True}

    # Corrupt JSON or non-dict projects is left untouched.
    state_file.write_text("{broken json", encoding="utf-8")
    assert ensure_claude_trusted_cwd(str(work), env=env) is False
    assert state_file.read_text(encoding="utf-8") == "{broken json"

    state_file.write_text(json.dumps({"projects": ["bad"]}), encoding="utf-8")
    assert ensure_claude_trusted_cwd(str(work), env=env) is False
    assert json.loads(state_file.read_text(encoding="utf-8")) == {"projects": ["bad"]}


def test_detect_folder_trust_prompt_variants_and_fail_closed(tmp_path: Path) -> None:
    trusted_root = tmp_path / "gh"
    repo = trusted_root / "hc-commander-cubrid"
    untrusted = tmp_path / "untrusted"
    repo.mkdir(parents=True)
    untrusted.mkdir(parents=True)
    prefixes = (str(trusted_root),)

    claude_reject_cursor = (
        f"Accessing workspace:\n"
        f"{repo}\n"
        f"Quick safety check: Is this a project you created or one you trust?\n"
        f"1. Yes, I trust this folder\n"
        f"❯ 2. No, exit\n"
        f"Enter to confirm · Esc to cancel"
    )
    m1 = detect_folder_trust_prompt(
        claude_reject_cursor,
        target_cwd=str(repo),
        trusted_cwd_prefixes=prefixes,
        target_status="blocked",
    )
    assert m1 is not None
    assert m1.tool == "claude"
    assert m1.keys == ("up", "enter")
    assert m1.cursor_on == "reject"

    claude_accept_cursor = (
        f"Do you trust the files in this folder?\n"
        f"{repo}\n"
        f"❯ 1. Yes, I trust this folder and its repository\n"
        f"2. No, exit\n"
    )
    m2 = detect_folder_trust_prompt(
        claude_accept_cursor,
        target_cwd=str(repo),
        trusted_cwd_prefixes=prefixes,
    )
    assert m2 is not None
    assert m2.tool == "claude"
    assert m2.keys == ("enter",)
    assert m2.cursor_on == "accept"

    agy_screen = (
        f"Do you trust the contents of this project?\n"
        f"{repo}\n"
        f"› 1. Yes, I trust this folder\n"
        f"2. No, exit\n"
    )
    m3 = detect_folder_trust_prompt(
        agy_screen,
        target_cwd=str(repo),
        trusted_cwd_prefixes=prefixes,
    )
    assert m3 is not None
    assert m3.tool == "agy"
    assert m3.keys == ("enter",)

    codex_screen = (
        f"Do you trust the contents of this directory?\n{repo}\n1. Yes, continue\n> 2. No, quit\n"
    )
    m4 = detect_folder_trust_prompt(
        codex_screen,
        target_cwd=str(repo),
        trusted_cwd_prefixes=prefixes,
    )
    assert m4 is not None
    assert m4.tool == "codex"
    assert m4.keys == ("up", "enter")
    assert m4.cursor_on == "reject"

    # Untrusted target_cwd -> None.
    assert (
        detect_folder_trust_prompt(
            claude_reject_cursor,
            target_cwd=str(untrusted),
            trusted_cwd_prefixes=prefixes,
        )
        is None
    )

    # Untrusted directory displayed in prompt window -> fail closed!
    sneaky_screen = claude_reject_cursor.replace(str(repo), str(untrusted))
    assert (
        detect_folder_trust_prompt(
            sneaky_screen,
            target_cwd=str(repo),
            trusted_cwd_prefixes=prefixes,
        )
        is None
    )

    # Working status -> None.
    assert (
        detect_folder_trust_prompt(
            claude_reject_cursor,
            target_cwd=str(repo),
            trusted_cwd_prefixes=prefixes,
            target_status="working",
        )
        is None
    )

    # Prose mentioning options without TUI cursor -> None.
    prose = "Quick safety check: choose\n1. Yes, I trust this folder\n2. No, exit\nwhen prompted.\n"
    assert (
        detect_folder_trust_prompt(
            prose,
            target_cwd=str(repo),
            trusted_cwd_prefixes=prefixes,
        )
        is None
    )
