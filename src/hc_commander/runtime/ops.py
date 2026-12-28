"""Core orchestration operations over herdr-core, state.db, and plugins."""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from hc_commander.config import CommanderConfig, is_cwd_trusted
from hc_commander.domain.blocked import (
    BlockedDispatchPlan,
    get_blocked_kind,
    plan_blocked_dispatch,
)
from hc_commander.domain.keys import (
    check_keys_preconditions,
    normalize_key_delay_ms,
    normalize_key_sequence,
    normalize_keys_if_status,
)
from hc_commander.domain.models import (
    CloseAudit,
    CloseCheckItem,
    CommanderError,
    HandoffRecord,
    NotificationEvent,
    SignalEntry,
    Target,
    WorkSpec,
    classify_attention_state,
    resolve_wait_state,
    to_jsonable,
)
from hc_commander.domain.policy import evaluate_guards, format_guard_recommendation
from hc_commander.plugins.api import PluginRegistry
from hc_commander.plugins.builtins import resolve_interactive_launcher
from hc_commander.runtime.trust import (
    ensure_claude_trusted_cwd,
    inject_agy_trust_args,
    inject_codex_trust_args,
)
from hc_commander.store.repo import StateRepo, utc_now_iso
from hc_commander.transport.hc_client import HcClient
from hc_commander.transport.herdr_app import parse_herdr_app_doc
from hc_commander.web.push import dispatch_webpush_notifications

__all__ = [
    "collect_signals",
    "get_status",
    "find_targets",
    "spawn_target",
    "resolve_send_if_status",
    "dispatch_terminal_send",
    "send_target",
    "dispatch_keys_to_hc",
    "keys_target",
    "close_target",
    "handoff_write",
    "handoff_read",
]


# Agent CLIs need seconds to boot; input typed earlier lands in the pty and is lost.
PROMPT_READY_TIMEOUT_SECONDS = 30.0
PROMPT_READY_POLL_SECONDS = 0.25


def _emit_notifications(
    registry: PluginRegistry,
    event: NotificationEvent,
    *,
    repo: StateRepo | None = None,
) -> list[str]:
    warnings: list[str] = []
    for name, notifier in registry.notifiers.items():
        try:
            notifier.send(event)
        except Exception as exc:
            warnings.append(f"notifier:{name}: {type(exc).__name__}: {exc}")
    warnings.extend(dispatch_webpush_notifications(repo, event))
    return warnings


def collect_signals(
    registry: PluginRegistry,
    targets: Sequence[Target],
) -> tuple[dict[str, SignalEntry], list[dict[str, Any]], list[str]]:
    """Run all SignalProvider plugins fail-open and merge per-target entries."""
    merged: dict[str, SignalEntry] = {}
    banners: list[dict[str, Any]] = []
    warnings: list[str] = []
    for provider in registry.signals:
        try:
            batch = provider.collect(targets)
        except Exception as exc:
            warnings.append(f"signal:{provider.plugin_id}: {type(exc).__name__}: {exc}")
            continue
        banners.extend(dict(b) for b in batch.banners)
        warnings.extend(batch.warnings)
        for tkey, entry in batch.entries.items():
            prev = merged.get(tkey)
            if prev is None:
                merged[tkey] = entry
            else:
                merged[tkey] = SignalEntry(
                    target_key=tkey,
                    facts={**prev.facts, **entry.facts},
                    badges=prev.badges + entry.badges,
                    links=prev.links + entry.links,
                    wait_state=prev.wait_state or entry.wait_state,
                )
    return merged, banners, warnings


def _read_herdr_app_hints(client: HcClient) -> dict[str, Any]:
    try:
        doc_val, _ = client.doc_get("herdr-app")
    except CommanderError:
        return {}
    return parse_herdr_app_doc(doc_val)


def _resolve_target(client: HcClient, terminal: str) -> Target:
    return client.get_terminal(terminal)


def _match_cwd(target_cwd: str, wanted_cwd: str) -> bool:
    try:
        return Path(target_cwd).resolve() == Path(wanted_cwd).expanduser().resolve()
    except OSError:
        return target_cwd == wanted_cwd


