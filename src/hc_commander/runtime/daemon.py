"""Background daemon loop, brokered command queue consumer, watcher runner, and doctor."""

from __future__ import annotations

import fcntl
import io
import json
import os
import shutil
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hc_commander.config import CommanderConfig, default_state_dir
from hc_commander.domain.blocked import get_blocked_kind
from hc_commander.domain.keys import (
    check_keys_preconditions,
    normalize_key_delay_ms,
    normalize_key_sequence,
    normalize_keys_if_status,
)
from hc_commander.domain.models import (
    CommanderError,
    NotificationEvent,
    SignalEntry,
    Target,
    to_jsonable,
)
from hc_commander.domain.policy import evaluate_guards, format_guard_recommendation
from hc_commander.plugins.api import PluginRegistry
from hc_commander.plugins.builtins import resolve_script_llm_candidates
from hc_commander.runtime.decider import (
    reconcile_terminal_activity,
    run_decide_cycle,
    run_decision_reminders,
)
from hc_commander.runtime.ops import (
    _emit_notifications,
    close_target,
    collect_signals,
    dispatch_keys_to_hc,
    dispatch_terminal_send,
    send_target,
    spawn_target,
)
from hc_commander.store.repo import StateRepo, utc_now_iso
from hc_commander.transport.hc_client import HcClient

__all__ = [
    "WatcherContext",
    "PluginActionContext",
    "acquire_daemon_lock",
    "wake_daemon",
    "process_pending_commands",
    "reconcile_terminal_activity",
    "run_watcher_tick",
    "run_daemon_once",
    "run_daemon_loop",
    "get_auto_status",
    "evaluate_doctor",
]

_ACTIVE_WAKE_LOCK = threading.Lock()
_ACTIVE_WAKE_EVENTS: dict[Path, threading.Event] = {}
_HEARTBEAT_INTERVAL_SECONDS = 10.0


def _safe_set_meta(repo: StateRepo, key: str, value: str) -> bool:
    try:
        repo.set_meta(key, value)
        return True
    except sqlite3.OperationalError as exc:
        print(f"hcc daemon warning: set_meta({key!r}) failed: {exc}", file=sys.stderr)
        return False


def _safe_append_audit(repo: StateRepo, **kwargs: Any) -> bool:
    try:
        repo.append_audit(**kwargs)
        return True
    except sqlite3.OperationalError as exc:
        action = kwargs.get("action", "")
        print(f"hcc daemon warning: append_audit({action!r}) failed: {exc}", file=sys.stderr)
        return False


