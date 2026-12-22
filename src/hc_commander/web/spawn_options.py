"""Read-only spawn option aggregation and directory listing helpers for hcc-web."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from hc_commander.config import BUILTIN_INTERACTIVE_LAUNCHERS, CommanderConfig
from hc_commander.domain.models import CommanderError
from hc_commander.plugins.api import PluginRegistry
from hc_commander.web.snapshot import _fetch_live_terminals

__all__ = [
    "DEFAULT_SPAWN_ROLES",
    "format_display_path",
    "load_cwd_history",
    "load_spawn_options",
    "list_directory_entries",
]

DEFAULT_SPAWN_ROLES: tuple[str, ...] = ("lead", "worker", "review", "research", "shell")


def format_display_path(path_str: str, home_str: str | None = None) -> str:
    """Shorten paths under the user's home directory to ~/... for display labels."""
    home = home_str if home_str is not None else str(Path.home())
    if not home:
        return path_str
    if path_str == home:
        return "~"
    prefix = home.rstrip("/") + "/"
    if path_str.startswith(prefix):
        return "~/" + path_str[len(prefix) :]
    return path_str


def load_cwd_history(
    command: Sequence[str],
    *,
    limit: int = 100,
    timeout: float = 3.0,
) -> tuple[list[str], str | None]:
    """Run a configured read-only directory history command and return existing directories."""
    cmd = [str(part) for part in command if str(part)]
    if not cmd:
        return [], None
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return [], f"cwd_history_command: {type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        return [], f"cwd_history_command exited with code {proc.returncode}"

    raw_items: list[str]
    stdout = proc.stdout.strip()
    if not stdout:
        return [], None
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, list):
        raw_items = [item for item in parsed if isinstance(item, str)]
    else:
        raw_items = proc.stdout.splitlines()

    cap = max(1, min(int(limit), 500))
    seen: set[str] = set()
    result: list[str] = []
    for item in raw_items:
        cleaned = item.strip()
        if not cleaned:
            continue
        expanded = os.path.expanduser(cleaned)
        if not os.path.isabs(expanded):
            continue
        if expanded in seen:
            continue
        try:
            if not Path(expanded).is_dir():
                continue
        except OSError:
            continue
        seen.add(expanded)
        result.append(expanded)
        if len(result) >= cap:
            break
    return result, None