def get_status(
    client: HcClient,
    repo: StateRepo,
    registry: PluginRegistry,
    *,
    managed_only: bool = False,
    group: str | None = None,
    include_all: bool = False,
    include_signals: bool = True,
) -> dict[str, Any]:
    """Return attention-ordered status view combining hc, herdr-app hints, state.db, signals."""
    label_filter: dict[str, str] = {}
    if managed_only:
        label_filter["hcc.managed"] = "1"
    if group:
        label_filter["hcc.group"] = group

    targets = client.list_terminals(all=include_all, labels=label_filter or None)
    targets.sort(key=lambda t: (t.attention_rank, t.group or "", t.address))
    hints = _read_herdr_app_hints(client)

    signals_map: dict[str, SignalEntry] = {}
    banners: list[dict[str, Any]] = []
    warnings: list[str] = []
    if include_signals and registry.signals:
        signals_map, banners, warnings = collect_signals(registry, targets)

    open_by_terminal: dict[str, int] = {}
    for dec in repo.list_decisions(status="open"):
        open_by_terminal[dec.terminal_key] = open_by_terminal.get(dec.terminal_key, 0) + 1

    rows: list[dict[str, Any]] = []
    for t in targets:
        db_row = repo.get_terminal(t.terminal_key) or {}
        sig = signals_map.get(t.terminal_key)
        hint = hints.get(t.address)
        triage_data = None
        if db_row.get("triage_json"):
            try:
                triage_data = json.loads(db_row["triage_json"])
            except json.JSONDecodeError:
                triage_data = None
        persisted_wait = None
        if db_row.get("wait_state_json"):
            try:
                persisted_wait = json.loads(db_row["wait_state_json"])
            except json.JSONDecodeError:
                persisted_wait = None
        paused = bool(db_row.get("paused", 0))
        pause_reason = str(db_row.get("pause_reason", ""))
        breaker_tripped = bool(db_row.get("breaker_tripped", 0))
        open_dec = open_by_terminal.get(t.terminal_key, 0)
        wait_state = resolve_wait_state(
            sig.wait_state if sig is not None else None,
            persisted_wait,
            db_row.get("wait_since"),
            triage_data,
            effective_status=t.effective_status,
        )
        attn_state, attn_prio = classify_attention_state(
            state=t.state,
            effective_status=t.effective_status,
            open_decisions=open_dec,
            paused=paused,
            pause_reason=pause_reason,
            breaker_tripped=breaker_tripped,
            wait_state=wait_state,
            triage=triage_data,
        )
        rows.append(
            {
                "terminal_key": t.terminal_key,
                "address": t.address,
                "name": t.name,
                "group": t.group,
                "role": t.role,
                "owner": t.owner,
                "launcher": t.launcher,
                "managed": t.is_managed,
                "state": t.state,
                "effective_status": t.effective_status,
                "attention_rank": t.attention_rank,
                "attention_state": attn_state,
                "attention_priority": attn_prio,
                "wait_state": wait_state,
                "status": to_jsonable(t.status),
                "reported": t.reported,
                "turn": t.turn,
                "cwd": t.cwd,
                "parent": t.parent,
                "where": t.where,
                "space_hint": to_jsonable(hint) if hint else None,
                "paused": paused,
                "pause_reason": pause_reason,
                "breaker_tripped": breaker_tripped,
                "open_decisions": open_dec,
                "triage": triage_data,
                "signals": to_jsonable(sig) if sig else None,
            }
        )

    rows.sort(key=lambda r: (r["attention_priority"], r["group"] or "", r["address"]))
    commander_doc, commander_ver = client.doc_get("hcc.commander")
    return {
        "core": {"id": client.core_id, "name": client.core_name, "version": client.version},
        "commander": {"value": commander_doc, "version": commander_ver},
        "counts": {
            "total": len(rows),
            "attention": sum(1 for r in rows if r["attention_priority"] == 0),
            "needs_decision": sum(1 for r in rows if r["attention_state"] == "needs_decision"),
            "waiting_external": sum(1 for r in rows if r["attention_state"] == "waiting_external"),
            "done": sum(1 for r in rows if r["effective_status"] == "done"),
            "working": sum(1 for r in rows if r["effective_status"] == "working"),
            "idle": sum(1 for r in rows if r["effective_status"] == "idle"),
            "unreported": sum(1 for r in rows if r["effective_status"] == "unreported"),
        },
        "targets": rows,
        "banners": banners,
        "warnings": warnings,
    }


