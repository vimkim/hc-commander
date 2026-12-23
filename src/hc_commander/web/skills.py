"""Read-only discovery and YAML frontmatter parsing for agent SKILL.md files."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hc_commander.domain.models import CommanderError
from hc_commander.transport.hc_client import HcClient

__all__ = [
    "SkillInfo",
    "clear_skill_cache",
    "discover_skills",
    "parse_skill_frontmatter",
    "resolve_terminal_cwd",
]

_MAX_SKILL_BYTES = 64 * 1024
_MAX_DESCRIPTION_CHARS = 400
_TOP_LEVEL_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:(.*)$")
_BLOCK_SCALAR_RE = re.compile(r"^([|>])([+-]?)(?:\d*)\s*(?:#.*)?$")

_CACHE_LOCK = threading.Lock()
# path_str -> (mtime_ns, size, parsed_frontmatter)
_FILE_CACHE: dict[str, tuple[int, int, dict[str, str]]] = {}


@dataclass(frozen=True)
class SkillInfo:
    """Metadata for a single discovered slash-command skill."""

    name: str
    description: str = ""
    argument_hint: str = ""
    source: str = ""
    disable_model_invocation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "argument_hint": self.argument_hint,
            "source": self.source,
            "disable_model_invocation": self.disable_model_invocation,
        }


def clear_skill_cache() -> None:
    """Clear the in-memory skill frontmatter cache (primarily for tests)."""
    with _CACHE_LOCK:
        _FILE_CACHE.clear()


def _unquote_yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        inner = value[1:-1]
        out: list[str] = []
        i = 0
        length = len(inner)
        while i < length:
            ch = inner[i]
            if ch == "\\" and i + 1 < length:
                nxt = inner[i + 1]
                if nxt == "n":
                    out.append("\n")
                elif nxt == "r":
                    out.append("\r")
                elif nxt == "t":
                    out.append("\t")
                elif nxt in ('"', "\\", "/"):
                    out.append(nxt)
                else:
                    out.append("\\" + nxt)
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)
    return value


def _normalize_whitespace(value: str, *, max_chars: int = _MAX_DESCRIPTION_CHARS) -> str:
    collapsed = " ".join(value.split())
    if len(collapsed) > max_chars:
        return collapsed[: max_chars - 3].rstrip() + "..."
    return collapsed


def parse_skill_frontmatter(text: str) -> dict[str, str]:
    """Safely parse top-level YAML frontmatter fields from a SKILL.md document.

    Uses Python standard library only (no PyYAML). Supports unquoted, single-quoted,
    double-quoted, plain multiline continuation, and folded/literal (`>` / `|`) block
    scalars while ignoring nested mapping blocks.
    """
    if not text:
        return {}
    cleaned = text.lstrip("\ufeff")
    lines = cleaned.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}

    fm_lines: list[str] = []
    closed = False
    for line in lines[1:]:
        stripped = line.strip()
        if stripped in ("---", "..."):
            closed = True
            break
        fm_lines.append(line)
    if not closed:
        return {}

    fields: dict[str, str] = {}
    i = 0
    total = len(fm_lines)
    while i < total:
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        # Only parse top-level keys (column 0). Nested keys are skipped.
        if line[0].isspace():
            i += 1
            continue
        match = _TOP_LEVEL_KEY_RE.match(line)
        if not match:
            i += 1
            continue

        key = match.group(1).strip().lower()
        rest = match.group(2).strip()
        i += 1

        block_match = _BLOCK_SCALAR_RE.match(rest)
        if block_match:
            style = block_match.group(1)
            block_lines: list[str] = []
            block_indent: int | None = None
            while i < total:
                cur = fm_lines[i]
                if not cur.strip():
                    block_lines.append("")
                    i += 1
                    continue
                indent = len(cur) - len(cur.lstrip(" \t"))
                if indent == 0:
                    break
                if block_indent is None:
                    block_indent = indent
                block_lines.append(cur[min(indent, block_indent) :])
                i += 1
            if style == ">":
                fields[key] = _fold_block_lines(block_lines)
            else:
                fields[key] = "\n".join(block_lines).strip()
            continue

        if rest == "":
            # Could be a nested mapping/list (ignored) or indented multiline plain scalar.
            scalar_parts: list[str] = []
            is_nested_struct = False
            while i < total:
                cur = fm_lines[i]
                if not cur.strip():
                    i += 1
                    continue
                if not cur[0].isspace():
                    break
                cur_stripped = cur.strip()
                if cur_stripped.startswith("- ") or _TOP_LEVEL_KEY_RE.match(cur_stripped):
                    is_nested_struct = True
                if not is_nested_struct:
                    scalar_parts.append(cur_stripped)
                i += 1
            if not is_nested_struct and scalar_parts:
                fields[key] = " ".join(scalar_parts)
            continue

        # Single-line scalar, possibly followed by indented plain continuation lines.
        if rest[0] in ("'", '"'):
            fields[key] = _unquote_yaml_scalar(rest)
            continue

        parts = [rest]
        while i < total:
            cur = fm_lines[i]
            if not cur.strip():
                break
            if not cur[0].isspace():
                break
            parts.append(cur.strip())
            i += 1
        fields[key] = " ".join(parts).strip()

    result: dict[str, str] = {}
    if "name" in fields and fields["name"].strip():
        result["name"] = fields["name"].strip()
    if "description" in fields and fields["description"].strip():
        result["description"] = _normalize_whitespace(fields["description"])
    arg_hint = fields.get("argument-hint") or fields.get("argument_hint") or ""
    if arg_hint.strip():
        result["argument_hint"] = _normalize_whitespace(arg_hint, max_chars=160)
    raw_dmi = (
        fields.get("disable-model-invocation") or fields.get("disable_model_invocation") or ""
    ).strip()
    if raw_dmi.lower() in ("true", "yes", "1"):
        result["disable_model_invocation"] = "true"
    return result


def _fold_block_lines(lines: list[str]) -> str:
    paragraphs: list[str] = []
    current: list[str] = []
    for line in lines:
        if not line.strip():
            if current:
                paragraphs.append(" ".join(current))
                current = []
        else:
            current.append(line.strip())
    if current:
        paragraphs.append(" ".join(current))
    return "\n".join(paragraphs).strip()


def _read_skill_frontmatter_cached(skill_md: Path) -> dict[str, str] | None:
    try:
        st = skill_md.stat()
    except OSError:
        return None
    if not skill_md.is_file():
        return None
    cache_key = str(skill_md)
    mtime_ns = st.st_mtime_ns
    size = st.st_size
    with _CACHE_LOCK:
        cached = _FILE_CACHE.get(cache_key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]
    try:
        with skill_md.open("rb") as fh:
            raw = fh.read(_MAX_SKILL_BYTES)
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return None
    parsed = parse_skill_frontmatter(text)
    with _CACHE_LOCK:
        _FILE_CACHE[cache_key] = (mtime_ns, size, parsed)
    return parsed


def _scan_skills_dir(skills_dir: Path, source: str) -> list[SkillInfo]:
    try:
        if not skills_dir.is_dir():
            return []
        children = sorted(skills_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []

    found: list[SkillInfo] = []
    for child in children:
        try:
            if not child.is_dir():
                continue
            skill_md = child / "SKILL.md"
            fm = _read_skill_frontmatter_cached(skill_md)
        except OSError:
            continue
        if fm is None:
            continue
        name = (fm.get("name") or child.name).strip()
        if not name or any(ch.isspace() for ch in name):
            continue
        found.append(
            SkillInfo(
                name=name,
                description=fm.get("description", ""),
                argument_hint=fm.get("argument_hint", ""),
                source=source,
                disable_model_invocation=fm.get("disable_model_invocation") == "true",
            )
        )
    return found


def resolve_terminal_cwd(
    terminal_key: str,
    *,
    session: str | None = None,
    socket_path: str | None = None,
) -> str | None:
    """Resolve a live terminal's cwd via HcClient, failing open to None."""
    key = terminal_key.strip()
    if not key:
        return None
    try:
        with HcClient(session=session, socket_path=socket_path, timeout=2.0) as client:
            address = key
            if ":" in key:
                core_part, tail = key.split(":", 1)
                if not client.core_id or core_part == client.core_id:
                    address = tail
            target = client.get_terminal(address)
            return target.cwd or None
    except (CommanderError, OSError):
        return None


