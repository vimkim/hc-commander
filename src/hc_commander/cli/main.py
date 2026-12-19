"""Entry point for the `hcc` and `hc-commander` CLIs."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from hc_commander.cli.cmd_check import dispatch_check, register_check_commands
from hc_commander.cli.cmd_daemon import (
    dispatch_auto,
    dispatch_daemon,
    dispatch_web,
    register_daemon_commands,
)
from hc_commander.cli.cmd_decision import dispatch_decision, register_decision_commands
from hc_commander.cli.cmd_ops import dispatch_ops, register_ops_commands
from hc_commander.cli.cmd_plugin import (
    dispatch_config,
    dispatch_plugin,
    register_plugin_commands,
)
from hc_commander.cli.formatters import output_mode, render_error, render_success
from hc_commander.config import default_state_dir, load_config
from hc_commander.domain.models import EXIT_OK, EXIT_SIGINT, EXIT_USAGE, CommanderError
from hc_commander.plugins.loader import load_plugins
from hc_commander.store.repo import StateRepo
from hc_commander.transport.hc_client import HcClient

__all__ = ["build_parser", "main"]


def _make_common_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("--plain", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("--session", default=argparse.SUPPRESS, help="herdr-core session name")
    common.add_argument("--socket", dest="socket_path", default=argparse.SUPPRESS, help="hc socket")
    common.add_argument("--config", dest="config_path", default=argparse.SUPPRESS, help="config")
    return common


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hcc",
        description="General-purpose orchestration CLI and plugin host for herdr-core (hc).",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", default=False)
    parser.add_argument("--plain", action="store_true", default=False)
    parser.add_argument("--session", default=None, help="herdr-core session name")
    parser.add_argument("--socket", dest="socket_path", default=None, help="hc socket path")
    parser.add_argument("--config", dest="config_path", default=None, help="config.toml path")

    common = _make_common_parser()
    sub = parser.add_subparsers(dest="command", required=True)
    register_ops_commands(sub, common)
    register_check_commands(sub, common)
    register_daemon_commands(sub, common)
    register_decision_commands(sub, common)
    register_plugin_commands(sub, common)
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_USAGE
        raise SystemExit(code) from exc

    mode = output_mode(as_json=bool(args.as_json), plain=bool(args.plain))
    config_path = Path(args.config_path).expanduser() if args.config_path else None

    try:
        config = load_config(config_path)
        if args.command == "config":
            name, data = dispatch_config(args, config=config, config_path=config_path)
            sys.stdout.write(render_success(name, data, mode=mode) + "\n")
            raise SystemExit(EXIT_OK)

        if args.command == "web":
            dispatch_web(args)
            return

        if args.command == "decision":
            name, data = dispatch_decision(args)
            sys.stdout.write(render_success(name, data, mode=mode) + "\n")
            raise SystemExit(EXIT_OK)

        registry = load_plugins(config)
        if args.command == "auto":
            name, data = dispatch_auto(args, config=config, registry=registry)
            sys.stdout.write(render_success(name, data, mode=mode) + "\n")
            if name == "auto_doctor" and not data.get("healthy", True):
                raise SystemExit(1)
            raise SystemExit(EXIT_OK)

        if args.command == "daemon":
            name, data = dispatch_daemon(args, config=config, registry=registry)
            sys.stdout.write(render_success(name, data, mode=mode) + "\n")
            raise SystemExit(EXIT_OK)

        if args.command == "plugin":
            name, data = dispatch_plugin(
                args,
                registry=registry,
                client_factory=lambda: HcClient(
                    session=args.session,
                    socket_path=args.socket_path,
                ),
            )
            sys.stdout.write(render_success(name, data, mode=mode) + "\n")
            if name == "plugin_doctor" and not data.get("healthy", True):
                raise SystemExit(1)
            raise SystemExit(EXIT_OK)

        db_path = default_state_dir() / "state.db"
        with (
            HcClient(session=args.session, socket_path=args.socket_path) as client,
            StateRepo(db_path) as repo,
        ):
            if args.command in ("digest", "check"):
                name, data = dispatch_check(
                    args,
                    client=client,
                    repo=repo,
                    config=config,
                    registry=registry,
                )
            else:
                name, data = dispatch_ops(
                    args,
                    client=client,
                    repo=repo,
                    config=config,
                    registry=registry,
                )
        sys.stdout.write(render_success(name, data, mode=mode) + "\n")
        raise SystemExit(EXIT_OK)
    except CommanderError as exc:
        sys.stderr.write(render_error(exc, mode=mode) + "\n")
        raise SystemExit(exc.exit_code) from exc
    except KeyboardInterrupt as exc:
        raise SystemExit(EXIT_SIGINT) from exc


if __name__ == "__main__":
    main()
