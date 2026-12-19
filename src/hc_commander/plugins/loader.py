"""Plugin discovery via entry points and config.toml local path specs."""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import sys
from collections.abc import Callable
from typing import Any

from hc_commander.config import CommanderConfig
from hc_commander.domain.policy import RegexForbidGuard
from hc_commander.plugins.api import (
    PLUGIN_API_VERSION,
    PluginLoadDiagnostic,
    PluginRegistry,
)
from hc_commander.plugins.builtins import build_config_notifiers

__all__ = ["ENTRY_POINT_GROUP", "load_plugins"]

ENTRY_POINT_GROUP = "hc_commander.plugins"


def _is_plugin_allowed(plugin_id: str, config: CommanderConfig) -> bool:
    if plugin_id in config.plugins.disabled:
        return False
    if config.plugins.enabled:
        return plugin_id in config.plugins.enabled
    return True


def _register_plugin_instance(
    registry: PluginRegistry,
    plugin: Any,
    *,
    source: str,
    config: CommanderConfig,
) -> None:
    plugin_id = str(getattr(plugin, "id", "") or "")
    if not plugin_id:
        registry.diagnostics.append(
            PluginLoadDiagnostic(
                plugin_id=source,
                status="error",
                source=source,
                error="plugin missing non-empty 'id' attribute",
            )
        )
        return

    api_version = getattr(plugin, "api_version", None)
    if api_version != PLUGIN_API_VERSION:
        registry.diagnostics.append(
            PluginLoadDiagnostic(
                plugin_id=plugin_id,
                status="error",
                source=source,
                error=(f"unsupported api_version {api_version!r} (expected {PLUGIN_API_VERSION})"),
            )
        )
        return

    if not _is_plugin_allowed(plugin_id, config):
        registry.diagnostics.append(
            PluginLoadDiagnostic(
                plugin_id=plugin_id,
                status="skipped",
                source=source,
                error="disabled by configuration",
            )
        )
        return

    if plugin_id in registry.loaded_plugins:
        registry.diagnostics.append(
            PluginLoadDiagnostic(
                plugin_id=plugin_id,
                status="skipped",
                source=source,
                error="already loaded",
            )
        )
        return

    hooks: list[str] = []
    registry._active_hooks = hooks
    try:
        plugin.register(registry)
    except Exception as exc:
        registry.diagnostics.append(
            PluginLoadDiagnostic(
                plugin_id=plugin_id,
                status="error",
                source=source,
                error=f"{type(exc).__name__}: {exc}",
            )
        )
        return
    finally:
        registry._active_hooks = None

    registry.loaded_plugins[plugin_id] = {
        "id": plugin_id,
        "api_version": api_version,
        "source": source,
        "hooks": hooks,
    }
    registry.diagnostics.append(
        PluginLoadDiagnostic(
            plugin_id=plugin_id,
            status="loaded",
            source=source,
            hooks=tuple(hooks),
        )
    )


def _instantiate_from_object(obj: Any) -> Any:
    if isinstance(obj, Callable) and not hasattr(obj, "register"):
        return obj()
    return obj


def _load_path_spec(spec: str) -> Any:
    """Load plugin from '/path/to/dir:module.path:factory' (factory optional)."""
    parts = spec.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(
            f"invalid plugin path spec {spec!r}; expected '/path/to/dir:module.path[:factory]'"
        )
    raw_dir = os.path.expanduser(parts[0])
    module_name = parts[1]
    attr_name = parts[2] if len(parts) == 3 else "create_plugin"

    inserted = False
    if raw_dir and raw_dir not in sys.path:
        sys.path.insert(0, raw_dir)
        inserted = True
    try:
        module = importlib.import_module(module_name)
    finally:
        if inserted:
            try:
                sys.path.remove(raw_dir)
            except ValueError:
                pass
    if not hasattr(module, attr_name):
        raise AttributeError(f"module {module_name!r} has no attribute {attr_name!r}")
    return _instantiate_from_object(getattr(module, attr_name))


def load_plugins(config: CommanderConfig) -> PluginRegistry:
    """Build a PluginRegistry with built-in config hooks, entry points, and path plugins."""
    registry = PluginRegistry()

    if config.policy.forbid_send_patterns:
        registry.register_policy_guard(
            RegexForbidGuard(
                config.policy.forbid_send_patterns,
                verdict=config.policy.forbid_verdict,
            )
        )

    for notifier in build_config_notifiers(config):
        registry.register_notifier(notifier)

    # 1. Standard entry points
    try:
        eps = list(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))
    except Exception as exc:
        registry.diagnostics.append(
            PluginLoadDiagnostic(
                plugin_id="entry_points",
                status="error",
                source=ENTRY_POINT_GROUP,
                error=f"{type(exc).__name__}: {exc}",
            )
        )
        eps = []

    for ep in sorted(eps, key=lambda item: item.name):
        source = f"entry_point:{ep.name}"
        try:
            obj = ep.load()
            plugin = _instantiate_from_object(obj)
        except Exception as exc:
            registry.diagnostics.append(
                PluginLoadDiagnostic(
                    plugin_id=ep.name,
                    status="error",
                    source=source,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            continue
        _register_plugin_instance(registry, plugin, source=source, config=config)

    # 2. Local path specs from config.toml
    for spec in config.plugins.paths:
        source = f"path:{spec}"
        try:
            plugin = _load_path_spec(spec)
        except Exception as exc:
            registry.diagnostics.append(
                PluginLoadDiagnostic(
                    plugin_id=spec,
                    status="error",
                    source=source,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            continue
        _register_plugin_instance(registry, plugin, source=source, config=config)

    return registry