def find_targets(
    client: HcClient,
    *,
    group: str | None = None,
    labels: Mapping[str, str] | None = None,
    role: str | None = None,
    cwd: str | None = None,
    include_all: bool = False,
) -> list[Target]:
    """Query herdr-core terminals by group, labels, role, and optional cwd."""
    query_labels = dict(labels or {})
    if group:
        query_labels["hcc.group"] = group
    if role:
        query_labels["hcc.role"] = role
    targets = client.list_terminals(all=include_all, labels=query_labels or None)
    if cwd:
        targets = [t for t in targets if _match_cwd(t.cwd, cwd)]
    targets.sort(key=lambda t: (t.attention_rank, t.group or "", t.address))
    return targets


def _count_live_ai_agents(client: HcClient) -> int:
    live = client.list_terminals(all=False)
    count = 0
    for target in live:
        if target.launcher == "shell":
            continue
        if target.is_managed or target.reported:
            count += 1
    return count


def _wait_prompt_ready(
    client: HcClient,
    target: Target,
    *,
    timeout: float = PROMPT_READY_TIMEOUT_SECONDS,
) -> bool:
    """Poll a freshly spawned agent until it reports that it accepts input.

    Returns False on timeout, because some agent CLIs report no status before their first
    turn. Raises when the agent exits, or is still blocked at the deadline (for example, on a
    folder-trust dialog), because the prompt would be lost or would answer the dialog. A
    'blocked' or 'error' report before the deadline is not final: agy reports 'blocked'
    briefly while it boots in a trusted folder.
    """
    deadline = time.monotonic() + timeout
    while True:
        status = target.effective_status
        if status in ("idle", "done"):
            return True
        remaining = deadline - time.monotonic()
        if status == "finished" or (remaining <= 0 and status in ("blocked", "error")):
            raise CommanderError(
                "PROMPT_NOT_DELIVERED",
                f"terminal {target.address} was spawned but reported '{status}' before it "
                "accepted the initial prompt",
                fix=f"Inspect it with `hcc read {target.address}`, resolve the problem, then "
                "send the prompt with `hcc send`.",
                details={
                    "terminal_key": target.terminal_key,
                    "address": target.address,
                    "status": status,
                },
            )
        if remaining <= 0:
            return False
        time.sleep(min(PROMPT_READY_POLL_SECONDS, remaining))
        target = client.get_terminal(target.address)