def discover_skills(
    *,
    cwd: str | Path | None = None,
    terminal_key: str | None = None,
    session: str | None = None,
    socket_path: str | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Discover available SKILL.md entries from project-local and user directories.

    Precedence (highest first):
      1. `<cwd>/.agents/skills/*/SKILL.md`
      2. `<cwd>/.claude/skills/*/SKILL.md`
      3. `~/.agents/skills/*/SKILL.md`
      4. `~/.claude/skills/*/SKILL.md`

    Deduplicates by skill name (case-insensitive) so project-local skills override
    user-level skills of the same name.
    """
    resolved_cwd: Path | None = None
    raw_cwd = str(cwd).strip() if cwd is not None else ""
    if not raw_cwd and terminal_key:
        raw_cwd = resolve_terminal_cwd(terminal_key, session=session, socket_path=socket_path) or ""
    if raw_cwd:
        try:
            candidate = Path(raw_cwd).expanduser()
            if candidate.is_dir():
                resolved_cwd = candidate
        except OSError:
            resolved_cwd = None

    home_dir = home if home is not None else Path.home()
    candidates: list[tuple[Path, str]] = []
    if resolved_cwd is not None:
        candidates.append((resolved_cwd / ".agents" / "skills", "project:.agents"))
        candidates.append((resolved_cwd / ".claude" / "skills", "project:.claude"))
    candidates.append((home_dir / ".agents" / "skills", "user:.agents"))
    candidates.append((home_dir / ".claude" / "skills", "user:.claude"))

    seen_dirs: set[Path] = set()
    by_name: dict[str, SkillInfo] = {}
    for skills_dir, source in candidates:
        try:
            real_dir = skills_dir.resolve(strict=True)
        except OSError:
            continue
        if real_dir in seen_dirs:
            continue
        seen_dirs.add(real_dir)
        for info in _scan_skills_dir(skills_dir, source):
            dedupe_key = info.name.lower()
            if dedupe_key not in by_name:
                by_name[dedupe_key] = info

    ordered = sorted(by_name.values(), key=lambda item: item.name.lower())
    return {"skills": [item.to_dict() for item in ordered]}
