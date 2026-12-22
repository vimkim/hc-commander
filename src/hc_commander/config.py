"""Configuration loading and default TOML rendering for hc-commander."""

from __future__ import annotations

import glob
import os
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from hc_commander.domain.models import EXIT_CONFIG, CommanderError

__all__ = [
    "CoreConfig",
    "LlmLauncherSpec",
    "LlmConfig",
    "NotifierSpec",
    "NotificationsConfig",
    "PluginsConfig",
    "PolicyConfig",
    "WebConfig",
    "CommanderConfig",
    "BUILTIN_SCRIPT_LAUNCHERS",
    "BUILTIN_INTERACTIVE_LAUNCHERS",
    "default_config_path",
    "default_state_dir",
    "is_within_active_hours",
    "parse_config_text",
    "load_config",
    "load_policy_fragments",
    "is_cwd_trusted",
    "render_default_config",
]


@dataclass(frozen=True)
class CoreConfig:
    """General orchestration settings."""

    max_session_agents: int = 50
    default_launcher: str = "claude"
    user_cooldown_seconds: int = 300
    max_consecutive_auto: int = 5
    decide_interval_seconds: int = 600
    event_decide_debounce_seconds: int = 15
    trusted_cwd_prefixes: tuple[str, ...] = ()


@dataclass(frozen=True)
class LlmLauncherSpec:
    """Non-interactive script-mode (-p) LLM launcher specification."""

    name: str
    protocol: str
    executable: str
    command: tuple[str, ...] = ()
    default_model: str | None = None
    default_effort: str | None = None
    extra_args: tuple[str, ...] = ()
    stdin_prompt: bool = False