def spawn_target(
    client: HcClient,
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    group: str,
    cwd: str | None = None,
    name: str | None = None,
    role: str = "lead",
    launcher: str | None = None,
    template: str | None = None,
    on: str | None = None,
    labels: Mapping[str, str] | None = None,
    prompt: str | None = None,
    on_existing: str = "fail",
    provisioner: str | None = None,
    actor: str = "user",
    keep: bool = True,
    outlive_parent: bool = True,
    parent: str | None = None,
    no_parent: bool = False,
    model: str | None = None,
    effort: str | None = None,
    create_cwd: bool = False,
) -> dict[str, Any]:
    """Spawn a managed terminal with dedup, cap check, provisioner, and launcher hooks."""
    if on_existing not in ("fail", "reuse", "new"):
        raise CommanderError("INVALID_ARGUMENT", f"invalid on_existing mode: {on_existing!r}")

    resolved_cwd = str(Path(cwd).expanduser().resolve()) if cwd else os.getcwd()
    extra_labels = dict(labels or {})
    env: dict[str, str] = {}
    chosen_template = template

    if provisioner is not None:
        prov = registry.provisioners.get(provisioner)
        if prov is None:
            raise CommanderError(
                "PROVISIONER_NOT_FOUND",
                f"provisioner '{provisioner}' is not registered",
            )
        prov_res = prov.prepare(
            WorkSpec(
                group=group,
                cwd=cwd,
                role=role,
                labels=extra_labels,
                prompt=prompt,
            )
        )
        resolved_cwd = prov_res.cwd
        extra_labels.update(prov_res.labels)
        env.update(prov_res.env)
        if prov_res.template and not chosen_template:
            chosen_template = prov_res.template

    # Pre-launch deduplication for live managed terminals in the same group (+ cwd when given).
    existing = find_targets(
        client,
        group=group,
        labels={"hcc.managed": "1"},
        cwd=resolved_cwd if cwd else None,
        include_all=False,
    )
    if existing and on_existing == "fail":
        raise CommanderError(
            "TARGET_EXISTS",
            f"live terminal already exists for group '{group}'",
            fix="Pass --on-existing reuse to reuse it, or --on-existing new to spawn another.",
            details={
                "matches": [
                    {"address": t.address, "name": t.name, "cwd": t.cwd, "role": t.role}
                    for t in existing
                ]
            },
        )
    if existing and on_existing == "reuse":
        target = existing[0]
        return {
            "reused": True,
            "target": to_jsonable(target),
            "terminal_key": target.terminal_key,
        }

    canonical_cwd = str(Path(resolved_cwd).expanduser().resolve())
    created_cwd = False
    if create_cwd:
        cwd_path = Path(resolved_cwd)
        existed_before = cwd_path.exists()
        if existed_before and not cwd_path.is_dir():
            raise CommanderError(
                "INVALID_CWD",
                f"working directory path is not a directory: {resolved_cwd}",
            )
        if not existed_before:
            try:
                cwd_path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise CommanderError(
                    "CWD_CREATE_FAILED",
                    f"failed to create working directory {resolved_cwd}: {exc}",
                ) from exc
            created_cwd = True
            canonical_cwd = str(cwd_path.resolve())
    cwd_trusted = is_cwd_trusted(canonical_cwd, config.core.trusted_cwd_prefixes)

    chosen_launcher = launcher or config.core.default_launcher
    is_shell = False
    argv: list[str]
    if chosen_template:
        argv = [chosen_template, prompt] if prompt else [chosen_template]
        if cwd_trusted:
            env.setdefault("HCC_TRUSTED_CWD", canonical_cwd)
    else:
        plan = resolve_interactive_launcher(chosen_launcher, registry, model=model, effort=effort)
        argv = list(plan.argv)
        env.update(plan.env)
        is_shell = plan.is_shell
        if cwd_trusted and not is_shell:
            env.setdefault("HCC_TRUSTED_CWD", canonical_cwd)
        plugin = registry.launchers.get(chosen_launcher)
        if plugin is not None:
            plugin.pre_launch(resolved_cwd, env)
        if cwd_trusted and not is_shell:
            exe_name = Path(argv[0]).name if argv else ""
            if exe_name == "agy":
                argv = inject_agy_trust_args(argv, resolved_cwd, canonical_cwd)
            elif exe_name == "codex":
                argv = inject_codex_trust_args(argv, resolved_cwd, canonical_cwd)
            elif exe_name == "claude":
                try:
                    ensure_claude_trusted_cwd(resolved_cwd, canonical_cwd=canonical_cwd, env=env)
                except OSError:
                    pass

    if not is_shell and config.core.max_session_agents > 0:
        active_agents = _count_live_ai_agents(client)
        if active_agents >= config.core.max_session_agents:
            raise CommanderError(
                "SESSION_AGENT_LIMIT_REACHED",
                f"live AI agent count ({active_agents}) reached max_session_agents "
                f"({config.core.max_session_agents})",
                fix="Close finished agents before spawning a new one.",
            )

    placement_labels: dict[str, str] = {}
    if group:
        placement_labels["herdr.space"] = group
    if role:
        placement_labels["herdr.tab"] = role
    all_labels = {
        **placement_labels,
        **extra_labels,
        "hcc.managed": "1",
        "hcc.group": group,
        "hcc.role": role,
        "hcc.owner": actor,
        "hcc.launcher": chosen_template or chosen_launcher,
    }
    final_prompt: str | None = None
    if prompt and not chosen_template:
        # Guard the initial prompt BEFORE spawning so a policy block never leaks an orphan terminal.
        preview_target = Target(
            core_id=str(getattr(client, "core_id", "") or ""),
            address="",
            name=name,
            state="live",
            cwd=resolved_cwd,
            labels=all_labels,
        )
        guard = evaluate_guards(
            registry.guards,
            preview_target,
            text=prompt,
            action="spawn_prompt",
            signals={"actor": actor, "source": "cli", "operator_direct": False},
        )
        if guard.verdict in ("deny", "escalate"):
            repo.append_audit(
                actor=actor,
                action="spawn_prompt",
                outcome=guard.verdict,
                terminal_key=None,
                group_key=group,
                rule_id=guard.rule_id,
                detail={"reason": guard.reason},
            )
            raise CommanderError(
                "POLICY_BLOCKED",
                f"initial prompt blocked by guard '{guard.rule_id}': {guard.reason}",
                details={"verdict": guard.verdict, "rule_id": guard.rule_id},
            )
        final_prompt = guard.rewritten_text if guard.verdict == "rewrite" else prompt
        assert final_prompt is not None

    target = client.run_terminal(
        argv=argv,
        cwd=resolved_cwd,
        name=name,
        labels=all_labels,
        env=env or None,
        on=on,
        parent=parent,
        no_parent=no_parent,
        outlive_parent=outlive_parent,
        keep=keep,
        wait=False,
    )
    repo.upsert_terminal(target.terminal_key, group_key=group, role=role)
    audit_detail: dict[str, Any] = {"launcher": all_labels["hcc.launcher"], "cwd": resolved_cwd}
    if model:
        audit_detail["model"] = model
    if effort:
        audit_detail["effort"] = effort
    if created_cwd:
        audit_detail["created_cwd"] = True
    repo.append_audit(
        actor=actor,
        action="spawn",
        outcome="ok",
        terminal_key=target.terminal_key,
        group_key=group,
        detail=audit_detail,
    )

    first_message_ok: bool | None = None
    send_result: dict[str, Any] | None = None
    prompt_ready: bool | None = None
    if chosen_template and prompt:
        first_message_ok = bool(target.first_message.sent) if target.first_message else None
    elif final_prompt is not None:
        if not is_shell:
            try:
                prompt_ready = _wait_prompt_ready(client, target)
            except CommanderError as exc:
                repo.append_audit(
                    actor=actor,
                    action="send",
                    outcome="error",
                    terminal_key=target.terminal_key,
                    group_key=group,
                    detail={"error": exc.code, "reason": exc.message},
                )
                raise
        send_result = client.send_terminal(target.address, final_prompt)

    return {
        "reused": False,
        "terminal_key": target.terminal_key,
        "target": to_jsonable(target),
        "first_message_sent": first_message_ok,
        "prompt_ready": prompt_ready,
        "send_result": send_result,
    }