def wake_daemon(state_dir: Path | None = None) -> bool:
    """Wake a running daemon loop so newly queued commands run without waiting for poll_interval."""
    resolved = (state_dir if state_dir is not None else default_state_dir()).resolve()
    with _ACTIVE_WAKE_LOCK:
        in_proc = _ACTIVE_WAKE_EVENTS.get(resolved)
    if in_proc is not None:
        in_proc.set()
        return True

    if not hasattr(signal, "SIGUSR1"):
        return False

    lock_path = resolved / "daemon.lock"
    wake_pid_path = resolved / "daemon.wake.pid"
    if not lock_path.exists() or not wake_pid_path.exists():
        return False

    try:
        with lock_path.open("rb") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return False
    except OSError:
        return False

    try:
        pid = int(wake_pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False

    if pid <= 0 or pid == os.getpid():
        return False

    try:
        os.kill(pid, signal.SIGUSR1)
    except OSError:
        return False
    return True


@dataclass(frozen=True)
class WatcherContext:
    """Context passed to each Watcher plugin tick."""

    client: HcClient
    repo: StateRepo
    config: CommanderConfig
    registry: PluginRegistry
    targets: Sequence[Target]
    signals: dict[str, SignalEntry]


@dataclass(frozen=True)
class PluginActionContext:
    """Context passed to a PluginActionHandler invoked via operator_commands."""

    client: HcClient
    repo: StateRepo
    config: CommanderConfig
    registry: PluginRegistry
    actor: str = "operator"


def acquire_daemon_lock(state_dir: Path) -> io.TextIOWrapper:
    """Acquire an exclusive non-blocking lock file for the daemon process."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "daemon.lock"
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        fh.close()
        raise CommanderError(
            "DAEMON_ALREADY_RUNNING",
            f"another hcc daemon holds {lock_path}",
            fix="Stop the existing daemon before starting a second instance.",
        ) from exc
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    return fh


def _address_from_terminal_key(client: HcClient, terminal_key: str) -> str:
    if ":" in terminal_key:
        core_part, addr = terminal_key.split(":", 1)
        if not client.core_id or core_part == client.core_id:
            return addr
    return terminal_key


def _resolve_command_target(client: HcClient, terminal_key: str) -> Target:
    addr = _address_from_terminal_key(client, terminal_key)
    return client.get_terminal(addr)


def _guarded_dispatch(
    client: HcClient,
    repo: StateRepo,
    registry: PluginRegistry,
    *,
    actor: str,
    target: Target,
    text: str,
    if_status: str | None = None,
    force: bool = False,
    operator_direct: bool = False,
    source: str = "",
    auth_method: str = "",
    operator_confirmed: bool = False,
    override_mutex: bool = False,
    command_id: int | None = None,
    command_action: str = "send",
    decision_id: int | None = None,
) -> tuple[bool, str, str]:
    signals_map, _, _ = collect_signals(registry, [target]) if registry.signals else ({}, [], [])
    entry = signals_map.get(target.terminal_key)
    ctx_signals: dict[str, Any] = {
        **(entry.facts if entry is not None else {}),
        "actor": actor,
        "operator_direct": operator_direct,
        "source": source,
        "auth_method": auth_method,
        "operator_confirmed": operator_confirmed,
        "override_mutex": override_mutex,
        "command_action": command_action,
    }
    if command_id is not None:
        ctx_signals["command_id"] = command_id
    if decision_id is not None:
        ctx_signals["decision_id"] = decision_id
    if target.effective_status == "blocked":
        ctx_signals["blocked_kind"] = get_blocked_kind(target)

    audit_detail: dict[str, Any] = {
        "command_action": command_action,
        "operator_direct": operator_direct,
    }
    if command_id is not None:
        audit_detail["command_id"] = command_id
    if decision_id is not None:
        audit_detail["decision_id"] = decision_id
    if source:
        audit_detail["source"] = source
    if auth_method:
        audit_detail["auth_method"] = auth_method
    if operator_confirmed:
        audit_detail["operator_confirmed"] = True
    if override_mutex:
        audit_detail["override_mutex"] = True

    guard = evaluate_guards(
        registry.guards,
        target,
        text=text,
        action="broker_send",
        signals=ctx_signals,
    )
    if guard.verdict == "defer":
        repo.append_audit(
            actor=actor,
            action="command_send",
            outcome="deferred",
            terminal_key=target.terminal_key,
            group_key=target.group,
            rule_id=guard.rule_id,
            detail={**audit_detail, "reason": guard.reason},
        )
        return False, guard.rule_id, f"deferred by guard '{guard.rule_id}': {guard.reason}"

    if guard.verdict in ("deny", "escalate"):
        repo.append_audit(
            actor=actor,
            action="command_send",
            outcome=guard.verdict,
            terminal_key=target.terminal_key,
            group_key=target.group,
            rule_id=guard.rule_id,
            detail={**audit_detail, "reason": guard.reason},
        )
        # Do not spawn recursive guard decisions or push alerts when a human directly
        # triggered the command from hcc-web; the UI displays the command failure inline.
        if guard.verdict == "escalate" and not operator_direct:
            guarded_reply = text.strip()
            repo.upsert_decision(
                dedupe_key=f"guard:{guard.rule_id}:{target.terminal_key}",
                terminal_key=target.terminal_key,
                group_key=target.group,
                category="policy",
                summary=guard.reason,
                recommendation=format_guard_recommendation(
                    guard,
                    has_reply_prompt=bool(guarded_reply),
                ),
                reply_prompt=guarded_reply,
                detail={"rule_id": guard.rule_id, "verdict": guard.verdict, "actor": actor},
                terminal_turn=target.turn,
                terminal_status=target.effective_status,
                reopen=True,
            )
            _emit_notifications(
                registry,
                NotificationEvent(
                    dedupe_key=f"guard:{guard.rule_id}:{target.terminal_key}",
                    kind="policy_escalate",
                    title=f"Policy escalation on {target.name or target.address}",
                    summary=guard.reason,
                    terminal_key=target.terminal_key,
                    group_key=target.group,
                ),
                repo=repo,
            )
        return False, guard.rule_id, f"blocked by guard '{guard.rule_id}': {guard.reason}"

    final_text = guard.rewritten_text if guard.verdict == "rewrite" else text
    assert final_text is not None
    _, plan = dispatch_terminal_send(
        client,
        target,
        final_text,
        if_status=if_status,
        force=force,
    )
    ok_detail: dict[str, Any] = {**audit_detail, "dispatch_mode": plan.mode}
    if plan.mode == "keys":
        ok_detail["keys"] = list(plan.keys)
    if plan.force:
        ok_detail["force"] = True
    if plan.menu_choice is not None:
        ok_detail["menu_choice"] = plan.menu_choice
    if target.effective_status == "blocked":
        ok_detail["blocked_kind"] = get_blocked_kind(target)
    if guard.reason:
        ok_detail["reason"] = guard.reason
    repo.append_audit(
        actor=actor,
        action="command_send",
        outcome="ok",
        terminal_key=target.terminal_key,
        group_key=target.group,
        rule_id=guard.rule_id,
        detail=ok_detail,
    )
    return True, guard.rule_id, ""


def process_pending_commands(
    client: HcClient,
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
) -> list[dict[str, Any]]:
    """Drain pending rows from operator_commands with live group checks and PolicyGuard."""
    results: list[dict[str, Any]] = []
    for cmd in repo.list_commands(status="pending"):
        try:
            payload = json.loads(cmd.payload_json) if cmd.payload_json else {}
            if not isinstance(payload, dict):
                raise ValueError("command payload must be a JSON object")

            if cmd.action == "pause":
                reason = str(payload.get("reason", "manual"))
                repo.upsert_terminal(cmd.terminal_key, paused=True, pause_reason=reason)
                repo.mark_command(cmd.id, "done")
                repo.append_audit(
                    actor=cmd.actor,
                    action="pause",
                    outcome="ok",
                    terminal_key=cmd.terminal_key,
                    group_key=cmd.expected_group,
                    detail={"reason": reason, "command_id": cmd.id},
                )
                results.append({"id": cmd.id, "action": cmd.action, "status": "done"})
                continue

            if cmd.action == "resume":
                repo.upsert_terminal(
                    cmd.terminal_key,
                    paused=False,
                    pause_reason="",
                    consecutive_auto=0,
                    breaker_tripped=False,
                )
                repo.mark_command(cmd.id, "done")
                repo.append_audit(
                    actor=cmd.actor,
                    action="resume",
                    outcome="ok",
                    terminal_key=cmd.terminal_key,
                    group_key=cmd.expected_group,
                    detail={"command_id": cmd.id},
                )
                results.append({"id": cmd.id, "action": cmd.action, "status": "done"})
                continue

            if cmd.action == "decision_resolve":
                dec_id = payload.get("decision_id")
                note = str(payload.get("note", "resolved via command"))
                if not isinstance(dec_id, int):
                    raise ValueError("decision_resolve requires integer decision_id")
                resolved_dec = repo.update_decision_status(dec_id, "resolve", note=note)
                tkey = resolved_dec.terminal_key or cmd.terminal_key
                if tkey:
                    remaining_open = [
                        d for d in repo.list_decisions(status="open") if d.terminal_key == tkey
                    ]
                    db_row = repo.get_terminal(tkey)
                    if (
                        not remaining_open
                        and db_row is not None
                        and bool(db_row.get("paused", 0))
                        and not bool(db_row.get("breaker_tripped", 0))
                    ):
                        p_reason = str(db_row.get("pause_reason") or "")
                        is_escalation = p_reason in (
                            "escalate",
                            "empty_auto_reply",
                        ) or resolved_dec.dedupe_key in (
                            f"auto-guard:{p_reason}:{tkey}",
                            f"guard:{p_reason}:{tkey}",
                        )
                        if is_escalation:
                            repo.upsert_terminal(
                                tkey,
                                paused=False,
                                pause_reason="",
                                consecutive_auto=0,
                            )
                repo.mark_command(cmd.id, "done")
                repo.append_audit(
                    actor=cmd.actor,
                    action="decision_resolve",
                    outcome="ok",
                    terminal_key=cmd.terminal_key,
                    group_key=cmd.expected_group,
                    detail={"decision_id": dec_id, "command_id": cmd.id},
                )
                results.append({"id": cmd.id, "action": cmd.action, "status": "done"})
                continue

            if cmd.action in ("send", "decision_accept", "decision_reply"):
                target = _resolve_command_target(client, cmd.terminal_key)
                if cmd.expected_group and target.group != cmd.expected_group:
                    raise CommanderError(
                        "GROUP_MISMATCH",
                        f"expected group '{cmd.expected_group}' but live group is "
                        f"'{target.group or ''}'",
                    )
                text = str(payload.get("text", ""))
                if not text:
                    raise ValueError(f"{cmd.action} requires non-empty text")
                source = str(payload.get("source") or "")
                raw_dec_id = payload.get("decision_id")
                dec_id_val = raw_dec_id if isinstance(raw_dec_id, int) else None
                ok, rule_id, err = _guarded_dispatch(
                    client,
                    repo,
                    registry,
                    actor=cmd.actor,
                    target=target,
                    text=text,
                    if_status=payload.get("if_status"),
                    force=bool(payload.get("force", False)),
                    operator_direct=(payload.get("operator_direct") is True and source != "cli"),
                    source=source,
                    auth_method=str(payload.get("auth_method") or ""),
                    operator_confirmed=payload.get("operator_confirmed") is True,
                    override_mutex=payload.get("override_mutex") is True,
                    command_id=cmd.id,
                    command_action=cmd.action,
                    decision_id=dec_id_val,
                )
                if not ok:
                    repo.mark_command(cmd.id, "failed", error=err)
                    results.append(
                        {
                            "id": cmd.id,
                            "action": cmd.action,
                            "status": "failed",
                            "rule_id": rule_id,
                            "error": err,
                        }
                    )
                    continue
                if cmd.action in ("decision_accept", "decision_reply"):
                    dec_id = payload.get("decision_id")
                    if isinstance(dec_id, int):
                        repo.update_decision_status(
                            dec_id,
                            "resolve",
                            note="dispatched via command",
                        )
                    repo.upsert_terminal(
                        target.terminal_key,
                        paused=False,
                        pause_reason="",
                        consecutive_auto=0,
                        breaker_tripped=False,
                    )
                repo.mark_command(cmd.id, "done")
                results.append({"id": cmd.id, "action": cmd.action, "status": "done"})
                continue

            if cmd.action == "keys":
                target = _resolve_command_target(client, cmd.terminal_key)
                if cmd.expected_group and target.group != cmd.expected_group:
                    raise CommanderError(
                        "GROUP_MISMATCH",
                        f"expected group '{cmd.expected_group}' but live group is "
                        f"'{target.group or ''}'",
                    )
                keys = normalize_key_sequence(payload.get("keys"))
                delay_ms = normalize_key_delay_ms(payload.get("delay_ms"))
                if_status = normalize_keys_if_status(payload.get("if_status"))
                force = bool(payload.get("force", False))
                check_keys_preconditions(target, if_status=if_status)

                source = str(payload.get("source") or "")
                operator_direct = payload.get("operator_direct") is True and source != "cli"
                auth_method = str(payload.get("auth_method") or "")

                signals_map, _, _ = (
                    collect_signals(registry, [target]) if registry.signals else ({}, [], [])
                )
                entry = signals_map.get(target.terminal_key)
                ctx_signals: dict[str, Any] = {
                    **(entry.facts if entry is not None else {}),
                    "actor": cmd.actor,
                    "keys": keys,
                    "force": force,
                    "operator_direct": operator_direct,
                    "source": source,
                    "auth_method": auth_method,
                    "command_action": cmd.action,
                    "command_id": cmd.id,
                }
                audit_detail: dict[str, Any] = {
                    "keys": keys,
                    "delay_ms": delay_ms,
                    "force": force,
                    "command_id": cmd.id,
                    "operator_direct": operator_direct,
                }
                if if_status is not None:
                    audit_detail["if_status"] = if_status
                if source:
                    audit_detail["source"] = source
                if auth_method:
                    audit_detail["auth_method"] = auth_method

                guard = evaluate_guards(
                    registry.guards,
                    target,
                    text=f"[keys] {' '.join(keys)}",
                    action="broker_keys",
                    signals=ctx_signals,
                )
                if guard.verdict == "defer":
                    repo.append_audit(
                        actor=cmd.actor,
                        action="command_keys",
                        outcome="deferred",
                        terminal_key=target.terminal_key,
                        group_key=target.group,
                        rule_id=guard.rule_id,
                        detail={**audit_detail, "reason": guard.reason},
                    )
                    err = f"deferred by guard '{guard.rule_id}': {guard.reason}"
                    repo.mark_command(cmd.id, "failed", error=err)
                    results.append(
                        {
                            "id": cmd.id,
                            "action": cmd.action,
                            "status": "failed",
                            "rule_id": guard.rule_id,
                            "error": err,
                        }
                    )
                    continue
                if guard.verdict in ("deny", "escalate"):
                    repo.append_audit(
                        actor=cmd.actor,
                        action="command_keys",
                        outcome=guard.verdict,
                        terminal_key=target.terminal_key,
                        group_key=target.group,
                        rule_id=guard.rule_id,
                        detail={**audit_detail, "reason": guard.reason},
                    )
                    if guard.verdict == "escalate" and not operator_direct:
                        repo.upsert_decision(
                            dedupe_key=f"guard:{guard.rule_id}:{target.terminal_key}",
                            terminal_key=target.terminal_key,
                            group_key=target.group,
                            category="policy",
                            summary=guard.reason,
                            recommendation=format_guard_recommendation(
                                guard,
                                has_reply_prompt=False,
                            ),
                            reply_prompt="",
                            detail={
                                "rule_id": guard.rule_id,
                                "verdict": guard.verdict,
                                "actor": cmd.actor,
                                "keys": keys,
                            },
                            terminal_turn=target.turn,
                            terminal_status=target.effective_status,
                            reopen=True,
                        )
                        _emit_notifications(
                            registry,
                            NotificationEvent(
                                dedupe_key=f"guard:{guard.rule_id}:{target.terminal_key}",
                                kind="policy_escalate",
                                title=f"Policy escalation on {target.name or target.address}",
                                summary=guard.reason,
                                terminal_key=target.terminal_key,
                                group_key=target.group,
                            ),
                            repo=repo,
                        )
                    err = f"blocked by guard '{guard.rule_id}': {guard.reason}"
                    repo.mark_command(cmd.id, "failed", error=err)
                    results.append(
                        {
                            "id": cmd.id,
                            "action": cmd.action,
                            "status": "failed",
                            "rule_id": guard.rule_id,
                            "error": err,
                        }
                    )
                    continue
                dispatch_keys_to_hc(client, target.address, keys, delay_ms=delay_ms)
                repo.append_audit(
                    actor=cmd.actor,
                    action="command_keys",
                    outcome="ok",
                    terminal_key=target.terminal_key,
                    group_key=target.group,
                    rule_id=guard.rule_id,
                    detail=audit_detail,
                )
                repo.mark_command(cmd.id, "done")
                results.append({"id": cmd.id, "action": cmd.action, "status": "done"})
                continue

            if cmd.action == "auto_mode":
                mode = str(payload.get("mode", "")).strip()
                if mode not in ("auto", "watch_only", "off"):
                    raise ValueError(f"unsupported auto_mode: {mode!r}")
                if mode == "auto":
                    repo.set_meta("auto_decide_enabled", "1")
                    repo.set_meta("watch_only", "0")
                elif mode == "watch_only":
                    repo.set_meta("auto_decide_enabled", "0")
                    repo.set_meta("watch_only", "1")
                else:
                    repo.set_meta("auto_decide_enabled", "0")
                    repo.set_meta("watch_only", "0")
                repo.mark_command(cmd.id, "done")
                repo.append_audit(
                    actor=cmd.actor,
                    action="auto_mode",
                    outcome="ok",
                    terminal_key=cmd.terminal_key,
                    detail={"mode": mode, "command_id": cmd.id},
                )
                results.append({"id": cmd.id, "action": cmd.action, "status": "done", "mode": mode})
                continue

            if cmd.action == "spawn":
                group = str(payload.get("group", "")).strip()
                if not group:
                    raise ValueError("spawn requires non-empty group")
                cwd_val = payload.get("cwd")
                name_val = payload.get("name")
                role_val = str(payload.get("role") or "lead").strip() or "lead"
                launcher_val = payload.get("launcher")
                template_val = payload.get("template")
                prompt_val = payload.get("prompt")
                model_val = payload.get("model")
                effort_val = payload.get("effort")
                on_existing_val = str(payload.get("on_existing") or "fail").strip() or "fail"
                create_cwd_val = bool(payload.get("create_cwd", False))
                spawn_res = spawn_target(
                    client,
                    repo,
                    config,
                    registry,
                    group=group,
                    cwd=(
                        str(cwd_val).strip()
                        if isinstance(cwd_val, str) and cwd_val.strip()
                        else None
                    ),
                    name=(
                        str(name_val).strip()
                        if isinstance(name_val, str) and name_val.strip()
                        else None
                    ),
                    role=role_val,
                    launcher=(
                        str(launcher_val).strip()
                        if isinstance(launcher_val, str) and launcher_val.strip()
                        else None
                    ),
                    template=(
                        str(template_val).strip()
                        if isinstance(template_val, str) and template_val.strip()
                        else None
                    ),
                    prompt=(
                        str(prompt_val)
                        if isinstance(prompt_val, str) and prompt_val.strip()
                        else None
                    ),
                    on_existing=on_existing_val,
                    actor=cmd.actor,
                    model=(
                        str(model_val).strip()
                        if isinstance(model_val, str) and model_val.strip()
                        else None
                    ),
                    effort=(
                        str(effort_val).strip()
                        if isinstance(effort_val, str) and effort_val.strip()
                        else None
                    ),
                    create_cwd=create_cwd_val,
                )
                repo.mark_command(cmd.id, "done")
                results.append(
                    {
                        "id": cmd.id,
                        "action": cmd.action,
                        "status": "done",
                        "terminal_key": spawn_res.get("terminal_key"),
                    }
                )
                continue

            if cmd.action == "close":
                target = _resolve_command_target(client, cmd.terminal_key)
                if cmd.expected_group and target.group != cmd.expected_group:
                    raise CommanderError(
                        "GROUP_MISMATCH",
                        f"expected group '{cmd.expected_group}' but live group is "
                        f"'{target.group or ''}'",
                    )
                force = bool(payload.get("force", False))
                close_target(
                    client,
                    repo,
                    registry,
                    terminal=target.address,
                    force=force,
                    actor=cmd.actor,
                )
                repo.mark_command(cmd.id, "done")
                results.append({"id": cmd.id, "action": cmd.action, "status": "done"})
                continue

            if cmd.action == "interrupt":
                target = _resolve_command_target(client, cmd.terminal_key)
                if cmd.expected_group and target.group != cmd.expected_group:
                    raise CommanderError(
                        "GROUP_MISMATCH",
                        f"expected group '{cmd.expected_group}' but live group is "
                        f"'{target.group or ''}'",
                    )
                signals_map, _, _ = (
                    collect_signals(registry, [target]) if registry.signals else ({}, [], [])
                )
                entry = signals_map.get(target.terminal_key)
                ctx_signals = {**(entry.facts if entry is not None else {}), "actor": cmd.actor}
                guard = evaluate_guards(
                    registry.guards,
                    target,
                    text="[interrupt]",
                    action="broker_interrupt",
                    signals=ctx_signals,
                )
                if guard.verdict in ("deny", "escalate"):
                    repo.append_audit(
                        actor=cmd.actor,
                        action="command_interrupt",
                        outcome=guard.verdict,
                        terminal_key=target.terminal_key,
                        group_key=target.group,
                        rule_id=guard.rule_id,
                        detail={"reason": guard.reason},
                    )
                    if guard.verdict == "escalate":
                        repo.upsert_decision(
                            dedupe_key=f"guard:{guard.rule_id}:{target.terminal_key}",
                            terminal_key=target.terminal_key,
                            group_key=target.group,
                            category="policy",
                            summary=guard.reason,
                            recommendation=format_guard_recommendation(
                                guard,
                                has_reply_prompt=False,
                            ),
                            reply_prompt="",
                            detail={
                                "rule_id": guard.rule_id,
                                "verdict": guard.verdict,
                                "actor": cmd.actor,
                            },
                            terminal_turn=target.turn,
                            terminal_status=target.effective_status,
                            reopen=True,
                        )
                        _emit_notifications(
                            registry,
                            NotificationEvent(
                                dedupe_key=f"guard:{guard.rule_id}:{target.terminal_key}",
                                kind="policy_escalate",
                                title=f"Policy escalation on {target.name or target.address}",
                                summary=guard.reason,
                                terminal_key=target.terminal_key,
                                group_key=target.group,
                            ),
                            repo=repo,
                        )
                    err = f"blocked by guard '{guard.rule_id}': {guard.reason}"
                    repo.mark_command(cmd.id, "failed", error=err)
                    results.append(
                        {
                            "id": cmd.id,
                            "action": cmd.action,
                            "status": "failed",
                            "rule_id": guard.rule_id,
                            "error": err,
                        }
                    )
                    continue
                client.interrupt_terminal(target.address)
                repo.append_audit(
                    actor=cmd.actor,
                    action="command_interrupt",
                    outcome="ok",
                    terminal_key=target.terminal_key,
                    group_key=target.group,
                    rule_id=guard.rule_id,
                    detail={"command_id": cmd.id},
                )
                repo.mark_command(cmd.id, "done")
                results.append({"id": cmd.id, "action": cmd.action, "status": "done"})
                continue

            if cmd.action == "put":
                raw_file = str(payload.get("file_path", "")).strip()
                if not raw_file:
                    raise ValueError("put requires file_path")
                staged_path = Path(raw_file)
                name = str(payload.get("name", "")).strip() or staged_path.name
                send_prompt = str(payload.get("send_prompt", "") or "").strip()
                try:
                    target = _resolve_command_target(client, cmd.terminal_key)
                    if cmd.expected_group and target.group != cmd.expected_group:
                        raise CommanderError(
                            "GROUP_MISMATCH",
                            f"expected group '{cmd.expected_group}' but live group is "
                            f"'{target.group or ''}'",
                        )
                    raw_bytes = staged_path.read_bytes()
                    put_res = client.put_terminal(target.address, name, raw_bytes)
                    landed_path = str(put_res.get("path", ""))
                    repo.append_audit(
                        actor=cmd.actor,
                        action="command_put",
                        outcome="ok",
                        terminal_key=target.terminal_key,
                        group_key=target.group,
                        detail={
                            "name": name,
                            "path": landed_path,
                            "bytes": len(raw_bytes),
                            "command_id": cmd.id,
                        },
                    )
                    if send_prompt:
                        if "{path}" in send_prompt:
                            prompt_text = send_prompt.replace("{path}", landed_path)
                        else:
                            prompt_text = f"{send_prompt}\n{landed_path}"
                        source = str(payload.get("source") or "")
                        ok, rule_id, err = _guarded_dispatch(
                            client,
                            repo,
                            registry,
                            actor=cmd.actor,
                            target=target,
                            text=prompt_text,
                            if_status=payload.get("if_status"),
                            force=bool(payload.get("force", False)),
                            operator_direct=(
                                payload.get("operator_direct") is True and source != "cli"
                            ),
                            source=source,
                            auth_method=str(payload.get("auth_method") or ""),
                            operator_confirmed=payload.get("operator_confirmed") is True,
                            override_mutex=payload.get("override_mutex") is True,
                            command_id=cmd.id,
                            command_action=cmd.action,
                        )
                        if not ok:
                            repo.mark_command(cmd.id, "failed", error=err)
                            results.append(
                                {
                                    "id": cmd.id,
                                    "action": cmd.action,
                                    "status": "failed",
                                    "rule_id": rule_id,
                                    "error": err,
                                    "path": landed_path,
                                }
                            )
                            continue
                    repo.mark_command(cmd.id, "done")
                    results.append(
                        {
                            "id": cmd.id,
                            "action": cmd.action,
                            "status": "done",
                            "path": landed_path,
                        }
                    )
                    continue
                finally:
                    try:
                        staged_path.unlink(missing_ok=True)
                    except OSError:
                        pass

            if cmd.action == "plugin_action":
                plugin_id = str(payload.get("plugin_id") or "").strip()
                action_id = str(payload.get("action_id") or "").strip()
                action_params = payload.get("params")
                if not plugin_id or not action_id:
                    raise ValueError("plugin_action requires plugin_id and action_id")
                if action_params is None:
                    action_params = {}
                if not isinstance(action_params, dict):
                    raise ValueError("plugin_action params must be a JSON object")
                handler = registry.action_handlers.get((plugin_id, action_id))
                if handler is None:
                    raise CommanderError(
                        "UNKNOWN_PLUGIN_ACTION",
                        f"no plugin action registered for {plugin_id}:{action_id}",
                    )
                ctx = PluginActionContext(
                    client=client,
                    repo=repo,
                    config=config,
                    registry=registry,
                    actor=cmd.actor,
                )
                act_res = handler.execute(action_id, action_params, ctx)
                if act_res.ok:
                    repo.mark_command(cmd.id, "done")
                    repo.append_audit(
                        actor=cmd.actor,
                        action=f"plugin:{plugin_id}:{action_id}",
                        outcome="ok",
                        terminal_key=cmd.terminal_key,
                        group_key=cmd.expected_group,
                        detail={
                            "command_id": cmd.id,
                            "message": act_res.message,
                            "data": act_res.data,
                        },
                    )
                    results.append(
                        {
                            "id": cmd.id,
                            "action": cmd.action,
                            "status": "done",
                            "plugin_id": plugin_id,
                            "action_id": action_id,
                            "message": act_res.message,
                            "data": act_res.data,
                        }
                    )
                else:
                    err_msg = act_res.message or f"plugin action {plugin_id}:{action_id} failed"
                    repo.mark_command(cmd.id, "failed", error=err_msg)
                    repo.append_audit(
                        actor=cmd.actor,
                        action=f"plugin:{plugin_id}:{action_id}",
                        outcome="failed",
                        terminal_key=cmd.terminal_key,
                        group_key=cmd.expected_group,
                        detail={"command_id": cmd.id, "error": err_msg, "data": act_res.data},
                    )
                    results.append(
                        {
                            "id": cmd.id,
                            "action": cmd.action,
                            "status": "failed",
                            "plugin_id": plugin_id,
                            "action_id": action_id,
                            "error": err_msg,
                        }
                    )
                continue

            raise ValueError(f"unsupported operator command action: {cmd.action!r}")
        except CommanderError as exc:
            err_msg = (
                f"{exc.code}: {exc.message} ({exc.fix})"
                if exc.fix
                else f"{exc.code}: {exc.message}"
            )
            repo.mark_command(cmd.id, "failed", error=err_msg)
            err_detail: dict[str, Any] = {
                "command_id": cmd.id,
                "code": exc.code,
                "error": exc.message,
            }
            if exc.fix:
                err_detail["fix"] = exc.fix
            repo.append_audit(
                actor=cmd.actor,
                action=cmd.action,
                outcome="failed",
                terminal_key=cmd.terminal_key,
                group_key=cmd.expected_group,
                detail=err_detail,
            )
            results.append(
                {
                    "id": cmd.id,
                    "action": cmd.action,
                    "status": "failed",
                    "code": exc.code,
                    "error": err_msg,
                }
            )
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            repo.mark_command(cmd.id, "failed", error=err_msg)
            repo.append_audit(
                actor=cmd.actor,
                action=cmd.action,
                outcome="failed",
                terminal_key=cmd.terminal_key,
                group_key=cmd.expected_group,
                detail={"command_id": cmd.id, "error": err_msg},
            )
            results.append(
                {"id": cmd.id, "action": cmd.action, "status": "failed", "error": err_msg}
            )
    return results


def run_watcher_tick(
    client: HcClient,
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    last_runs: dict[str, float],
    now_epoch: float | None = None,
) -> list[dict[str, Any]]:
    """Execute due Watcher plugins and dispatch their emitted WatchIntents."""
    if not registry.watchers:
        return []
    now = now_epoch if now_epoch is not None else time.time()
    due = []
    for watcher in registry.watchers:
        interval = max(0, int(getattr(watcher, "interval_seconds", 60)))
        prev = last_runs.get(watcher.plugin_id, 0.0)
        if prev > 0.0 and (now - prev) < interval:
            continue
        due.append(watcher)
    if not due:
        return []
    targets = client.list_terminals(all=False)
    target_by_key = {t.terminal_key: t for t in targets}
    signals_map, _, _ = collect_signals(registry, targets) if registry.signals else ({}, [], [])
    ctx = WatcherContext(
        client=client,
        repo=repo,
        config=config,
        registry=registry,
        targets=targets,
        signals=signals_map,
    )
    outcomes: list[dict[str, Any]] = []
    for watcher in due:
        last_runs[watcher.plugin_id] = now
        try:
            intents = watcher.tick(ctx)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            _safe_append_audit(
                repo,
                actor=f"watcher:{watcher.plugin_id}",
                action="watcher_tick",
                outcome="error",
                detail={"error": err},
            )
            outcomes.append({"plugin_id": watcher.plugin_id, "outcome": "error", "error": err})
            continue

        for intent in intents:
            try:
                if intent.kind == "spawn":
                    payload = intent.payload
                    res = spawn_target(
                        client,
                        repo,
                        config,
                        registry,
                        group=str(payload["group"]),
                        cwd=payload.get("cwd"),
                        name=payload.get("name"),
                        role=str(payload.get("role", "worker")),
                        launcher=payload.get("launcher"),
                        template=payload.get("template"),
                        labels=payload.get("labels"),
                        prompt=payload.get("prompt"),
                        on_existing=str(payload.get("on_existing", "reuse")),
                        provisioner=payload.get("provisioner"),
                        actor=f"watcher:{watcher.plugin_id}",
                    )
                    outcomes.append(
                        {
                            "plugin_id": watcher.plugin_id,
                            "kind": "spawn",
                            "key": intent.key,
                            "outcome": "ok",
                            "terminal_key": res.get("terminal_key"),
                        }
                    )
                elif intent.kind == "send":
                    payload = intent.payload
                    send_target(
                        client,
                        repo,
                        config,
                        registry,
                        terminal=str(payload["terminal"]),
                        text=str(payload["text"]),
                        if_status=payload.get("if_status"),
                        actor=f"watcher:{watcher.plugin_id}",
                    )
                    outcomes.append(
                        {
                            "plugin_id": watcher.plugin_id,
                            "kind": "send",
                            "key": intent.key,
                            "outcome": "ok",
                        }
                    )
                elif intent.kind == "notify":
                    payload = intent.payload
                    event = NotificationEvent(
                        dedupe_key=str(
                            payload.get("dedupe_key", f"{watcher.plugin_id}:{intent.key}")
                        ),
                        kind=str(payload.get("kind", "watcher_notify")),
                        title=str(payload.get("title", watcher.plugin_id)),
                        summary=str(payload.get("summary", "")),
                        terminal_key=payload.get("terminal_key"),
                        group_key=payload.get("group_key"),
                        metadata=dict(payload.get("metadata", {})),
                    )
                    _emit_notifications(registry, event, repo=repo)
                    outcomes.append(
                        {
                            "plugin_id": watcher.plugin_id,
                            "kind": "notify",
                            "key": intent.key,
                            "outcome": "ok",
                        }
                    )
                elif intent.kind == "decision":
                    payload = intent.payload
                    dec_tkey = str(payload.get("terminal_key", ""))
                    w_target = target_by_key.get(dec_tkey)
                    dec = repo.upsert_decision(
                        dedupe_key=str(
                            payload.get("dedupe_key", f"{watcher.plugin_id}:{intent.key}")
                        ),
                        terminal_key=dec_tkey,
                        group_key=payload.get("group_key"),
                        category=str(payload.get("category", watcher.plugin_id)),
                        summary=str(payload.get("summary", "")),
                        recommendation=str(payload.get("recommendation", "")),
                        reply_prompt=str(payload.get("reply_prompt", "")).strip(),
                        detail=dict(payload.get("detail", {})),
                        terminal_turn=w_target.turn if w_target is not None else None,
                        terminal_status=(w_target.effective_status if w_target is not None else ""),
                    )
                    _emit_notifications(
                        registry,
                        NotificationEvent(
                            dedupe_key=dec.dedupe_key,
                            kind="watcher_decision",
                            title=f"Decision #{dec.id} ({dec.group_key or dec.terminal_key})",
                            summary=dec.summary,
                            terminal_key=dec.terminal_key or None,
                            group_key=dec.group_key,
                        ),
                        repo=repo,
                    )
                    outcomes.append(
                        {
                            "plugin_id": watcher.plugin_id,
                            "kind": "decision",
                            "key": intent.key,
                            "outcome": "ok",
                            "decision_id": dec.id,
                        }
                    )
            except Exception as exc:
                err = f"{type(exc).__name__}: {exc}"
                repo.append_audit(
                    actor=f"watcher:{watcher.plugin_id}",
                    action=f"watcher_{intent.kind}",
                    outcome="error",
                    detail={"key": intent.key, "error": err},
                )
                outcomes.append(
                    {
                        "plugin_id": watcher.plugin_id,
                        "kind": intent.kind,
                        "key": intent.key,
                        "outcome": "error",
                        "error": err,
                    }
                )
    return outcomes


def _probe_wait_state_changes(
    client: HcClient,
    repo: StateRepo,
    registry: PluginRegistry,
    *,
    last_runs: dict[str, float],
    probe_interval: float = 30.0,
) -> bool:
    if not registry.signals:
        return False
    now_epoch = time.time()
    prev_probe = last_runs.get("__wait_probe__", 0.0)
    if prev_probe > 0.0 and (now_epoch - prev_probe) < probe_interval:
        return False
    last_runs["__wait_probe__"] = now_epoch

    live_targets = [t for t in client.list_terminals(all=False) if t.state == "live"]
    if not live_targets:
        return False
    signals_map, _, _ = collect_signals(registry, live_targets)
    changed = False
    for target in live_targets:
        db_row = repo.get_terminal(target.terminal_key)
        prev_wait_raw = (db_row or {}).get("wait_state_json")
        prev_wait = None
        if prev_wait_raw:
            try:
                prev_wait = json.loads(prev_wait_raw)
            except json.JSONDecodeError:
                prev_wait = None
        sig_entry = signals_map.get(target.terminal_key)
        live_wait = (
            to_jsonable(sig_entry.wait_state)
            if sig_entry is not None and sig_entry.wait_state is not None
            else None
        )
        if target.effective_status == "working":
            if prev_wait is not None:
                repo.upsert_terminal(target.terminal_key, wait_state=None)
            continue
        if live_wait is not None:
            prev_sig = (prev_wait or {}).get("signature") if isinstance(prev_wait, dict) else None
            live_sig = live_wait.get("signature")
            prev_kind = (prev_wait or {}).get("kind") if isinstance(prev_wait, dict) else None
            if (
                prev_wait is None
                or (live_sig and live_sig != prev_sig)
                or live_wait.get("kind") != prev_kind
            ):
                repo.upsert_terminal(target.terminal_key, wait_state=live_wait)
                if prev_wait is not None and live_wait.get("kind") != "orchestrator":
                    changed = True
        elif isinstance(prev_wait, dict) and prev_wait.get("kind") in (
            "ci",
            "external_review",
            "orchestrator",
        ):
            repo.upsert_terminal(target.terminal_key, wait_state=None)
            if target.is_managed or target.reported:
                changed = True
    return changed


def run_daemon_once(
    client: HcClient,
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    last_runs: dict[str, float] | None = None,
    run_decide: bool = False,
) -> dict[str, Any]:
    """Run a single deterministic daemon pass (commands, reconcile, watchers, optional decide)."""
    now_epoch = time.time()
    if (
        last_runs is None
        or (now_epoch - last_runs.get("__heartbeat__", 0.0)) >= _HEARTBEAT_INTERVAL_SECONDS
    ):
        repo.set_meta("daemon_heartbeat_at", utc_now_iso())
        if last_runs is not None:
            last_runs["__heartbeat__"] = now_epoch
    runs_map = last_runs if last_runs is not None else {}
    commands = process_pending_commands(client, repo, config, registry)
    transitions: list[dict[str, Any]] = []
    reconciled = reconcile_terminal_activity(client, repo, transitions=transitions)
    watchers = run_watcher_tick(
        client,
        repo,
        config,
        registry,
        last_runs=runs_map,
    )
    reminders = run_decision_reminders(repo, config, registry)
    wait_changed = (
        False
        if run_decide
        else _probe_wait_state_changes(client, repo, registry, last_runs=runs_map)
    )
    decide_res: dict[str, Any] | None = None
    if run_decide:
        decide_res = run_decide_cycle(client, repo, config, registry)
    needs_fast_decide = bool(transitions) or wait_changed
    fast_decide_urgent = any(bool(t.get("urgent")) for t in transitions)
    return {
        "commands": commands,
        "reconciled": reconciled,
        "watchers": watchers,
        "reminders": reminders,
        "needs_fast_decide": needs_fast_decide,
        "fast_decide_urgent": fast_decide_urgent,
        "decide": decide_res,
    }


def _start_event_thread(
    *,
    session: str | None,
    socket_path: str | None,
    wake_event: threading.Event,
    stop_event: threading.Event,
) -> threading.Thread:
    def _runner() -> None:
        backoff = 0.5
        while not stop_event.is_set():
            try:
                with HcClient(session=session, socket_path=socket_path) as sub:
                    _, events = sub.subscribe_events(docs=["hcc.*"], event_timeout=1.0)
                    backoff = 0.5
                    for ev in events:
                        if stop_event.is_set():
                            return
                        if ev.get("type") != "heartbeat":
                            wake_event.set()
            except Exception:
                if stop_event.is_set():
                    return
                stop_event.wait(backoff)
                backoff = min(backoff * 2.0, 10.0)

    thread = threading.Thread(target=_runner, name="hcc-events", daemon=True)
    thread.start()
    return thread


def _start_decide_thread(
    *,
    config: CommanderConfig,
    registry: PluginRegistry,
    session: str | None,
    socket_path: str | None,
    db_path: Path,
    stop_event: threading.Event,
    wake_event: threading.Event,
    on_finish: Callable[[bool, str], None],
) -> threading.Thread:
    def _worker() -> None:
        ok = False
        err_msg = ""
        try:
            with (
                HcClient(session=session, socket_path=socket_path) as decide_client,
                StateRepo(db_path) as decide_repo,
            ):
                run_decide_cycle(
                    decide_client,
                    decide_repo,
                    config,
                    registry,
                    cancel_event=stop_event,
                )
            ok = True
        except Exception as exc:
            if not stop_event.is_set():
                is_domain = isinstance(exc, CommanderError)
                if is_domain and exc.code == "LLM_CANCELLED":
                    ok = True
                else:
                    err_msg = exc.message if is_domain else f"{type(exc).__name__}: {exc}"
        finally:
            on_finish(ok, err_msg)
            wake_event.set()

    thread = threading.Thread(target=_worker, name="hcc-decider", daemon=True)
    thread.start()
    return thread


def run_daemon_loop(
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    session: str | None = None,
    socket_path: str | None = None,
    state_dir: Path | None = None,
    poll_interval: float = 2.0,
    once: bool = False,
) -> dict[str, Any]:
    """Run the persistent daemon loop or a single `--once` pass under daemon.lock."""
    resolved_state = state_dir if state_dir is not None else default_state_dir()
    resolved_key = resolved_state.resolve()
    lock_fh = acquire_daemon_lock(resolved_state)
    db_path = resolved_state / "state.db"
    wake_pid_path = resolved_state / "daemon.wake.pid"

    stop_event = threading.Event()
    wake_event = threading.Event()
    signal_count = 0

    def _on_signal(signum: int, _frame: Any) -> None:
        nonlocal signal_count
        signal_count += 1
        stop_event.set()
        wake_event.set()
        if signal_count == 1:
            os.write(2, f"hcc daemon received signal {signum}, stopping\n".encode())

    def _on_wake(_signum: int, _frame: Any) -> None:
        wake_event.set()

    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_term = signal.getsignal(signal.SIGTERM)
    prev_int = signal.getsignal(signal.SIGINT)
    prev_usr1: Any = None
    usr1_installed = False
    wake_registered = False
    wake_pid_written = False
    if is_main_thread:
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)
        if not once and hasattr(signal, "SIGUSR1"):
            prev_usr1 = signal.getsignal(signal.SIGUSR1)
            signal.signal(signal.SIGUSR1, _on_wake)
            usr1_installed = True

    try:
        if not once:
            with _ACTIVE_WAKE_LOCK:
                _ACTIVE_WAKE_EVENTS[resolved_key] = wake_event
            wake_registered = True
            if usr1_installed:
                wake_pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
                wake_pid_written = True

        with StateRepo(db_path) as repo:
            repo.set_meta("daemon_pid", str(os.getpid()))
            repo.set_meta("daemon_started_at", utc_now_iso())
            repo.set_meta("daemon_heartbeat_at", utc_now_iso())
            last_runs: dict[str, float] = {}

            if once:
                enabled = repo.get_meta("auto_decide_enabled", "0") == "1"
                watch_only = repo.get_meta("watch_only", "0") == "1"
                with HcClient(session=session, socket_path=socket_path) as client:
                    return run_daemon_once(
                        client,
                        repo,
                        config,
                        registry,
                        last_runs=last_runs,
                        run_decide=(enabled and not watch_only),
                    )

            evt_thread = _start_event_thread(
                session=session,
                socket_path=socket_path,
                wake_event=wake_event,
                stop_event=stop_event,
            )
            last_decide_epoch = 0.0
            decide_failed = False
            pending_fast_decide_at: float | None = None
            decide_lock = threading.Lock()
            decide_thread: threading.Thread | None = None
            pending_decide_result: tuple[bool, str] | None = None

            def _on_decide_finish(ok: bool, err_msg: str) -> None:
                nonlocal pending_decide_result
                with decide_lock:
                    pending_decide_result = (ok, err_msg)

            def _drain_decide_result() -> None:
                nonlocal decide_failed, decide_thread, pending_decide_result
                with decide_lock:
                    res = pending_decide_result
                    pending_decide_result = None
                if res is not None:
                    ok, err_msg = res
                    if ok:
                        decide_failed = False
                        try:
                            if repo.get_meta("last_error", ""):
                                _safe_set_meta(repo, "last_error", "")
                        except sqlite3.OperationalError as exc:
                            print(
                                f"hcc daemon warning: get_meta('last_error') failed: {exc}",
                                file=sys.stderr,
                            )
                    elif not stop_event.is_set():
                        decide_failed = True
                        _safe_set_meta(repo, "last_error", err_msg)
                if decide_thread is not None and not decide_thread.is_alive():
                    decide_thread = None

            try:
                while not stop_event.is_set():
                    wake_event.clear()
                    _drain_decide_result()
                    try:
                        enabled = repo.get_meta("auto_decide_enabled", "0") == "1"
                        watch_only = repo.get_meta("watch_only", "0") == "1"
                    except sqlite3.OperationalError as exc:
                        print(f"hcc daemon warning: meta read failed: {exc}", file=sys.stderr)
                        if not stop_event.is_set():
                            wake_event.wait(poll_interval)
                        continue
                    now_epoch = time.time()
                    decide_busy = decide_thread is not None and decide_thread.is_alive()
                    interval_due = (
                        now_epoch - last_decide_epoch
                    ) >= config.core.decide_interval_seconds
                    fast_due = (
                        pending_fast_decide_at is not None
                        and now_epoch >= pending_fast_decide_at
                        and not decide_failed
                    )
                    should_decide = (
                        enabled
                        and not watch_only
                        and not decide_busy
                        and (interval_due or fast_due)
                    )
                    if should_decide:
                        # Count the attempt, not the success, so a failing LLM waits
                        # for the next interval instead of being called every tick.
                        last_decide_epoch = now_epoch
                        decide_failed = True
                        pending_fast_decide_at = None
                        decide_thread = _start_decide_thread(
                            config=config,
                            registry=registry,
                            session=session,
                            socket_path=socket_path,
                            db_path=db_path,
                            stop_event=stop_event,
                            wake_event=wake_event,
                            on_finish=_on_decide_finish,
                        )
                    try:
                        with HcClient(session=session, socket_path=socket_path) as client:
                            if repo.get_meta("hc_connected") != "1":
                                repo.set_meta("hc_connected", "1")
                            once_res = run_daemon_once(
                                client,
                                repo,
                                config,
                                registry,
                                last_runs=last_runs,
                                run_decide=False,
                            )
                        _drain_decide_result()
                        if (
                            not should_decide
                            and enabled
                            and not watch_only
                            and not decide_failed
                            and isinstance(once_res, dict)
                            and once_res.get("needs_fast_decide")
                            and config.core.event_decide_debounce_seconds > 0
                        ):
                            delay = (
                                0.0
                                if once_res.get("fast_decide_urgent")
                                else float(config.core.event_decide_debounce_seconds)
                            )
                            target_at = now_epoch + delay
                            if pending_fast_decide_at is None or target_at < pending_fast_decide_at:
                                pending_fast_decide_at = target_at
                        if not (enabled and decide_failed) and repo.get_meta("last_error", ""):
                            _safe_set_meta(repo, "last_error", "")
                    except Exception as exc:
                        # Stopping the service also kills a running LLM; that is not an error.
                        if not stop_event.is_set():
                            is_domain = isinstance(exc, CommanderError)
                            if is_domain and exc.code == "HC_UNAVAILABLE":
                                _safe_set_meta(repo, "hc_connected", "0")
                            message = exc.message if is_domain else f"{type(exc).__name__}: {exc}"
                            _safe_set_meta(repo, "last_error", message)

                    if not stop_event.is_set():
                        wait_s = poll_interval
                        if pending_fast_decide_at is not None:
                            wait_s = min(
                                poll_interval, max(0.2, pending_fast_decide_at - time.time())
                            )
                        wake_event.wait(wait_s)
            finally:
                stop_event.set()
                evt_thread.join(timeout=2.0)
                if decide_thread is not None and decide_thread.is_alive():
                    decide_thread.join(timeout=5.0)
                _safe_set_meta(repo, "daemon_pid", "")
            return {"stopped": True}
    finally:
        if wake_registered:
            with _ACTIVE_WAKE_LOCK:
                if _ACTIVE_WAKE_EVENTS.get(resolved_key) is wake_event:
                    _ACTIVE_WAKE_EVENTS.pop(resolved_key, None)
        if wake_pid_written:
            wake_pid_path.unlink(missing_ok=True)
        if usr1_installed:
            signal.signal(signal.SIGUSR1, prev_usr1)
        if is_main_thread:
            signal.signal(signal.SIGTERM, prev_term)
            signal.signal(signal.SIGINT, prev_int)
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fh.close()


def _pid_alive(raw_pid: str | None) -> int | None:
    if not raw_pid:
        return None
    try:
        pid = int(raw_pid)
    except ValueError:
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return pid


def get_auto_status(
    repo: StateRepo,
    config: CommanderConfig,
    *,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only status summary for auto mode, daemon liveness, and queue counts."""
    pid = _pid_alive(repo.get_meta("daemon_pid"))
    enabled = repo.get_meta("auto_decide_enabled", "0") == "1"
    watch_only = repo.get_meta("watch_only", "0") == "1"
    if enabled and not watch_only:
        mode = "auto"
    elif watch_only:
        mode = "watch_only"
    else:
        mode = "off"

    resolved_state = state_dir if state_dir is not None else default_state_dir()
    open_decisions = repo.list_decisions(status="open")
    pending_commands = repo.list_commands(status="pending")
    paused_terminals = [
        row for row in repo.list_terminals() if row.get("paused") and not row.get("finished_at")
    ]
    return {
        "effective_mode": mode,
        "auto_decide_enabled": enabled,
        "watch_only": watch_only,
        "daemon_running": pid is not None,
        "daemon_pid": pid,
        "daemon_started_at": repo.get_meta("daemon_started_at"),
        "daemon_heartbeat_at": repo.get_meta("daemon_heartbeat_at"),
        "last_decide_at": repo.get_meta("last_decide_at"),
        "hc_connected": repo.get_meta("hc_connected") == "1",
        "last_error": repo.get_meta("last_error", ""),
        "open_decisions": len(open_decisions),
        "pending_commands": len(pending_commands),
        "paused_terminals": len(paused_terminals),
        "decide_interval_seconds": config.core.decide_interval_seconds,
        "state_dir": str(resolved_state),
    }


def evaluate_doctor(
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    session: str | None = None,
    socket_path: str | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only prerequisite checks for hc socket, state.db, plugins, LLM, and systemd."""
    checks: list[dict[str, Any]] = []

    # 1. hc socket
    try:
        with HcClient(session=session, socket_path=socket_path) as client:
            st = client.server_status()
            checks.append(
                {
                    "name": "hc_socket",
                    "ok": True,
                    "detail": f"connected core={st.get('core', {}).get('name', '')} "
                    f"v{st.get('version', '')}",
                }
            )
    except CommanderError as exc:
        checks.append({"name": "hc_socket", "ok": False, "detail": exc.message})

    # 2. state.db
    resolved_state = state_dir if state_dir is not None else default_state_dir()
    db_path = resolved_state / "state.db"
    if db_path.exists():
        try:
            with StateRepo(db_path, readonly=True) as ro:
                ro.get_meta("daemon_pid")
            checks.append({"name": "state_db", "ok": True, "detail": str(db_path)})
        except Exception as exc:
            checks.append({"name": "state_db", "ok": False, "detail": str(exc)})
    else:
        checks.append(
            {
                "name": "state_db",
                "ok": True,
                "detail": f"not initialized yet ({db_path})",
            }
        )

    # 3. plugins
    plugin_errors = [d for d in registry.diagnostics if d.status == "error"]
    checks.append(
        {
            "name": "plugins",
            "ok": len(plugin_errors) == 0,
            "detail": (f"{len(registry.loaded_plugins)} loaded, {len(plugin_errors)} errors"),
        }
    )

    # 4. script-mode LLM launcher (primary + fallbacks)
    try:
        candidates = resolve_script_llm_candidates(config, config.llm.decider_launcher)
        installed = [c for c in candidates if shutil.which(c.executable) is not None]
        primary = candidates[0]
        parts = [
            f"{c.name} ({c.executable})"
            + ("" if shutil.which(c.executable) is not None else " [missing]")
            for c in candidates
        ]
        checks.append(
            {
                "name": "llm_launcher",
                "ok": len(installed) > 0,
                "detail": f"primary={primary.name}; chain: {', '.join(parts)}",
            }
        )
    except CommanderError as exc:
        checks.append({"name": "llm_launcher", "ok": False, "detail": exc.message})

    # 5. systemd --user availability (optional info check)
    systemctl = shutil.which("systemctl")
    checks.append(
        {
            "name": "systemd_user",
            "ok": systemctl is not None,
            "detail": systemctl or "systemctl not found on PATH",
            "optional": True,
        }
    )

    healthy = all(c["ok"] for c in checks if not c.get("optional"))
    return {
        "healthy": healthy,
        "checks": to_jsonable(checks),
    }
