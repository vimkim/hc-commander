"""Generic built-in launchers, script-mode LLM invoker, and notifiers."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

from hc_commander.config import (
    BUILTIN_INTERACTIVE_LAUNCHERS,
    CommanderConfig,
    LlmLauncherSpec,
    NotifierSpec,
)
from hc_commander.domain.models import (
    EXIT_CONFIG,
    CommanderError,
    LaunchPlan,
    NotificationEvent,
    to_jsonable,
)
from hc_commander.plugins.api import Notifier, PluginRegistry

__all__ = [
    "resolve_interactive_launcher",
    "resolve_script_llm_spec",
    "build_script_llm_argv",
    "invoke_script_llm",
    "build_config_notifiers",
]


def resolve_interactive_launcher(
    name: str,
    registry: PluginRegistry,
    *,
    model: str | None = None,
    effort: str | None = None,
) -> LaunchPlan:
    """Resolve an interactive launcher via plugin hook or generic built-ins."""
    plugin = registry.launchers.get(name)
    if plugin is not None:
        cap = plugin.check_capacity(name)
        if not cap.available:
            raise CommanderError(
                "LAUNCHER_UNAVAILABLE",
                f"launcher '{name}' is unavailable: {cap.reason}",
                details=cap.metadata,
            )
        return plugin.resolve(name, model=model, effort=effort)

    base = BUILTIN_INTERACTIVE_LAUNCHERS.get(name)
    if base is None:
        raise CommanderError(
            "UNKNOWN_LAUNCHER",
            f"unknown launcher '{name}'",
            fix="Use one of: claude, codex, pi, agy, shell, or register a LauncherPlugin.",
            exit_code=EXIT_CONFIG,
        )
    argv = list(base)
    if name == "codex" and "--no-daemon" not in argv:
        argv.append("--no-daemon")
    if model and name != "shell":
        argv.extend(["--model", model])
    if effort and name == "claude":
        argv.extend(["--effort", effort])
    return LaunchPlan(argv=tuple(argv), is_shell=(name == "shell"))


def resolve_script_llm_spec(config: CommanderConfig, name: str | None = None) -> LlmLauncherSpec:
    """Resolve a script-mode (-p) LLM launcher spec, handling 'auto' detection."""
    requested = name or config.llm.check_launcher or "auto"
    if requested == "auto":
        for candidate in ("claude", "codex", "agy"):
            spec = config.llm.launchers.get(candidate)
            if spec is not None and shutil.which(spec.executable):
                return spec
        raise CommanderError(
            "NO_LLM_LAUNCHER",
            "no script-mode LLM CLI found for auto detection (tried: claude, codex, agy)",
            fix="Install claude, codex, or agy, or configure [llm.launchers.<name>].",
            exit_code=EXIT_CONFIG,
        )
    spec = config.llm.launchers.get(requested)
    if spec is None:
        raise CommanderError(
            "UNKNOWN_LLM_LAUNCHER",
            f"unknown script-mode LLM launcher '{requested}'",
            exit_code=EXIT_CONFIG,
        )
    return spec


def build_script_llm_argv(
    spec: LlmLauncherSpec,
    *,
    prompt: str,
    schema_path: Path,
    model: str | None = None,
    effort: str | None = None,
) -> list[str]:
    """Build subprocess argv for a script-mode LLM launcher."""
    chosen_model = model or spec.default_model
    chosen_effort = effort or spec.default_effort
    if spec.protocol == "claude_print":
        argv = [
            spec.executable,
            "-p",
            "--output-format",
            "json",
            "--json-schema",
            schema_path.read_text(encoding="utf-8"),
        ]
        if chosen_model:
            argv.extend(["--model", chosen_model])
        if chosen_effort:
            argv.extend(["--effort", chosen_effort])
        argv.extend(spec.extra_args)
        return argv

    if spec.protocol == "codex_exec":
        argv = [spec.executable, "exec", "--output-schema", str(schema_path)]
        if chosen_model:
            argv.extend(["--model", chosen_model])
        argv.extend(spec.extra_args)
        if not spec.stdin_prompt:
            argv.append(prompt)
        return argv

    if spec.command:
        rendered = [
            part.replace("{prompt}", prompt)
            .replace("{schema_path}", str(schema_path))
            .replace("{model}", chosen_model or "")
            .replace("{effort}", chosen_effort or "")
            for part in spec.command
        ]
        return rendered

    argv = [spec.executable, *spec.extra_args]
    if not spec.stdin_prompt:
        argv.append(prompt)
    return argv


def _extract_json_text(spec: LlmLauncherSpec, stdout: str) -> str:
    stripped = stdout.strip()
    if spec.protocol == "claude_print":
        try:
            envelope = json.loads(stripped)
        except json.JSONDecodeError:
            return stripped
        if isinstance(envelope, dict):
            if "structured_output" in envelope and envelope["structured_output"] is not None:
                return json.dumps(envelope["structured_output"])
            if isinstance(envelope.get("result"), str):
                return envelope["result"]
    return stripped


def invoke_script_llm(
    spec: LlmLauncherSpec,
    *,
    prompt: str,
    schema: dict[str, Any],
    model: str | None = None,
    effort: str | None = None,
    timeout: int = 120,
) -> str:
    """Invoke a configured script-mode LLM launcher and return raw JSON text."""
    if not shutil.which(spec.executable):
        raise CommanderError(
            "LLM_EXECUTABLE_MISSING",
            f"LLM launcher executable '{spec.executable}' not found on PATH",
            exit_code=EXIT_CONFIG,
        )
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
        json.dump(schema, tmp)
        schema_path = Path(tmp.name)
    try:
        argv = build_script_llm_argv(
            spec,
            prompt=prompt,
            schema_path=schema_path,
            model=model,
            effort=effort,
        )
        proc = subprocess.run(
            argv,
            input=prompt if spec.stdin_prompt else None,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise CommanderError(
            "LLM_TIMEOUT",
            f"LLM launcher '{spec.name}' timed out after {timeout}s",
            transient=True,
        ) from exc
    finally:
        schema_path.unlink(missing_ok=True)

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:500]
        raise CommanderError(
            "LLM_FAILED",
            f"LLM launcher '{spec.name}' exited {proc.returncode}: {detail}",
        )
    return _extract_json_text(spec, proc.stdout)


class _WebhookNotifier:
    def __init__(self, spec: NotifierSpec) -> None:
        self.name = spec.name
        self._url = spec.url
        self._headers = dict(spec.headers)

    def send(self, event: NotificationEvent) -> None:
        body = json.dumps(to_jsonable(event)).encode("utf-8")
        headers = {"Content-Type": "application/json", **self._headers}
        req = urllib.request.Request(self._url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            resp.read()


class _CommandNotifier:
    def __init__(self, spec: NotifierSpec) -> None:
        self.name = spec.name
        self._command = spec.command

    def send(self, event: NotificationEvent) -> None:
        payload = json.dumps(to_jsonable(event))
        proc = subprocess.run(
            list(self._command),
            input=payload,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"notifier command exited {proc.returncode}: {proc.stderr.strip()}")


class _DesktopNotifier:
    def __init__(self, spec: NotifierSpec) -> None:
        self.name = spec.name

    def send(self, event: NotificationEvent) -> None:
        if not shutil.which("notify-send"):
            raise RuntimeError("notify-send not found on PATH")
        subprocess.run(
            ["notify-send", event.title, event.summary],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )


def build_config_notifiers(config: CommanderConfig) -> list[Notifier]:
    """Instantiate built-in notifiers declared in config.toml."""
    out: list[Notifier] = []
    for spec in config.notifiers.values():
        if spec.kind == "webhook" and spec.url:
            out.append(_WebhookNotifier(spec))
        elif spec.kind == "command" and spec.command:
            out.append(_CommandNotifier(spec))
        elif spec.kind == "desktop":
            out.append(_DesktopNotifier(spec))
    return out
