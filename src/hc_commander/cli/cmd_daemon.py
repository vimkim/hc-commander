"""CLI subcommands for auto mode, daemon loop, and web server."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from hc_commander.config import CommanderConfig, default_state_dir
from hc_commander.domain.models import CommanderError, to_jsonable
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime.daemon import (
    evaluate_doctor,
    get_auto_status,
    run_daemon_loop,
)
from hc_commander.runtime.decider import run_decide_cycle
from hc_commander.store.repo import StateRepo
from hc_commander.transport.hc_client import HcClient
from hc_commander.web.server import main as web_main

__all__ = ["register_daemon_commands", "dispatch_auto", "dispatch_daemon", "dispatch_web"]


def register_daemon_commands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    common: argparse.ArgumentParser,
) -> None:
    p_auto = subparsers.add_parser("auto", help="Manage auto-decider mode and health checks")
    asub = p_auto.add_subparsers(dest="auto_cmd", required=True)

    p_on = asub.add_parser("on", parents=[common], help="Enable auto mode")
    p_on.add_argument("--watch-only", action="store_true", help="Run watchers without LLM decider")

    p_off = asub.add_parser("off", parents=[common], help="Disable auto mode")
    p_off.add_argument("--watch-only", action="store_true", help="Keep watchers active without LLM")

    asub.add_parser("status", parents=[common], help="Show auto mode and daemon status")

    p_decide = asub.add_parser("decide", parents=[common], help="Run one auto-decider cycle")
    p_decide.add_argument("--dry-run", action="store_true", help="Preview candidates and prompt")
    p_decide.add_argument("--launcher", help="Script-mode LLM launcher override")
    p_decide.add_argument("--model", help="Optional model override")
    p_decide.add_argument("--effort", help="Optional effort override")
    p_decide.add_argument("--timeout", type=int, help="LLM timeout in seconds")

    p_pause = asub.add_parser("pause", parents=[common], help="Pause auto actions on a terminal")
    p_pause.add_argument("terminal", help="Terminal key, address, or name")
    p_pause.add_argument("--reason", default="manual", help="Pause reason")

    p_resume = asub.add_parser("resume", parents=[common], help="Resume auto actions on a terminal")
    p_resume.add_argument("terminal", help="Terminal key, address, or name")

    asub.add_parser("doctor", parents=[common], help="Verify hc, state.db, plugins, and LLM")

    p_daemon = subparsers.add_parser("daemon", help="Run the background supervision daemon")
    dsub = p_daemon.add_subparsers(dest="daemon_cmd", required=True)
    p_run = dsub.add_parser("run", parents=[common], help="Run daemon loop (or one pass)")
    p_run.add_argument("--poll-interval", type=float, default=2.0, help="Fallback poll seconds")
    p_run.add_argument("--once", action="store_true", help="Execute a single pass and exit")

    p_web = subparsers.add_parser("web", parents=[common], help="Run the hcc-web status server")
    p_web.add_argument("--host", default=None, help="Bind host (default from config)")
    p_web.add_argument("--port", type=int, default=None, help="Bind port (default from config)")
    p_web.add_argument("--token-path", default=None, help="Write-token file path")
    p_web.add_argument(
        "--tailscale-auth",
        action="store_true",
        default=None,
        help="Trust Tailscale-User-Login from configured trusted proxies",
    )


def _resolve_terminal_key(
    terminal: str,
    *,
    session: str | None,
    socket_path: str | None,
) -> str:
    if ":" in terminal:
        return terminal
    try:
        with HcClient(session=session, socket_path=socket_path) as client:
            return client.get_terminal(terminal).terminal_key
    except CommanderError:
        return terminal


def dispatch_auto(
    args: argparse.Namespace,
    *,
    config: CommanderConfig,
    registry: PluginRegistry,
) -> tuple[str, Any]:
    state_dir = default_state_dir()
    db_path = state_dir / "state.db"
    cmd = args.auto_cmd

    if cmd == "on":
        with StateRepo(db_path) as repo:
            if args.watch_only:
                repo.set_meta("auto_decide_enabled", "0")
                repo.set_meta("watch_only", "1")
            else:
                repo.set_meta("auto_decide_enabled", "1")
                repo.set_meta("watch_only", "0")
            return "auto_status", get_auto_status(repo, config, state_dir=state_dir)

    if cmd == "off":
        with StateRepo(db_path) as repo:
            repo.set_meta("auto_decide_enabled", "0")
            repo.set_meta("watch_only", "1" if args.watch_only else "0")
            return "auto_status", get_auto_status(repo, config, state_dir=state_dir)

    if cmd == "status":
        if not db_path.exists():
            return "auto_status", {
                "effective_mode": "off",
                "auto_decide_enabled": False,
                "watch_only": False,
                "daemon_running": False,
                "daemon_pid": None,
                "open_decisions": 0,
                "pending_commands": 0,
                "paused_terminals": 0,
                "decide_interval_seconds": config.core.decide_interval_seconds,
                "state_dir": str(state_dir),
            }
        with StateRepo(db_path, readonly=True) as repo:
            return "auto_status", get_auto_status(repo, config, state_dir=state_dir)

    if cmd == "doctor":
        return "auto_doctor", evaluate_doctor(
            config,
            registry,
            session=args.session,
            socket_path=args.socket_path,
            state_dir=state_dir,
        )

    if cmd == "pause":
        tkey = _resolve_terminal_key(
            args.terminal, session=args.session, socket_path=args.socket_path
        )
        with StateRepo(db_path) as repo:
            repo.upsert_terminal(tkey, paused=True, pause_reason=args.reason)
            repo.append_audit(
                actor="user",
                action="pause",
                outcome="ok",
                terminal_key=tkey,
                detail={"reason": args.reason},
            )
        return "auto_pause", {"terminal_key": tkey, "paused": True, "reason": args.reason}

    if cmd == "resume":
        tkey = _resolve_terminal_key(
            args.terminal, session=args.session, socket_path=args.socket_path
        )
        with StateRepo(db_path) as repo:
            repo.upsert_terminal(
                tkey,
                paused=False,
                pause_reason="",
                consecutive_auto=0,
                breaker_tripped=False,
            )
            repo.append_audit(
                actor="user",
                action="resume",
                outcome="ok",
                terminal_key=tkey,
            )
        return "auto_resume", {"terminal_key": tkey, "paused": False}

    if cmd == "decide":
        with (
            HcClient(session=args.session, socket_path=args.socket_path) as client,
            StateRepo(db_path) as repo,
        ):
            res = run_decide_cycle(
                client,
                repo,
                config,
                registry,
                dry_run=args.dry_run,
                launcher=args.launcher,
                model=args.model,
                effort=args.effort,
                timeout=args.timeout,
            )
        return "auto_decide", res

    raise CommanderError("UNKNOWN_COMMAND", f"unhandled auto subcommand '{cmd}'")


def dispatch_daemon(
    args: argparse.Namespace,
    *,
    config: CommanderConfig,
    registry: PluginRegistry,
) -> tuple[str, Any]:
    res = run_daemon_loop(
        config,
        registry,
        session=args.session,
        socket_path=args.socket_path,
        state_dir=default_state_dir(),
        poll_interval=args.poll_interval,
        once=args.once,
    )
    return "daemon_run", to_jsonable(res)


def dispatch_web(args: argparse.Namespace) -> None:
    argv: list[str] = []
    if args.host:
        argv.extend(["--host", args.host])
    if args.port is not None:
        argv.extend(["--port", str(args.port)])
    if args.session:
        argv.extend(["--session", args.session])
    if args.socket_path:
        argv.extend(["--socket", args.socket_path])
    if args.config_path:
        argv.extend(["--config", str(Path(args.config_path))])
    if args.token_path:
        argv.extend(["--token-path", args.token_path])
    if args.tailscale_auth:
        argv.append("--tailscale-auth")
    web_main(argv)