def resolve_send_if_status(target: Target, if_status: str | None) -> str | None:
    """Adjust CAS if_status for herdr-core when a reported terminal is already done.

    herdr-core's terminal.send only accepts `if="idle"` or `if="working"`, rejecting
    `"done"` with `"<addr> is done, not idle"` even though `"done"` is a turn-finished
    ready-for-input state. Keep `"idle"` for `"idle"`, `"working"`, `"blocked"`, etc.
    """
    if if_status == "idle" and target.reported and target.effective_status == "done":
        return None
    return if_status


def _read_blocked_screen_text(client: HcClient, target: Target) -> str:
    try:
        res = client.read_terminal(target.address, lines=40)
    except Exception:
        return ""
    if isinstance(res, Mapping):
        return str(res.get("text", "") or "")
    return ""


def dispatch_terminal_send(
    client: HcClient,
    target: Target,
    text: str,
    *,
    if_status: str | None = None,
    force: bool = False,
    wait: bool = False,
    timeout: int | None = None,
) -> tuple[dict[str, Any], BlockedDispatchPlan]:
    """Dispatch text or menu keys to a terminal, handling blocked (question) prompts safely."""
    screen_text = ""
    if target.effective_status == "blocked" and get_blocked_kind(target) == "question":
        screen_text = _read_blocked_screen_text(client, target)
    plan = plan_blocked_dispatch(target, text, force=force, screen_text=screen_text)
    if plan.mode == "reject":
        raise CommanderError(
            plan.error_code or "HC_BLOCKED",
            plan.reason,
            fix=plan.fix,
            details={
                "terminal_key": target.terminal_key,
                "address": target.address,
                "blocked_kind": get_blocked_kind(target),
            },
        )
    if plan.mode == "keys":
        result = client.keys_terminal(target.address, list(plan.keys))
        return result, plan
    result = client.send_terminal(
        target.address,
        plan.text,
        if_status=resolve_send_if_status(target, if_status),
        force=plan.force,
        wait=wait,
        timeout=timeout,
    )
    return result, plan


