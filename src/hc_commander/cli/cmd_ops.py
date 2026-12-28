"""CLI subcommands for status, find, spawn, send, read, wait, close, and handoff."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from hc_commander.config import CommanderConfig
from hc_commander.domain.keys import VALID_KEYS_IF_STATUSES
from hc_commander.domain.models import EXIT_USAGE, CommanderError, to_jsonable
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime.ops import (
    close_target,
    find_targets,
    get_status,
    handoff_read,
    handoff_write,
    keys_target,
    send_target,
    spawn_target,
)
from hc_commander.store.repo import StateRepo
from hc_commander.transport.hc_client import HcClient

__all__ = ["register_ops_commands", "dispatch_ops"]


def _parse_kv_labels(raw: list[str] | None) -> dict[str, str]:
    labels: dict[str, str] = {}
    for item in raw or []:
        if "=" not in item:
            raise CommanderError(
                "INVALID_LABEL",
                f"invalid label {item!r}; expected key=value",
                exit_code=EXIT_USAGE,
            )
        key, val = item.split("=", 1)
        if not key:
            raise CommanderError(
                "INVALID_LABEL",
                f"invalid label {item!r}; key cannot be empty",
                exit_code=EXIT_USAGE,
            )
        labels[key] = val
    return labels


def _read_text_arg(value: str | None) -> str:
    if value is None or value == "-":
        return sys.stdin.read()
    return value


def register_ops_commands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    common: argparse.ArgumentParser,
) -> None:
    p_status = subparsers.add_parser("status", parents=[common], help="List terminal statuses")
    p_status.add_argument("--managed", action="store_true", help="Show hcc-managed terminals only")
    p_status.add_argument("--group", help="Filter by hcc.group label")
    p_status.add_argument("--all", action="store_true", help="Include finished terminals")
    p_status.add_argument("--no-signals", action="store_true", help="Skip SignalProvider plugins")

    p_find = subparsers.add_parser("find", parents=[common], help="Query matching terminals")
    p_find.add_argument("--group", help="Filter by hcc.group")
    p_find.add_argument("--role", help="Filter by hcc.role")
    p_find.add_argument("--cwd", help="Filter by exact working directory")
    p_find.add_argument("--label", action="append", default=[], help="Filter label key=value")
    p_find.add_argument("--all", action="store_true", help="Include finished terminals")

    p_spawn = subparsers.add_parser("spawn", parents=[common], help="Spawn a managed terminal")
    p_spawn.add_argument("--group", required=True, help="Logical group key (hcc.group)")
    p_spawn.add_argument("--cwd", help="Working directory (default: current directory)")
    p_spawn.add_argument("--name", help="Unique terminal name")
    p_spawn.add_argument("--role", default="lead", help="Terminal role (default: lead)")
    p_spawn.add_argument("--launcher", help="Interactive launcher name")
    p_spawn.add_argument("--template", help="herdr-core template name")
    p_spawn.add_argument("--model", help="Optional model override")
    p_spawn.add_argument("--effort", help="Optional effort override")
    p_spawn.add_argument("--on", help="Remote machine name")
    p_spawn.add_argument("--label", action="append", default=[], help="Extra label key=value")
    p_spawn.add_argument("--prompt", help="Initial prompt (use '-' for stdin)")
    p_spawn.add_argument(
        "--on-existing",
        choices=("fail", "reuse", "new"),
        default="fail",
        help="Behavior when a live terminal already matches group/cwd",
    )
    p_spawn.add_argument("--provisioner", help="Registered Provisioner plugin name")
    p_spawn.add_argument("--actor", default="user", help="Actor provenance label")
    p_spawn.add_argument("--no-keep", action="store_true", help="Disable keep recovery")
    p_spawn.add_argument("--parent", help="Parent terminal address")
    p_spawn.add_argument("--no-parent", action="store_true", help="Detach from parent")
    p_spawn.add_argument(
        "--die-with-parent",
        action="store_true",
        help="Terminate when parent terminates",
    )

    p_send = subparsers.add_parser("send", parents=[common], help="Send guarded text to a terminal")
    p_send.add_argument("terminal", help="Target terminal address or name")
    p_send.add_argument("--text", help="Text to send (omit or '-' to read stdin)")
    p_send.add_argument("--if", dest="if_status", choices=("idle", "working"), help="CAS status")
    p_send.add_argument("--force", action="store_true", help="Send even if blocked")
    p_send.add_argument("--wait", action="store_true", help="Wait for the started turn")
    p_send.add_argument("--timeout", type=int, help="Wait timeout in seconds")
    p_send.add_argument("--via-daemon", action="store_true", help="Queue in operator_commands")
    p_send.add_argument("--actor", default="user", help="Actor provenance label")

    p_keys = subparsers.add_parser(
        "keys",
        parents=[common],
        help="Send guarded named key presses to a terminal (works on blocked TUIs)",
    )
    p_keys.add_argument("terminal", help="Target terminal address or name")
    p_keys.add_argument(
        "keys",
        nargs="+",
        help=(
            "Named keys: enter, down, up, left, right, tab, shift+tab, "
            "space, esc, ctrl+c, ... ('submit' aliases 'enter')"
        ),
    )
    p_keys.add_argument(
        "--if",
        dest="if_status",
        choices=VALID_KEYS_IF_STATUSES,
        help=(
            "Only send if terminal effective_status matches; "
            "default allows any live status including blocked"
        ),
    )
    p_keys.add_argument(
        "--force",
        action="store_true",
        help="Explicit force intent flag; never bypasses PolicyGuard or --if",
    )
    p_keys.add_argument(
        "--delay-ms",
        type=int,
        default=0,
        help="Inter-key delay in milliseconds for multi-step TUI prompts (0-5000)",
    )
    p_keys.add_argument("--via-daemon", action="store_true", help="Queue in operator_commands")
    p_keys.add_argument("--actor", default="user", help="Actor provenance label")

    p_read = subparsers.add_parser("read", parents=[common], help="Read terminal screen/history")
    p_read.add_argument("terminal", help="Target terminal address or name")
    p_read.add_argument("--lines", type=int, default=0, help="Lines of history above screen")

    p_wait = subparsers.add_parser("wait", parents=[common], help="Wait for terminal or children")
    p_wait.add_argument("terminal", nargs="?", help="Target terminal address or name")
    p_wait.add_argument("--children", choices=("any", "all"), help="Wait on child terminals")
    p_wait.add_argument("--output", help="Wait until output contains text")
    p_wait.add_argument("--timeout", type=int, help="Timeout in seconds")

    p_close = subparsers.add_parser("close", parents=[common], help="Close and remove a terminal")
    p_close.add_argument("terminal", help="Target terminal address or name")
    p_close.add_argument("--force", action="store_true", help="Override CloseGate HOLD")
    p_close.add_argument("--actor", default="user", help="Actor provenance label")

    p_handoff = subparsers.add_parser("handoff", help="Write or read hc doc handoff records")
    hs = p_handoff.add_subparsers(dest="handoff_cmd", required=True)
    p_hw = hs.add_parser("write", parents=[common], help="Write a handoff record to hc doc")
    p_hw.add_argument("--summary", required=True, help="Handoff summary text")
    p_hw.add_argument("--next", dest="next_steps", action="append", default=[], help="Next step")
    p_hw.add_argument("--from", dest="from_terminal", help="Source terminal address")
    p_hw.add_argument("--id", dest="handoff_id", help="Optional explicit handoff ID")

    p_hr = hs.add_parser("read", parents=[common], help="Read a handoff record from hc doc")
    p_hr.add_argument("handoff_id", nargs="?", help="Handoff ID (default: latest)")


def dispatch_ops(
    args: argparse.Namespace,
    *,
    client: HcClient,
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
) -> tuple[str, Any]:
    cmd = args.command
    if cmd == "status":
        data = get_status(
            client,
            repo,
            registry,
            managed_only=args.managed,
            group=args.group,
            include_all=args.all,
            include_signals=not args.no_signals,
        )
        return "status", data

    if cmd == "find":
        labels = _parse_kv_labels(args.label)
        matches = find_targets(
            client,
            group=args.group,
            labels=labels,
            role=args.role,
            cwd=args.cwd,
            include_all=args.all,
        )
        return "find", {
            "count": len(matches),
            "matches": [
                {
                    "terminal_key": t.terminal_key,
                    "address": t.address,
                    "name": t.name,
                    "group": t.group,
                    "role": t.role,
                    "effective_status": t.effective_status,
                    "cwd": t.cwd,
                    "labels": dict(t.labels),
                }
                for t in matches
            ],
        }

    if cmd == "spawn":
        labels = _parse_kv_labels(args.label)
        prompt = _read_text_arg(args.prompt) if args.prompt is not None else None
        data = spawn_target(
            client,
            repo,
            config,
            registry,
            group=args.group,
            cwd=args.cwd,
            name=args.name,
            role=args.role,
            launcher=args.launcher,
            template=args.template,
            on=args.on,
            labels=labels,
            prompt=prompt,
            on_existing=args.on_existing,
            provisioner=args.provisioner,
            actor=args.actor,
            keep=not args.no_keep,
            outlive_parent=not args.die_with_parent,
            parent=args.parent,
            no_parent=args.no_parent,
            model=args.model,
            effort=args.effort,
        )
        return "spawn", data

    if cmd == "send":
        text = _read_text_arg(args.text)
        data = send_target(
            client,
            repo,
            config,
            registry,
            terminal=args.terminal,
            text=text,
            if_status=args.if_status,
            force=args.force,
            wait=args.wait,
            timeout=args.timeout,
            via_daemon=args.via_daemon,
            actor=args.actor,
        )
        return "send", data

    if cmd == "keys":
        data = keys_target(
            client,
            repo,
            config,
            registry,
            terminal=args.terminal,
            keys=args.keys,
            if_status=args.if_status,
            force=args.force,
            delay_ms=args.delay_ms,
            via_daemon=args.via_daemon,
            actor=args.actor,
        )
        return "keys", data

    if cmd == "read":
        return "read", client.read_terminal(args.terminal, lines=args.lines)

    if cmd == "wait":
        return "wait", client.wait_terminal(
            args.terminal,
            children=args.children,
            output=args.output,
            timeout=args.timeout,
        )

    if cmd == "close":
        return "close", close_target(
            client,
            repo,
            registry,
            terminal=args.terminal,
            force=args.force,
            actor=args.actor,
        )

    if cmd == "handoff":
        if args.handoff_cmd == "write":
            return "handoff_write", handoff_write(
                client,
                summary=args.summary,
                from_terminal=args.from_terminal,
                next_steps=args.next_steps,
                handoff_id=args.handoff_id,
            )
        return "handoff_read", handoff_read(client, handoff_id=args.handoff_id)

    raise CommanderError("UNKNOWN_COMMAND", f"unhandled command '{cmd}'", details=to_jsonable({}))