def load_spawn_options(
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    state_dir: Path,
    session: str | None = None,
    socket_path: str | None = None,
) -> dict[str, Any]:
    """Collect live groups, roles, launchers, and directory suggestions for the Spawn modal."""
    del state_dir  # Reserved for future read-only state overlays; keeps signature uniform.
    rows, _targets, hc_err = _fetch_live_terminals(session, socket_path)
    warnings: list[str] = []
    if hc_err:
        warnings.append(f"hc: {hc_err}")

    home_str = str(Path.home())

    group_counts: dict[str, int] = {}
    group_cwds: dict[str, list[str]] = {}
    live_roles: set[str] = set()
    active_cwd_list: list[str] = []
    active_cwd_seen: set[str] = set()

    for row in rows:
        group = str(row.get("group") or "").strip()
        role = str(row.get("role") or "").strip()
        cwd = str(row.get("cwd") or "").strip()
        is_valid_dir = False
        if cwd and os.path.isabs(cwd):
            try:
                is_valid_dir = Path(cwd).is_dir()
            except OSError:
                is_valid_dir = False
        if group:
            group_counts[group] = group_counts.get(group, 0) + 1
            cwds_for_group = group_cwds.setdefault(group, [])
            if is_valid_dir and cwd not in cwds_for_group:
                cwds_for_group.append(cwd)
        if role:
            live_roles.add(role)
        if is_valid_dir and cwd not in active_cwd_seen:
            active_cwd_seen.add(cwd)
            active_cwd_list.append(cwd)

    groups = [
        {
            "name": name,
            "live_count": group_counts[name],
            "cwds": group_cwds.get(name, []),
        }
        for name in sorted(group_counts.keys(), key=str.casefold)
    ]

    roles: list[str] = []
    seen_roles: set[str] = set()
    for candidate in (
        *DEFAULT_SPAWN_ROLES,
        *(r.strip() for r in config.web.spawn_roles if r.strip()),
        *sorted(live_roles, key=str.casefold),
    ):
        if candidate not in seen_roles:
            seen_roles.add(candidate)
            roles.append(candidate)

    launcher_names = set(BUILTIN_INTERACTIVE_LAUNCHERS.keys())
    launcher_names.update(registry.launchers.keys())
    if config.core.default_launcher:
        launcher_names.add(config.core.default_launcher)

    history_paths, hist_err = load_cwd_history(
        config.web.cwd_history_command,
        limit=config.web.cwd_history_limit,
    )
    if hist_err:
        warnings.append(hist_err)
    history_set = set(history_paths)

    cwd_history = [{"path": p, "label": format_display_path(p, home_str)} for p in history_paths]
    active_cwds = [
        {"path": p, "label": format_display_path(p, home_str)}
        for p in active_cwd_list
        if p not in history_set
    ]

    trusted_roots: list[dict[str, str]] = []
    seen_roots: set[str] = set()
    for raw_root in config.core.trusted_cwd_prefixes:
        cleaned = raw_root.strip()
        if not cleaned:
            continue
        try:
            resolved = str(Path(cleaned).expanduser().resolve())
            if resolved in seen_roots or not Path(resolved).is_dir():
                continue
        except OSError:
            continue
        seen_roots.add(resolved)
        trusted_roots.append({"path": resolved, "label": format_display_path(resolved, home_str)})

    return {
        "default_launcher": config.core.default_launcher,
        "launchers": sorted(launcher_names),
        "groups": groups,
        "roles": roles,
        "default_role": "lead",
        "home": home_str,
        "cwd_history_configured": bool(config.web.cwd_history_command),
        "cwd_history": cwd_history,
        "active_cwds": active_cwds,
        "trusted_roots": trusted_roots,
        "warnings": warnings,
    }


def list_directory_entries(
    raw_path: str | None = None,
    *,
    include_hidden: bool = False,
    limit: int = 300,
) -> dict[str, Any]:
    """Return immediate subdirectories of raw_path (or $HOME) for the directory navigator."""
    home = Path.home()
    target_input = Path(raw_path).expanduser() if raw_path else home
    target = target_input.resolve(strict=False)
    if not target.exists():
        raise CommanderError("NOT_FOUND", f"directory does not exist: {target}")
    if not target.is_dir():
        raise CommanderError("NOT_A_DIRECTORY", f"path is not a directory: {target}")

    dirs: list[tuple[str, str, bool]] = []
    try:
        with os.scandir(target) as it:
            for entry in it:
                name = entry.name
                if not include_hidden and name.startswith("."):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=True):
                        continue
                    is_link = entry.is_symlink()
                except OSError:
                    continue
                dirs.append((name, str(target / name), is_link))
    except PermissionError as exc:
        raise CommanderError("PERMISSION_DENIED", f"permission denied: {target}") from exc
    except OSError as exc:
        raise CommanderError("FS_ERROR", f"failed to list {target}: {exc}") from exc

    dirs.sort(key=lambda item: item[0].casefold())
    cap = max(1, min(int(limit), 1000))
    truncated = len(dirs) > cap
    selected = dirs[:cap]
    parent = str(target.parent) if target.parent != target else None

    return {
        "path": str(target),
        "label": format_display_path(str(target), str(home)),
        "parent": parent,
        "home": str(home),
        "entries": [
            {"name": name, "path": entry_path, "is_symlink": is_link}
            for name, entry_path, is_link in selected
        ],
        "truncated": truncated,
    }