def send_target(
    client: HcClient,
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    terminal: str,
    text: str,
    if_status: str | None = None,
    force: bool = False,
    wait: bool = False,
    timeout: int | None = None,
    via_daemon: bool = False,
    actor: str = "user",
) -> dict[str, Any]:
    """Send text to a terminal after fail-closed PolicyGuard evaluation."""
    target = _resolve_target(client, terminal)
    signals_map, _, _ = collect_signals(registry, [target]) if registry.signals else ({}, [], [])
    entry = signals_map.get(target.terminal_key)
    ctx_signals = {**(entry.facts if entry is not None else {}), "actor": actor}

    guard = evaluate_guards(
        registry.guards,
        target,
        text=text,
        action="send",
        signals=ctx_signals,
    )
    if guard.verdict in ("deny", "escalate"):
        repo.append_audit(
            actor=actor,
            action="send",
            outcome=guard.verdict,
            terminal_key=target.terminal_key,
            group_key=target.group,
            rule_id=guard.rule_id,
            detail={"reason": guard.reason},
        )
        if guard.verdict == "escalate":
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
        raise CommanderError(
            "POLICY_BLOCKED",
            f"send blocked by guard '{guard.rule_id}': {guard.reason}",
            details={"verdict": guard.verdict, "rule_id": guard.rule_id},
        )

    final_text = guard.rewritten_text if guard.verdict == "rewrite" else text
    assert final_text is not None

    if via_daemon:
        from hc_commander.runtime.daemon import wake_daemon

        cmd = repo.enqueue_command(
            actor=actor,
            terminal_key=target.terminal_key,
            expected_group=target.group,
            action="send",
            payload={
                "address": target.address,
                "text": final_text,
                "if_status": if_status,
                "force": force,
                "source": "cli",
                "operator_direct": False,
            },
        )
        wake_daemon(repo.path.parent)
        repo.append_audit(
            actor=actor,
            action="send_queued",
            outcome="queued",
            terminal_key=target.terminal_key,
            group_key=target.group,
            rule_id=guard.rule_id,
            detail={"command_id": cmd.id},
        )
        return {"queued": True, "command": to_jsonable(cmd)}

    result, plan = dispatch_terminal_send(
        client,
        target,
        final_text,
        if_status=if_status,
        force=force,
        wait=wait,
        timeout=timeout,
    )
    audit_detail: dict[str, Any] = {
        "turn": result.get("turn"),
        "started": result.get("started"),
        "dispatch_mode": plan.mode,
    }
    if plan.mode == "keys":
        audit_detail["keys"] = list(plan.keys)
    if plan.force:
        audit_detail["force"] = True
    if plan.menu_choice is not None:
        audit_detail["menu_choice"] = plan.menu_choice
    if target.effective_status == "blocked":
        audit_detail["blocked_kind"] = get_blocked_kind(target)
    repo.append_audit(
        actor=actor,
        action="send",
        outcome="ok",
        terminal_key=target.terminal_key,
        group_key=target.group,
        rule_id=guard.rule_id,
        detail=audit_detail,
    )
    return {
        "queued": False,
        "terminal_key": target.terminal_key,
        "dispatch_mode": plan.mode,
        "guard": to_jsonable(guard),
        "result": result,
    }


def dispatch_keys_to_hc(
    client: HcClient,
    address: str,
    keys: Sequence[str],
    *,
    delay_ms: int = 0,
) -> dict[str, Any]:
    """Send normalized key presses to herdr-core, optionally pacing between keys."""
    key_list = list(keys)
    if delay_ms <= 0 or len(key_list) <= 1:
        return client.keys_terminal(address, key_list)
    result: dict[str, Any] = {}
    for idx, key in enumerate(key_list):
        if idx > 0:
            time.sleep(delay_ms / 1000.0)
        result = client.keys_terminal(address, [key])
    return result


