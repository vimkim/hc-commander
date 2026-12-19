"""CLI subcommands for plugin and config inspection."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from hc_commander.config import (
    CommanderConfig,
    default_config_path,
    render_default_config,
)
from hc_commander.domain.models import CommanderError, to_jsonable
from hc_commander.plugins.api import PLUGIN_API_VERSION, PluginRegistry
from hc_commander.runtime.ops import collect_signals
from hc_commander.transport.hc_client import HcClient

__all__ = ["register_plugin_commands", "dispatch_plugin", "dispatch_config"]


def register_plugin_commands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    common: argparse.ArgumentParser,
) -> None:
    p_plugin = subparsers.add_parser("plugin", help="Inspect loaded plugins and diagnostics")
    ps = p_plugin.add_subparsers(dest="plugin_cmd", required=True)
    ps.add_parser("list", parents=[common], help="List loaded plugins")
    ps.add_parser("doctor", parents=[common], help="Check plugin loading diagnostics")
    ps.add_parser("signals", parents=[common], help="Run SignalProvider plugins once")

    p_config = subparsers.add_parser("config", help="Initialize or show configuration")
    cs = p_config.add_subparsers(dest="config_cmd", required=True)
    p_init = cs.add_parser("init", parents=[common], help="Write default config.toml")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config.toml")
    cs.add_parser("show", parents=[common], help="Print resolved configuration")


def dispatch_plugin(
    args: argparse.Namespace,
    *,
    registry: PluginRegistry,
    client_factory: Any,
) -> tuple[str, Any]:
    if args.plugin_cmd == "list":
        return "plugin_list", {
            "api_version": PLUGIN_API_VERSION,
            "plugins": list(registry.loaded_plugins.values()),
            "builtin_guards": [getattr(g, "guard_id", "") for g in registry.guards],
            "notifiers": sorted(registry.notifiers.keys()),
            "provisioners": sorted(registry.provisioners.keys()),
        }

    if args.plugin_cmd == "doctor":
        diags = [to_jsonable(d) for d in registry.diagnostics]
        errors = [d for d in diags if d["status"] == "error"]
        return "plugin_doctor", {
            "api_version": PLUGIN_API_VERSION,
            "healthy": len(errors) == 0,
            "error_count": len(errors),
            "diagnostics": diags,
        }

    with client_factory() as client:
        assert isinstance(client, HcClient)
        targets = client.list_terminals(all=False)
        entries, banners, warnings = collect_signals(registry, targets)
    return "plugin_signals", {
        "entries": to_jsonable(entries),
        "banners": banners,
        "warnings": warnings,
    }


def dispatch_config(
    args: argparse.Namespace,
    *,
    config: CommanderConfig,
    config_path: Path | None,
) -> tuple[str, Any]:
    target_path = config_path if config_path is not None else default_config_path()
    if args.config_cmd == "init":
        if target_path.exists() and not args.force:
            raise CommanderError(
                "CONFIG_EXISTS",
                f"config already exists at {target_path}",
                fix="Pass --force to overwrite it.",
            )
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(render_default_config(), encoding="utf-8")
        return "config_init", {"path": str(target_path), "created": True}

    return "config_show", {
        "path": str(target_path),
        "exists": target_path.exists(),
        "config": to_jsonable(config),
    }
