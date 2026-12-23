"""CLI subcommands for sticky decision management."""

from __future__ import annotations

import argparse
from typing import Any

from hc_commander.config import default_state_dir
from hc_commander.domain.models import CommanderError, to_jsonable
from hc_commander.runtime.daemon import wake_daemon
from hc_commander.store.repo import StateRepo

__all__ = ["register_decision_commands", "dispatch_decision"]


def register_decision_commands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    common: argparse.ArgumentParser,
) -> None:
    p_dec = subparsers.add_parser("decision", help="Inspect and act on sticky decisions")
    ds = p_dec.add_subparsers(dest="decision_cmd", required=True)

    p_list = ds.add_parser("list", parents=[common], help="List decisions")
    p_list.add_argument(
        "--status",
        choices=("open", "resolved", "dismissed", "all"),
        default="open",
        help="Filter by decision status",
    )

    p_act = ds.add_parser("act", parents=[common], help="Queue an action for a decision")
    p_act.add_argument("decision_id", type=int, help="Decision ID")
    p_act.add_argument(
        "--action",
        choices=("accept", "reply", "resolve"),
        required=True,
        help="Action to queue",
    )
    p_act.add_argument("--message", default="", help="Custom reply text or resolve note")
    p_act.add_argument("--actor", default="user", help="Actor provenance label")

    p_res = ds.add_parser("resolve", parents=[common], help="Resolve a decision directly")
    p_res.add_argument("decision_id", type=int, help="Decision ID")
    p_res.add_argument("--note", default="resolved via cli", help="Resolution note")

    p_reopen = ds.add_parser("reopen", parents=[common], help="Reopen a closed decision")
    p_reopen.add_argument("decision_id", type=int, help="Decision ID")


def dispatch_decision(args: argparse.Namespace) -> tuple[str, Any]:
    db_path = default_state_dir() / "state.db"
    cmd = args.decision_cmd

    if cmd == "list":
        if not db_path.exists():
            return "decision_list", {"decisions": []}
        status_filter = None if args.status == "all" else args.status
        with StateRepo(db_path, readonly=True) as repo:
            items = [to_jsonable(d) for d in repo.list_decisions(status=status_filter)]
        return "decision_list", {"decisions": items}

    if cmd == "resolve":
        with StateRepo(db_path) as repo:
            updated = repo.update_decision_status(args.decision_id, "resolve", note=args.note)
        return "decision_resolve", to_jsonable(updated)

    if cmd == "reopen":
        with StateRepo(db_path) as repo:
            updated = repo.update_decision_status(args.decision_id, "reopen", note="reopened")
        return "decision_reopen", to_jsonable(updated)

    if cmd == "act":
        with StateRepo(db_path) as repo:
            matches = [d for d in repo.list_decisions(status=None) if d.id == args.decision_id]
            if not matches:
                raise CommanderError("DECISION_NOT_FOUND", f"decision {args.decision_id} not found")
            dec = matches[0]
            if args.action == "resolve":
                queued = repo.enqueue_command(
                    actor=args.actor,
                    terminal_key=dec.terminal_key,
                    expected_group=dec.group_key,
                    action="decision_resolve",
                    payload={"decision_id": dec.id, "note": args.message or "resolved via cli"},
                )
            else:
                if not dec.terminal_key.strip():
                    raise CommanderError(
                        "NO_TARGET_TERMINAL",
                        "decision is not linked to a terminal; use --action resolve",
                    )
                if args.action == "accept":
                    text = args.message.strip() or dec.reply_prompt.strip()
                    if not text:
                        raise CommanderError(
                            "NO_REPLY_PROMPT",
                            "decision has no suggested agent reply (reply_prompt); "
                            "pass --message or use --action reply",
                        )
                    queue_action = "decision_accept"
                else:
                    text = args.message.strip()
                    if not text:
                        raise CommanderError(
                            "EMPTY_MESSAGE",
                            "reply message is required; pass --message",
                        )
                    queue_action = "decision_reply"
                queued = repo.enqueue_command(
                    actor=args.actor,
                    terminal_key=dec.terminal_key,
                    expected_group=dec.group_key,
                    action=queue_action,
                    payload={
                        "decision_id": dec.id,
                        "text": text,
                        "source": "cli",
                        "operator_direct": False,
                    },
                )
            wake_daemon(repo.path.parent)
        return "decision_act", {"queued": True, "command": to_jsonable(queued)}

    raise CommanderError("UNKNOWN_COMMAND", f"unhandled decision subcommand '{cmd}'")