def keys_target(
    client: HcClient,
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    terminal: str,
    keys: Sequence[str],
    if_status: str | None = None,
    force: bool = False,
    delay_ms: int = 0,
    via_daemon: bool = False,
    actor: str = "user",
) -> dict[str, Any]:
    """Send named keys to a live terminal after fail-closed PolicyGuard evaluation."""
    normalized_keys = normalize_key_sequence(list(keys))
    clean_delay = normalize_key_delay_ms(delay_ms)
    clean_if = normalize_keys_if_status(if_status)

    target = _resolve_target(client, terminal)
    check_keys_preconditions(target, if_status=clean_if)

    signals_map, _, _ = collect_signals(registry, [target]) if registry.signals else ({}, [], [])
    entry = signals_map.get(target.terminal_key)
    ctx_signals: dict[str, Any] = {
        **(entry.facts if entry is not None else {}),
        "actor": actor,
        "keys": normalized_keys,
        "force": force,
        "source": "cli",
        "operator_direct": False,
    }

    guard = evaluate_guards(
        registry.guards,
        target,
        text=f"[keys] {' '.join(normalized_keys)}",
        action="keys",
        signals=ctx_signals,
    )
    if guard.verdict in ("deny", "escalate", "defer"):
        outcome = "deferred" if guard.verdict == "defer" else guard.verdict
        repo.append_audit(
            actor=actor,
            action="keys",
            outcome=outcome,
            terminal_key=target.terminal_key,
            group_key=target.group,
            rule_id=guard.rule_id,
            detail={"reason": guard.reason, "keys": normalized_keys, "force": force},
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
                    "actor": actor,
                    "keys": normalized_keys,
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
        raise CommanderError(
            "POLICY_BLOCKED",
            f"keys blocked by guard '{guard.rule_id}': {guard.reason}",
            details={"verdict": guard.verdict, "rule_id": guard.rule_id},
        )

    if via_daemon:
        from hc_commander.runtime.daemon import wake_daemon

        payload: dict[str, Any] = {
            "address": target.address,
            "keys": normalized_keys,
            "if_status": clean_if,
            "force": force,
            "delay_ms": clean_delay,
            "source": "cli",
            "operator_direct": False,
        }
        cmd = repo.enqueue_command(
            actor=actor,
            terminal_key=target.terminal_key,
            expected_group=target.group,
            action="keys",
            payload=payload,
        )
        wake_daemon(repo.path.parent)
        repo.append_audit(
            actor=actor,
            action="keys_queued",
            outcome="queued",
            terminal_key=target.terminal_key,
            group_key=target.group,
            rule_id=guard.rule_id,
            detail={
                "command_id": cmd.id,
                "keys": normalized_keys,
                "delay_ms": clean_delay,
                "if_status": clean_if,
                "force": force,
            },
        )
        return {"queued": True, "command": to_jsonable(cmd)}

    result = dispatch_keys_to_hc(
        client,
        target.address,
        normalized_keys,
        delay_ms=clean_delay,
    )
    repo.append_audit(
        actor=actor,
        action="keys",
        outcome="ok",
        terminal_key=target.terminal_key,
        group_key=target.group,
        rule_id=guard.rule_id,
        detail={
            "keys": normalized_keys,
            "delay_ms": clean_delay,
            "force": force,
            "if_status": clean_if,
            "turn": result.get("turn"),
            "status": result.get("status"),
        },
    )
    return {
        "queued": False,
        "terminal_key": target.terminal_key,
        "address": target.address,
        "keys": normalized_keys,
        "delay_ms": clean_delay,
        "guard": to_jsonable(guard),
        "result": result,
    }


def close_target(
    client: HcClient,
    repo: StateRepo,
    registry: PluginRegistry,
    *,
    terminal: str,
    force: bool = False,
    actor: str = "user",
) -> dict[str, Any]:
    """Run all CloseGate hooks fail-closed, then kill and remove the terminal."""
    target = _resolve_target(client, terminal)
    signals_map, _, _ = collect_signals(registry, [target]) if registry.signals else ({}, [], [])
    entry = signals_map.get(target.terminal_key)
    ctx_signals = {**(entry.facts if entry is not None else {}), "actor": actor}

    all_items: list[CloseCheckItem] = []
    for gate in registry.close_gates:
        try:
            gate_audit = gate.audit_close(target, ctx_signals)
            all_items.extend(gate_audit.items)
        except Exception as exc:
            all_items.append(
                CloseCheckItem(
                    name=f"close_gate:{gate.gate_id}",
                    verdict="HOLD",
                    detail=f"gate raised {type(exc).__name__}: {exc}",
                )
            )
    audit = CloseAudit.combine(tuple(all_items))

    if audit.verdict == "HOLD" and not force:
        repo.append_audit(
            actor=actor,
            action="close",
            outcome="hold",
            terminal_key=target.terminal_key,
            group_key=target.group,
            detail=to_jsonable(audit),
        )
        raise CommanderError(
            "CLOSE_GATE_HOLD",
            f"close blocked for {target.name or target.address}: CloseGate returned HOLD",
            fix="Resolve HOLD items or pass --force to override.",
            details=to_jsonable(audit),
        )

    if target.state == "live":
        client.kill_terminal(target.address)
        # Brief wait for state transition to finished before rm.
        for _ in range(20):
            try:
                cur = client.get_terminal(target.address)
            except CommanderError:
                break
            if cur.state != "live":
                break
            time.sleep(0.05)

    try:
        client.rm_terminal(target.address)
    except CommanderError as exc:
        if exc.code != "HC_NOT_FOUND":
            raise

    post_warnings: list[str] = []
    for gate in registry.close_gates:
        try:
            gate.post_close(target)
        except Exception as exc:
            post_warnings.append(f"close_gate:{gate.gate_id}: {type(exc).__name__}: {exc}")

    repo.upsert_terminal(
        target.terminal_key,
        group_key=target.group,
        role=target.role,
        finished_at=utc_now_iso(),
    )
    for dec in repo.list_decisions(status="open"):
        if dec.terminal_key != target.terminal_key:
            continue
        repo.update_decision_status(
            dec.id,
            "dismiss",
            note="auto-dismissed: terminal closed",
        )
        repo.append_audit(
            actor=actor,
            action="decision_auto_dismiss",
            outcome="ok",
            terminal_key=target.terminal_key,
            group_key=target.group,
            detail={"decision_id": dec.id, "reason": "terminal_closed"},
        )
    repo.append_audit(
        actor=actor,
        action="close",
        outcome="forced" if (audit.verdict == "HOLD" and force) else "ok",
        terminal_key=target.terminal_key,
        group_key=target.group,
        detail={"audit": to_jsonable(audit), "warnings": post_warnings},
    )
    return {
        "closed": True,
        "terminal_key": target.terminal_key,
        "address": target.address,
        "audit": to_jsonable(audit),
        "warnings": post_warnings,
    }


def handoff_write(
    client: HcClient,
    *,
    summary: str,
    from_terminal: str | None = None,
    next_steps: Sequence[str] = (),
    handoff_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist a handoff document in hc doc and CAS-update hcc.commander."""
    hid = handoff_id or uuid.uuid4().hex[:12]
    src = from_terminal or os.environ.get("HC_TERMINAL_ID", "")
    record = HandoffRecord(
        handoff_id=hid,
        from_terminal=src,
        summary=summary,
        next_steps=tuple(next_steps),
        created_at=utc_now_iso(),
        metadata=dict(metadata or {}),
    )
    doc_name = f"hcc.handoff.{hid}"
    _, existing_ver = client.doc_get(doc_name)
    doc_ver = client.doc_set(doc_name, to_jsonable(record), version=existing_ver)

    def _update_commander(current: Any) -> dict[str, Any]:
        base = dict(current) if isinstance(current, Mapping) else {}
        base["latest_handoff_id"] = hid
        base["updated_at"] = record.created_at
        if src:
            base["from_terminal"] = src
        return base

    commander_val, commander_ver = client.doc_cas_update("hcc.commander", _update_commander)
    return {
        "handoff_id": hid,
        "doc_name": doc_name,
        "doc_version": doc_ver,
        "commander": {"value": commander_val, "version": commander_ver},
        "record": to_jsonable(record),
    }


def handoff_read(client: HcClient, *, handoff_id: str | None = None) -> dict[str, Any]:
    """Read a specific handoff doc or the latest referenced by hcc.commander."""
    hid = handoff_id
    if not hid:
        commander_doc, _ = client.doc_get("hcc.commander")
        if isinstance(commander_doc, Mapping):
            raw_id = commander_doc.get("latest_handoff_id")
            if isinstance(raw_id, str) and raw_id:
                hid = raw_id
    if not hid:
        raise CommanderError(
            "HANDOFF_NOT_FOUND",
            "no handoff id provided and hcc.commander has no latest_handoff_id",
        )
    doc_name = f"hcc.handoff.{hid}"
    value, version = client.doc_get(doc_name)
    if value is None:
        raise CommanderError("HANDOFF_NOT_FOUND", f"handoff document '{doc_name}' not found")
    return {"handoff_id": hid, "doc_name": doc_name, "version": version, "record": value}