@dataclass(frozen=True)
class LlmConfig:
    """Script-mode LLM launcher settings for check and auto-decider."""

    check_launcher: str = "auto"
    decider_launcher: str = "auto"
    fallback_launchers: tuple[str, ...] = ()
    decider_timeout_seconds: int = 120
    default_model: str | None = None
    default_effort: str | None = None
    launchers: dict[str, LlmLauncherSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class NotifierSpec:
    """Declarative notifier definition."""

    name: str
    kind: str  # "webhook" | "command" | "desktop"
    url: str = ""
    command: tuple[str, ...] = ()
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class NotificationsConfig:
    """Decision reminder schedule and active-hour window (local time)."""

    reminder_minutes: tuple[int, ...] = ()
    active_hours_start: int = 0
    active_hours_end: int = 24


@dataclass(frozen=True)
class PluginsConfig:
    """Plugin discovery and enable/disable controls."""

    paths: tuple[str, ...] = ()
    enabled: tuple[str, ...] = ()
    disabled: tuple[str, ...] = ()
    settings: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class PolicyConfig:
    """Declarative policy files, locale, and regex forbid patterns."""

    files: tuple[str, ...] = ()
    locale: str = "en"
    forbid_send_patterns: tuple[str, ...] = ()
    forbid_verdict: str = "deny"


@dataclass(frozen=True)
class WebConfig:
    """Web server and optional Tailscale identity authentication settings."""

    host: str = "0.0.0.0"
    port: int = 8779
    tailscale_auth: bool = False
    tailscale_allowed_users: tuple[str, ...] = ()
    trusted_proxy_ips: tuple[str, ...] = ("127.0.0.1", "::1")
    cwd_history_command: tuple[str, ...] = ()
    cwd_history_limit: int = 100
    spawn_roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class CommanderConfig:
    """Top-level parsed configuration."""

    core: CoreConfig = field(default_factory=CoreConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    notifiers: dict[str, NotifierSpec] = field(default_factory=dict)
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    plugins: PluginsConfig = field(default_factory=PluginsConfig)
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    web: WebConfig = field(default_factory=WebConfig)


BUILTIN_SCRIPT_LAUNCHERS: dict[str, LlmLauncherSpec] = {
    "claude": LlmLauncherSpec(
        name="claude",
        protocol="claude_print",
        executable="claude",
        stdin_prompt=True,
    ),
    "codex": LlmLauncherSpec(
        name="codex",
        protocol="codex_exec",
        executable="codex",
        stdin_prompt=True,
    ),
    "agy": LlmLauncherSpec(
        name="agy",
        protocol="argv_json",
        executable="agy",
        command=("agy", "--print", "{prompt}"),
        stdin_prompt=False,
    ),
}

BUILTIN_INTERACTIVE_LAUNCHERS: dict[str, tuple[str, ...]] = {
    "claude": ("claude",),
    # hc --skill requires --no-daemon so codex executes commands inside hc.
    "codex": ("codex", "--no-daemon"),
    "pi": ("pi",),
    "agy": ("agy",),
    "shell": ("/bin/sh",),
}


def default_config_path() -> Path:
    override = os.environ.get("HCC_CONFIG_PATH")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "hc-commander" / "config.toml"


def default_state_dir() -> Path:
    override = os.environ.get("HCC_STATE_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "hc-commander"


def _as_str_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise CommanderError(
            "INVALID_CONFIG",
            f"config field '{field_name}' must be a list of strings",
            exit_code=EXIT_CONFIG,
        )
    return tuple(value)


def is_within_active_hours(local_dt: datetime, start_hour: int, end_hour: int) -> bool:
    """Return True when local_dt.hour falls within [start_hour, end_hour)."""
    if start_hour == 0 and end_hour == 24:
        return True
    if start_hour == end_hour:
        return False
    hour = local_dt.hour
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


def parse_config_text(text: str, *, source: str = "<config>") -> CommanderConfig:
    """Parse TOML config text into a validated CommanderConfig."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise CommanderError(
            "INVALID_CONFIG",
            f"failed to parse config {source}: {exc}",
            exit_code=EXIT_CONFIG,
        ) from exc

    core_raw = raw.get("core", {}) or {}
    event_debounce = int(core_raw.get("event_decide_debounce_seconds", 15))
    if event_debounce < 0:
        raise CommanderError(
            "INVALID_CONFIG",
            "config field 'core.event_decide_debounce_seconds' must be >= 0",
            exit_code=EXIT_CONFIG,
        )
    core = CoreConfig(
        max_session_agents=int(core_raw.get("max_session_agents", 50)),
        default_launcher=str(core_raw.get("default_launcher", "claude")),
        user_cooldown_seconds=int(core_raw.get("user_cooldown_seconds", 300)),
        max_consecutive_auto=int(core_raw.get("max_consecutive_auto", 5)),
        decide_interval_seconds=int(core_raw.get("decide_interval_seconds", 600)),
        event_decide_debounce_seconds=event_debounce,
        trusted_cwd_prefixes=_as_str_tuple(
            core_raw.get("trusted_cwd_prefixes"), "core.trusted_cwd_prefixes"
        ),
    )

    llm_raw = raw.get("llm", {}) or {}
    launchers = dict(BUILTIN_SCRIPT_LAUNCHERS)
    custom_launchers = llm_raw.get("launchers", {}) or {}
    for name, spec_raw in custom_launchers.items():
        if not isinstance(spec_raw, dict):
            raise CommanderError(
                "INVALID_CONFIG",
                f"llm.launchers.{name} must be a table",
                exit_code=EXIT_CONFIG,
            )
        protocol = str(spec_raw.get("protocol", "argv_json"))
        executable = str(spec_raw.get("executable", name))
        launchers[name] = LlmLauncherSpec(
            name=name,
            protocol=protocol,
            executable=executable,
            command=_as_str_tuple(spec_raw.get("command"), f"llm.launchers.{name}.command"),
            default_model=spec_raw.get("default_model"),
            default_effort=spec_raw.get("default_effort"),
            extra_args=_as_str_tuple(
                spec_raw.get("extra_args"), f"llm.launchers.{name}.extra_args"
            ),
            stdin_prompt=bool(spec_raw.get("stdin_prompt", protocol != "argv_json")),
        )

    llm = LlmConfig(
        check_launcher=str(llm_raw.get("check_launcher", "auto")),
        decider_launcher=str(llm_raw.get("decider_launcher", "auto")),
        fallback_launchers=_as_str_tuple(
            llm_raw.get("fallback_launchers"), "llm.fallback_launchers"
        ),
        decider_timeout_seconds=int(llm_raw.get("decider_timeout_seconds", 120)),
        default_model=llm_raw.get("default_model"),
        default_effort=llm_raw.get("default_effort"),
        launchers=launchers,
    )

    notifiers: dict[str, NotifierSpec] = {}
    for name, spec_raw in (raw.get("notifiers", {}) or {}).items():
        if not isinstance(spec_raw, dict):
            raise CommanderError(
                "INVALID_CONFIG",
                f"notifiers.{name} must be a table",
                exit_code=EXIT_CONFIG,
            )
        kind = str(spec_raw.get("kind", "command"))
        headers_raw = spec_raw.get("headers", {}) or {}
        notifiers[name] = NotifierSpec(
            name=name,
            kind=kind,
            url=str(spec_raw.get("url", "")),
            command=_as_str_tuple(spec_raw.get("command"), f"notifiers.{name}.command"),
            headers={str(k): str(v) for k, v in headers_raw.items()},
        )

    notif_raw = raw.get("notifications", {}) or {}
    raw_reminders = notif_raw.get("reminder_minutes", [])
    if raw_reminders is None:
        raw_reminders = []
    if not isinstance(raw_reminders, list) or not all(
        isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in raw_reminders
    ):
        raise CommanderError(
            "INVALID_CONFIG",
            "config field 'notifications.reminder_minutes' must be a list of positive integers",
            exit_code=EXIT_CONFIG,
        )
    active_start = int(notif_raw.get("active_hours_start", 0))
    active_end = int(notif_raw.get("active_hours_end", 24))
    if not (0 <= active_start <= 23):
        raise CommanderError(
            "INVALID_CONFIG",
            "config field 'notifications.active_hours_start' must be in 0..23",
            exit_code=EXIT_CONFIG,
        )
    if not (1 <= active_end <= 24):
        raise CommanderError(
            "INVALID_CONFIG",
            "config field 'notifications.active_hours_end' must be in 1..24",
            exit_code=EXIT_CONFIG,
        )
    notifications = NotificationsConfig(
        reminder_minutes=tuple(sorted(set(raw_reminders))),
        active_hours_start=active_start,
        active_hours_end=active_end,
    )

    plugins_raw = raw.get("plugins", {}) or {}
    settings_raw = plugins_raw.get("settings", {}) or {}
    plugins = PluginsConfig(
        paths=_as_str_tuple(plugins_raw.get("paths"), "plugins.paths"),
        enabled=_as_str_tuple(plugins_raw.get("enabled"), "plugins.enabled"),
        disabled=_as_str_tuple(plugins_raw.get("disabled"), "plugins.disabled"),
        settings={str(k): dict(v) for k, v in settings_raw.items() if isinstance(v, dict)},
    )

    policy_raw = raw.get("policy", {}) or {}
    policy = PolicyConfig(
        files=_as_str_tuple(policy_raw.get("files"), "policy.files"),
        locale=str(policy_raw.get("locale", "en")),
        forbid_send_patterns=_as_str_tuple(
            policy_raw.get("forbid_send_patterns"), "policy.forbid_send_patterns"
        ),
        forbid_verdict=str(policy_raw.get("forbid_verdict", "deny")),
    )

    web_raw = raw.get("web", {}) or {}
    raw_proxies = web_raw.get("trusted_proxy_ips")
    trusted_proxies = (
        ("127.0.0.1", "::1")
        if raw_proxies is None
        else _as_str_tuple(raw_proxies, "web.trusted_proxy_ips")
    )
    cwd_history_limit = int(web_raw.get("cwd_history_limit", 100))
    if cwd_history_limit < 1:
        raise CommanderError(
            "INVALID_CONFIG",
            "config field 'web.cwd_history_limit' must be at least 1",
            exit_code=EXIT_CONFIG,
        )
    web = WebConfig(
        host=str(web_raw.get("host", "0.0.0.0")),
        port=int(web_raw.get("port", 8779)),
        tailscale_auth=bool(web_raw.get("tailscale_auth", False)),
        tailscale_allowed_users=_as_str_tuple(
            web_raw.get("tailscale_allowed_users"), "web.tailscale_allowed_users"
        ),
        trusted_proxy_ips=trusted_proxies,
        cwd_history_command=_as_str_tuple(
            web_raw.get("cwd_history_command"), "web.cwd_history_command"
        ),
        cwd_history_limit=cwd_history_limit,
        spawn_roles=_as_str_tuple(web_raw.get("spawn_roles"), "web.spawn_roles"),
    )

    return CommanderConfig(
        core=core,
        llm=llm,
        notifiers=notifiers,
        notifications=notifications,
        plugins=plugins,
        policy=policy,
        web=web,
    )


def load_config(path: Path | None = None) -> CommanderConfig:
    """Load config from path or return defaults when the file does not exist."""
    cfg_path = path if path is not None else default_config_path()
    if not cfg_path.exists():
        return CommanderConfig(llm=LlmConfig(launchers=dict(BUILTIN_SCRIPT_LAUNCHERS)))
    try:
        text = cfg_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CommanderError(
            "CONFIG_READ_FAILED",
            f"failed to read config {cfg_path}: {exc}",
            exit_code=EXIT_CONFIG,
        ) from exc
    return parse_config_text(text, source=str(cfg_path))


def load_policy_fragments(config: CommanderConfig) -> list[str]:
    """Expand policy.files globs in sorted order and return non-empty contents."""
    fragments: list[str] = []
    seen: set[Path] = set()
    for pattern in config.policy.files:
        expanded = os.path.expanduser(pattern)
        matches = sorted(glob.glob(expanded))
        for raw_path in matches:
            p = Path(raw_path).resolve()
            if p in seen or not p.is_file():
                continue
            seen.add(p)
            content = p.read_text(encoding="utf-8").strip()
            if content:
                fragments.append(content)
    return fragments


def is_cwd_trusted(cwd: str, prefixes: Sequence[str]) -> bool:
    """Return True when resolved cwd falls under at least one configured prefix."""
    if not prefixes:
        return False
    target = Path(cwd).expanduser().resolve()
    for raw in prefixes:
        cleaned = raw.strip()
        if not cleaned:
            continue
        base = Path(cleaned).expanduser().resolve()
        if target.is_relative_to(base):
            return True
    return False


def render_default_config() -> str:
    """Render a clean default config.toml for `hcc config init`."""
    return """# hc-commander configuration
# Override path with HCC_CONFIG_PATH.

[core]
max_session_agents = 50
default_launcher = "claude"
user_cooldown_seconds = 300
max_consecutive_auto = 5
decide_interval_seconds = 600
event_decide_debounce_seconds = 15
# trusted_cwd_prefixes = []

# [notifications]
# reminder_minutes = [30, 60]
# active_hours_start = 10
# active_hours_end = 22

[llm]
# "auto" tries: claude -> codex -> agy
check_launcher = "auto"
decider_launcher = "auto"
fallback_launchers = []
decider_timeout_seconds = 120

# Example wrapper using claude_print protocol with a command prefix:
# [llm.launchers.claude-wrap]
# protocol = "claude_print"
# executable = "my-wrapper"
# command = ["my-wrapper", "--"]
# default_model = "sonnet"
# default_effort = "low"
# stdin_prompt = true

# Example custom script-mode launcher:
# [llm.launchers.custom]
# protocol = "argv_json"
# executable = "my-llm-cli"
# command = ["my-llm-cli", "-p", "{prompt}", "--json-schema", "{schema_path}"]
# stdin_prompt = false

[policy]
locale = "en"
files = []
forbid_send_patterns = []
forbid_verdict = "deny"

[plugins]
paths = []
enabled = []
disabled = []

[web]
host = "0.0.0.0"
port = 8779
# tailscale_auth = false
# tailscale_allowed_users = []
# trusted_proxy_ips = ["127.0.0.1", "::1"]
# cwd_history_command = ["zoxide", "query", "-l"]
# cwd_history_limit = 100
# spawn_roles = []
"""
