"""Folder-trust pre-configuration and zero-token TUI prompt detection."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from hc_commander.config import is_cwd_trusted

__all__ = [
    "FolderTrustMatch",
    "collect_trusted_cwd_paths",
    "inject_agy_trust_args",
    "inject_codex_trust_args",
    "resolve_claude_state_path",
    "ensure_claude_trusted_cwd",
    "detect_folder_trust_prompt",
]

_HEADER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("agy", re.compile(r"Do you trust the contents of this project\?", re.IGNORECASE)),
    (
        "codex",
        re.compile(
            r"(?:Do you trust the contents of this directory\?"
            r"|trust the contents of this directory)",
            re.IGNORECASE,
        ),
    ),
    (
        "claude",
        re.compile(
            r"(?:Quick safety check:|Do you trust the files in this folder|"
            r"Accessing workspace:|Add and trust this folder\?)",
            re.IGNORECASE,
        ),
    ),
)

_OPTION_LINE_RE = re.compile(r"^(?P<cursor>[❯›▸>])?\s*(?:(?P<num>\d+)\.\s*)?(?P<body>.+)$")
_POSITIVE_BODY_RE = re.compile(
    r"^(?:Yes,\s*I\s+trust\s+this\s+folder\b|Yes,\s*continue\b)",
    re.IGNORECASE,
)
_NEGATIVE_BODY_RE = re.compile(
    r"^(?:No,\s*(?:exit|quit|don't\s+trust)\b|Exit\b)",
    re.IGNORECASE,
)
_PATH_TOKEN_RE = re.compile(r"(?:^|[\s`\"'(\[=:])((?:~/|/)[A-Za-z0-9._/@+\-]+)")


@dataclass(frozen=True)
class FolderTrustMatch:
    """Matched folder-trust TUI prompt and the keys required to accept it."""

    tool: str
    keys: tuple[str, ...]
    cursor_on: str
    matched_path: str = ""


def _normalize_display_path(raw: str) -> str:
    expanded = os.path.expanduser(raw.strip())
    if len(expanded) > 1:
        expanded = expanded.rstrip("/")
    return expanded


def collect_trusted_cwd_paths(cwd: str, canonical_cwd: str | None = None) -> list[str]:
    """Return deduplicated [expanded, canonical] path strings for a trusted cwd."""
    expanded = _normalize_display_path(cwd)
    if canonical_cwd is not None:
        canonical = _normalize_display_path(canonical_cwd)
    else:
        canonical = str(Path(expanded).resolve())
    paths: list[str] = []
    for candidate in (expanded, canonical):
        if candidate and candidate not in paths:
            paths.append(candidate)
    return paths


def inject_agy_trust_args(
    argv: Sequence[str],
    cwd: str,
    canonical_cwd: str | None = None,
) -> list[str]:
    """Append session-only trustedWorkspaces --settings for agy unless already present."""
    out = list(argv)
    if any(arg == "--settings" or arg.startswith("--settings=") for arg in out):
        return out
    paths = collect_trusted_cwd_paths(cwd, canonical_cwd)
    out.extend(["--settings", json.dumps({"trustedWorkspaces": paths}, separators=(",", ":"))])
    return out


def _existing_codex_config_overrides(argv: Sequence[str]) -> set[str]:
    overrides: set[str] = set()
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-c", "--config") and i + 1 < len(argv):
            overrides.add(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--config="):
            overrides.add(arg.split("=", 1)[1])
        i += 1
    return overrides


def inject_codex_trust_args(
    argv: Sequence[str],
    cwd: str,
    canonical_cwd: str | None = None,
) -> list[str]:
    """Append `-c projects."<path>".trust_level="trusted"` overrides for codex."""
    out = list(argv)
    existing = _existing_codex_config_overrides(out)
    for path in collect_trusted_cwd_paths(cwd, canonical_cwd):
        prefix = f"projects.{json.dumps(path)}.trust_level="
        if any(item.startswith(prefix) for item in existing):
            continue
        override = f'{prefix}"trusted"'
        out.extend(["-c", override])
        existing.add(override)
    return out


def resolve_claude_state_path(
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the .claude.json path honoring CLAUDE_CONFIG_DIR when non-empty."""
    if env is not None and "CLAUDE_CONFIG_DIR" in env:
        cfg_dir = str(env["CLAUDE_CONFIG_DIR"]).strip()
    else:
        cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if cfg_dir:
        return Path(cfg_dir).expanduser() / ".claude.json"
    base_home = home if home is not None else Path.home()
    return base_home / ".claude.json"


