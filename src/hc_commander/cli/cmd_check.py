"""CLI subcommands for digest and check."""

from __future__ import annotations

import argparse
from typing import Any

from hc_commander.config import CommanderConfig
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime.check import run_check, run_digest
from hc_commander.store.repo import StateRepo
from hc_commander.transport.hc_client import HcClient

__all__ = ["register_check_commands", "dispatch_check"]


def register_check_commands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    common: argparse.ArgumentParser,
) -> None:
    p_digest = subparsers.add_parser("digest", parents=[common], help="Show terminal delta digest")
    p_digest.add_argument("--scope", default="default", help="Cursor scope name")
    p_digest.add_argument("--since-last", action="store_true", help="Compare to committed cursor")
    p_digest.add_argument("--no-advance", action="store_true", help="Do not advance cursor")
    p_digest.add_argument("--managed", action="store_true", help="Only hcc-managed terminals")

    p_check = subparsers.add_parser(
        "check", parents=[common], help="Two-phase delta brief (0-token fast path + 1-shot LLM)"
    )
    p_check.add_argument("--scope", default="default", help="Cursor scope name")
    p_check.add_argument("--dry-run", action="store_true", help="Preview prompt without LLM call")
    p_check.add_argument("--no-advance", action="store_true", help="Do not advance cursor")
    p_check.add_argument("--managed", action="store_true", help="Only hcc-managed terminals")
    p_check.add_argument("--launcher", help="Script-mode LLM launcher override")
    p_check.add_argument("--model", help="Optional model override")
    p_check.add_argument("--effort", help="Optional effort override")
    p_check.add_argument("--timeout", type=int, help="LLM timeout in seconds")


def dispatch_check(
    args: argparse.Namespace,
    *,
    client: HcClient,
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
) -> tuple[str, Any]:
    if args.command == "digest":
        return "digest", run_digest(
            client,
            repo,
            scope=args.scope,
            since_last=args.since_last,
            no_advance=args.no_advance,
            managed_only=args.managed,
        )
    return "check", run_check(
        client,
        repo,
        config,
        registry,
        scope=args.scope,
        dry_run=args.dry_run,
        no_advance=args.no_advance,
        managed_only=args.managed,
        launcher=args.launcher,
        model=args.model,
        effort=args.effort,
        timeout=args.timeout,
    )