def ensure_claude_trusted_cwd(
    cwd: str,
    *,
    canonical_cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> bool:
    """Idempotently mark cwd trusted in .claude.json under a private file lock."""
    state_path = resolve_claude_state_path(env=env, home=home)
    paths = collect_trusted_cwd_paths(cwd, canonical_cwd)
    if not paths:
        return False

    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.parent / f"{state_path.name}.hcc.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with os.fdopen(lock_fd, "a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                existed = state_path.exists()
                mode = stat.S_IMODE(state_path.stat().st_mode) if existed else 0o600
                if existed:
                    try:
                        data = json.loads(state_path.read_text(encoding="utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        return False
                    if not isinstance(data, dict):
                        return False
                else:
                    data = {}

                projects = data.get("projects")
                if projects is None:
                    projects = {}
                    data["projects"] = projects
                elif not isinstance(projects, dict):
                    return False

                changed = False
                for path in paths:
                    entry = projects.get(path)
                    if entry is None:
                        projects[path] = {"hasTrustDialogAccepted": True}
                        changed = True
                    elif (
                        isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is not True
                    ):
                        entry["hasTrustDialogAccepted"] = True
                        changed = True

                if not changed:
                    return False

                tmp_path: str | None = None
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="w",
                        encoding="utf-8",
                        dir=state_path.parent,
                        prefix=f".{state_path.name}.",
                        delete=False,
                    ) as tmp_fh:
                        tmp_path = tmp_fh.name
                        tmp_fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
                        tmp_fh.flush()
                        os.fsync(tmp_fh.fileno())
                    os.chmod(tmp_path, mode)
                    os.replace(tmp_path, state_path)
                    tmp_path = None
                finally:
                    if tmp_path is not None and os.path.exists(tmp_path):
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                return True
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        raise


def detect_folder_trust_prompt(
    screen_tail: str,
    *,
    target_cwd: str,
    trusted_cwd_prefixes: Sequence[str],
    target_status: str = "",
    target_turn: int = 0,
) -> FolderTrustMatch | None:
    """Strictly detect a folder-trust TUI prompt for a trusted target_cwd."""
    del target_turn  # Reserved for future turn-aware filtering.
    if not trusted_cwd_prefixes or not target_cwd or target_status == "working":
        return None
    if not is_cwd_trusted(target_cwd, trusted_cwd_prefixes):
        return None

    tail_lines = [line.strip() for line in screen_tail.splitlines() if line.strip()][-20:]
    if not tail_lines:
        return None

    header_idx: int | None = None
    header_tool = ""
    for idx, line in enumerate(tail_lines):
        for tool_name, pattern in _HEADER_PATTERNS:
            if pattern.search(line):
                header_idx = idx
                header_tool = tool_name
                break
    if header_idx is None:
        return None

    search_start = max(header_idx, len(tail_lines) - 12)
    parsed_options: list[tuple[int, bool, str | None, str]] = []
    for idx in range(search_start, len(tail_lines)):
        m = _OPTION_LINE_RE.match(tail_lines[idx])
        if not m:
            continue
        cursor = m.group("cursor") is not None
        num = m.group("num")
        body = m.group("body").strip()
        parsed_options.append((idx, cursor, num, body))

    pos_entry: tuple[int, bool, str | None, str] | None = None
    neg_entry: tuple[int, bool, str | None, str] | None = None
    for item in parsed_options:
        if pos_entry is None and _POSITIVE_BODY_RE.search(item[3]):
            pos_entry = item
        elif pos_entry is not None and _NEGATIVE_BODY_RE.search(item[3]):
            neg_entry = item
            break

    if pos_entry is None or neg_entry is None:
        return None

    pos_idx, pos_cursor, _, pos_body = pos_entry
    neg_idx, neg_cursor, _, _ = neg_entry
    if not (pos_idx < neg_idx and (neg_idx - pos_idx) <= 3):
        return None

    for idx in range(pos_idx + 1, neg_idx):
        m = _OPTION_LINE_RE.match(tail_lines[idx])
        if m and m.group("num") is not None:
            return None

    if pos_cursor == neg_cursor:
        return None

    if pos_cursor:
        keys: tuple[str, ...] = ("enter",)
        cursor_on = "accept"
    else:
        keys = ("up", "enter")
        cursor_on = "reject"

    # Fail closed if any existing directory shown in the prompt window is untrusted.
    window_start = max(0, header_idx - 2)
    matched_path = ""
    for line in tail_lines[window_start : pos_idx + 1]:
        for match in _PATH_TOKEN_RE.finditer(line):
            raw_token = match.group(1).rstrip(".,:;'\"`)]")
            if not raw_token:
                continue
            try:
                candidate = Path(raw_token).expanduser()
                if candidate.exists() and candidate.is_dir():
                    if not is_cwd_trusted(str(candidate), trusted_cwd_prefixes):
                        return None
                    if not matched_path:
                        matched_path = str(candidate.resolve())
            except OSError:
                continue

    if not matched_path:
        matched_path = str(Path(target_cwd).expanduser().resolve())

    if header_tool == "agy":
        tool = "agy"
    elif header_tool == "codex" or re.match(r"^Yes,\s*continue\b", pos_body, re.IGNORECASE):
        tool = "codex"
    else:
        tool = "claude"

    return FolderTrustMatch(
        tool=tool,
        keys=keys,
        cursor_on=cursor_on,
        matched_path=matched_path,
    )
