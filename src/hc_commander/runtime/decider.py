"""Auto-decider cycle: 0-token pre-filter, 1-shot LLM, fail-closed guards, and breaker."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from hc_commander.config import CommanderConfig, load_policy_fragments
from hc_commander.domain.models import (
    NotificationEvent,
    Target,
    to_jsonable,
)
from hc_commander.domain.policy import evaluate_guards
from hc_commander.domain.state_machine import record_auto_outcome
from hc_commander.domain.triage import (
    compute_handled_key,
    normalize_screen_tail,
    parse_check_response,
    policy_fingerprint,
    should_skip_triage,
)
from hc_commander.plugins.api import PluginRegistry
from hc_commander.plugins.builtins import invoke_script_llm, resolve_script_llm_spec
from hc_commander.runtime.ops import collect_signals, resolve_send_if_status
from hc_commander.store.repo import StateRepo, utc_now_iso
from hc_commander.transport.hc_client import HcClient

__all__ = [
    "DECIDE_RESPONSE_SCHEMA",
    "build_decide_prompt",
    "parse_decide_response",
    "archive_stale_decisions",
    "run_decide_cycle",
]

DECIDE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["decisions"],
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["terminal_key", "action", "summary"],
                "properties": {
                    "terminal_key": {"type": "string"},
                    "action": {
                        "type": "string",
                        "enum": ["send", "wait_external", "escalate", "noop"],
                    },
                    "summary": {"type": "string"},
                    "recommendation": {"type": "string"},
                    "reply_prompt": {"type": "string"},
                    "next_step": {"type": "string"},
                    "category": {"type": "string"},
                },
            },
        }
    },
}

_VALID_ACTIONS = {"send", "wait_external", "escalate", "noop"}


def _emit_notifications(registry: PluginRegistry, event: NotificationEvent) -> list[str]:
    warnings: list[str] = []
    for name, notifier in registry.notifiers.items():
        try:
            notifier.send(event)
        except Exception as exc:
            warnings.append(f"notifier:{name}: {type(exc).__name__}: {exc}")
    return warnings


def _signals_digest(facts: Mapping[str, Any]) -> str:
    if not facts:
        return ""
    raw = json.dumps(to_jsonable(facts), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def build_decide_prompt(
    candidates: Sequence[Mapping[str, Any]],
    policy_fragments: Sequence[str],
    *,
    locale: str = "en",
) -> str:
    """Build the stateless 1-shot auto-decider prompt."""
    lang_line = (
        "Write summary, recommendation, and next_step in concise English."
        if locale == "en"
        else f"Write summary, recommendation, and next_step in locale '{locale}'."
    )
    policy_block = "\n\n---\n\n".join(f.strip() for f in policy_fragments if f.strip())
    if not policy_block:
        policy_block = "(no additional policy fragments)"
    candidates_json = json.dumps(list(candidates), ensure_ascii=False, indent=2)
    return (
        "You are a stateless auto-decider supervising live terminal sessions.\n"
        "For each candidate, choose exactly one action:\n"
        "- send: send a safe, routine follow-up reply in reply_prompt.\n"
        "- wait_external: waiting on CI, review, or an external process.\n"
        "- escalate: pause and ask a human (approval, ambiguous choice, risky operation).\n"
        "- noop: nothing to do right now.\n"
        f"{lang_line}\n"
        "Return ONLY valid JSON matching the required schema.\n\n"
        "## Standing Policy\n"
        f"{policy_block}\n\n"
        "## Candidates\n"
        f"{candidates_json}\n"
    )


def parse_decide_response(raw: str) -> list[dict[str, Any]]:
    """Parse and validate auto-decider JSON response."""
    stripped = raw.strip()
    if stripped.startswith("```"):
        stripped = stripped.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        # Fallback if a launcher returned the check schema envelope.
        parsed_check = parse_check_response(raw)
        kind_to_action = {
            "routine": "send",
            "decision": "escalate",
            "wait_external": "wait_external",
            "noop": "noop",
        }
        return [
            {
                "terminal_key": item["terminal_key"],
                "action": kind_to_action[item["verdict"].kind],
                "summary": item["verdict"].summary,
                "recommendation": item["verdict"].recommendation,
                "reply_prompt": item["verdict"].reply_prompt,
                "next_step": item["verdict"].next_step,
                "category": item["verdict"].category,
            }
            for item in parsed_check["items"]
        ]

    if not isinstance(data, dict):
        raise ValueError("decider response must be a JSON object")
    items = data.get("decisions")
    if not isinstance(items, list):
        raise ValueError("decider response requires a 'decisions' list")

    parsed: list[dict[str, Any]] = []
    for entry in items:
        if not isinstance(entry, dict):
            raise ValueError("each decision item must be an object")
        tkey = entry.get("terminal_key")
        action = entry.get("action")
        summary = entry.get("summary")
        if not isinstance(tkey, str) or not tkey:
            raise ValueError("decision item requires non-empty terminal_key")
        if action not in _VALID_ACTIONS:
            raise ValueError(f"invalid decision action: {action!r}")
        if not isinstance(summary, str):
            raise ValueError("decision item requires string summary")
        parsed.append(
            {
                "terminal_key": tkey,
                "action": action,
                "summary": summary,
                "recommendation": str(entry.get("recommendation", "")),
                "reply_prompt": str(entry.get("reply_prompt", "")),
                "next_step": str(entry.get("next_step", "")),
                "category": str(entry.get("category", "general")),
            }
        )
    return parsed


def archive_stale_decisions(
    repo: StateRepo,
    live_keys: set[str],
    *,
    stale_hours: int = 24,
    now: datetime | None = None,
) -> int:
    """Dismiss open decisions for terminals that finished more than stale_hours ago."""
    cutoff = (now or datetime.now(UTC)) - timedelta(hours=stale_hours)
    archived = 0
    terminal_rows = {row["terminal_key"]: row for row in repo.list_terminals()}
    for dec in repo.list_decisions(status="open"):
        if dec.terminal_key in live_keys:
            continue
        row = terminal_rows.get(dec.terminal_key)
        if not row:
            continue
        finished_dt = _parse_iso(row.get("finished_at"))
        if finished_dt is not None and finished_dt <= cutoff:
            repo.update_decision_status(
                dec.id,
                "dismiss",
                note="auto-archived: terminal closed",
            )
            archived += 1
    return archived


def _in_cooldown(
    db_row: Mapping[str, Any],
    *,
    cooldown_seconds: int,
    now: datetime,
) -> bool:
    if cooldown_seconds <= 0:
        return False
    # Optional explicit user-activity timestamp stored by caller or daemon.
    raw_ts = db_row.get("last_user_activity_at")
    if not isinstance(raw_ts, str):
        return False
    dt = _parse_iso(raw_ts)
    if dt is None:
        return False
    return (now - dt).total_seconds() < cooldown_seconds


def run_decide_cycle(
    client: HcClient,
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    dry_run: bool = False,
    launcher: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    timeout: int | None = None,
    llm_invoker: Callable[[str], str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run one auto-decider cycle with 0-token filtering, fail-closed guards, and breaker."""
    current_now = now or datetime.now(UTC)
    live_targets = client.list_terminals(all=False)
    live_targets.sort(key=lambda t: (t.attention_rank, t.group or "", t.address))
    live_keys = {t.terminal_key for t in live_targets}

    signals_map, _, warnings = (
        collect_signals(registry, live_targets) if registry.signals else ({}, [], [])
    )

    if not dry_run:
        # Mark previously live terminals that disappeared as finished.
        now_iso = utc_now_iso()
        for existing in repo.list_terminals():
            tkey = existing["terminal_key"]
            if tkey not in live_keys and not existing.get("finished_at"):
                repo.upsert_terminal(tkey, finished_at=now_iso)
        for target in live_targets:
            sig_entry = signals_map.get(target.terminal_key)
            repo.upsert_terminal(
                target.terminal_key,
                group_key=target.group,
                role=target.role,
                signals=to_jsonable(sig_entry.facts) if sig_entry is not None else None,
            )
    archived = 0 if dry_run else archive_stale_decisions(repo, live_keys, now=current_now)

    policy_fragments = load_policy_fragments(config)
    for guard in registry.guards:
        pf_fn = getattr(guard, "prompt_fragments", None)
        if callable(pf_fn) and live_targets:
            try:
                policy_fragments.extend(pf_fn(live_targets[0], {}))
            except Exception as exc:
                warnings.append(f"guard:{guard.guard_id}: {type(exc).__name__}: {exc}")
    policy_fp = policy_fingerprint(policy_fragments)

    candidates: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    handled_keys: dict[str, str] = {}
    target_by_key: dict[str, Target] = {}

    for target in live_targets:
        target_by_key[target.terminal_key] = target
        if not target.is_managed and not target.reported:
            skipped.append({"terminal_key": target.terminal_key, "reason": "unmanaged_unreported"})
            continue

        db_row = repo.get_terminal(target.terminal_key) or {}
        sig_entry = signals_map.get(target.terminal_key)
        sig_facts = sig_entry.facts if sig_entry is not None else {}
        sig_digest = _signals_digest(sig_facts)

        screen_raw = ""
        try:
            rd = client.read_terminal(target.address, lines=40)
            screen_raw = str(rd.get("text", ""))
        except Exception as exc:
            warnings.append(f"read:{target.address}: {type(exc).__name__}: {exc}")
        tail = normalize_screen_tail(screen_raw, max_lines=40)
        new_hkey = compute_handled_key(
            tail,
            target.effective_status,
            target.turn,
            policy_fp,
            "",
            sig_digest,
        )
        skip, skip_reason = should_skip_triage(
            target,
            paused=bool(db_row.get("paused", 0)),
            excluded=bool(db_row.get("excluded", 0)),
            breaker_tripped=bool(db_row.get("breaker_tripped", 0)),
            in_cooldown=_in_cooldown(
                db_row,
                cooldown_seconds=config.core.user_cooldown_seconds,
                now=current_now,
            ),
            prev_handled_key=db_row.get("handled_key"),
            new_handled_key=new_hkey,
        )
        if skip:
            skipped.append({"terminal_key": target.terminal_key, "reason": skip_reason})
            continue
        handled_keys[target.terminal_key] = new_hkey
        candidates.append(
            {
                "terminal_key": target.terminal_key,
                "address": target.address,
                "name": target.name,
                "group": target.group,
                "role": target.role,
                "status": target.effective_status,
                "turn": target.turn,
                "signals": to_jsonable(sig_facts),
                "screen_tail": tail,
            }
        )

    if not candidates:
        return {
            "skipped_llm": True,
            "reason": "no_candidates",
            "candidate_count": 0,
            "skipped": skipped,
            "archived_decisions": archived,
            "outcomes": [],
            "warnings": warnings,
        }

    prompt = build_decide_prompt(candidates, policy_fragments, locale=config.policy.locale)
    if dry_run:
        return {
            "dry_run": True,
            "skipped_llm": True,
            "candidate_count": len(candidates),
            "candidates": candidates,
            "skipped": skipped,
            "prompt": prompt,
            "warnings": warnings,
        }

    if llm_invoker is not None:
        raw_response = llm_invoker(prompt)
        chosen_launcher = "custom"
    else:
        spec = resolve_script_llm_spec(config, launcher or config.llm.decider_launcher)
        chosen_launcher = spec.name
        raw_response = invoke_script_llm(
            spec,
            prompt=prompt,
            schema=DECIDE_RESPONSE_SCHEMA,
            model=model or config.llm.default_model,
            effort=effort or config.llm.default_effort,
            timeout=timeout or config.llm.decider_timeout_seconds,
        )

    decisions = parse_decide_response(raw_response)
    outcomes: list[dict[str, Any]] = []
    for item in decisions:
        tkey = item["terminal_key"]
        action = item["action"]
        target = target_by_key.get(tkey)
        if target is None:
            outcomes.append({"terminal_key": tkey, "action": action, "outcome": "unknown_target"})
            continue

        db_row = repo.get_terminal(tkey) or {}
        sig_entry = signals_map.get(tkey)
        ctx_signals = sig_entry.facts if sig_entry is not None else {}
        hkey = handled_keys.get(tkey)

        if action == "send":
            reply_text = item.get("reply_prompt", "").strip()
            if not reply_text:
                repo.upsert_terminal(
                    tkey,
                    paused=True,
                    pause_reason="empty_auto_reply",
                    handled_key=hkey,
                    triage=item,
                )
                dec = repo.upsert_decision(
                    dedupe_key=f"auto-empty:{tkey}:{hkey or ''}",
                    terminal_key=tkey,
                    group_key=target.group,
                    category=item.get("category", "general"),
                    summary=item["summary"],
                    recommendation=item.get("recommendation", ""),
                    detail={"reason": "decider chose send without reply_prompt"},
                )
                outcomes.append(
                    {
                        "terminal_key": tkey,
                        "action": action,
                        "outcome": "escalated_empty_reply",
                        "decision_id": dec.id,
                    }
                )
                continue

            guard = evaluate_guards(
                registry.guards,
                target,
                text=reply_text,
                action="auto_send",
                signals=ctx_signals,
            )
            if guard.verdict in ("deny", "escalate"):
                repo.upsert_terminal(
                    tkey,
                    paused=True,
                    pause_reason=guard.rule_id,
                    handled_key=hkey,
                    triage=item,
                )
                dec = repo.upsert_decision(
                    dedupe_key=f"auto-guard:{guard.rule_id}:{tkey}",
                    terminal_key=tkey,
                    group_key=target.group,
                    category="policy",
                    summary=f"{item['summary']} (blocked: {guard.reason})",
                    recommendation=item.get("recommendation", ""),
                    detail={"rule_id": guard.rule_id, "verdict": guard.verdict},
                )
                warnings.extend(
                    _emit_notifications(
                        registry,
                        NotificationEvent(
                            dedupe_key=dec.dedupe_key,
                            kind="auto_guard_escalate",
                            title=f"Auto-decider blocked on {target.name or target.address}",
                            summary=guard.reason,
                            terminal_key=tkey,
                            group_key=target.group,
                        ),
                    )
                )
                repo.append_audit(
                    actor="hcc-daemon",
                    action="auto_send",
                    outcome=guard.verdict,
                    terminal_key=tkey,
                    group_key=target.group,
                    rule_id=guard.rule_id,
                    detail={"reason": guard.reason, "decision_id": dec.id},
                )
                outcomes.append(
                    {
                        "terminal_key": tkey,
                        "action": action,
                        "outcome": "guard_escalated",
                        "rule_id": guard.rule_id,
                        "decision_id": dec.id,
                    }
                )
                continue

            # Re-verify live state before sending so stale decisions never interrupt working agents.
            try:
                live = client.get_terminal(target.address)
            except Exception as exc:
                outcomes.append(
                    {"terminal_key": tkey, "action": action, "outcome": "stale", "error": str(exc)}
                )
                continue
            if live.state != "live" or live.effective_status == "working":
                outcomes.append({"terminal_key": tkey, "action": action, "outcome": "stale"})
                continue

            final_text = guard.rewritten_text if guard.verdict == "rewrite" else reply_text
            assert final_text is not None
            try:
                client.send_terminal(
                    live.address,
                    final_text,
                    if_status=resolve_send_if_status(live, "idle" if live.reported else None),
                )
            except Exception as exc:
                repo.append_audit(
                    actor="hcc-daemon",
                    action="auto_send",
                    outcome="send_error",
                    terminal_key=tkey,
                    group_key=target.group,
                    detail={"error": str(exc)},
                )
                outcomes.append(
                    {
                        "terminal_key": tkey,
                        "action": action,
                        "outcome": "send_error",
                        "error": str(exc),
                    }
                )
                continue

            breaker = record_auto_outcome(
                int(db_row.get("consecutive_auto", 0)),
                bool(db_row.get("breaker_tripped", 0)),
                max_consecutive=config.core.max_consecutive_auto,
                is_auto_send=True,
            )
            paused = breaker.tripped
            pause_reason = "circuit_breaker" if breaker.tripped else ""
            repo.upsert_terminal(
                tkey,
                paused=paused,
                pause_reason=pause_reason,
                handled_key=hkey,
                triage=item,
                consecutive_auto=breaker.consecutive,
                breaker_tripped=breaker.tripped,
            )
            repo.append_audit(
                actor="hcc-daemon",
                action="auto_send",
                outcome="ok",
                terminal_key=tkey,
                group_key=target.group,
                rule_id=guard.rule_id,
                detail={"consecutive": breaker.consecutive, "tripped": breaker.tripped},
            )
            if breaker.tripped:
                dec = repo.upsert_decision(
                    dedupe_key=f"breaker:{tkey}",
                    terminal_key=tkey,
                    group_key=target.group,
                    category="circuit_breaker",
                    summary=f"Circuit breaker tripped after {breaker.consecutive} auto sends",
                    detail={"consecutive": breaker.consecutive},
                )
                warnings.extend(
                    _emit_notifications(
                        registry,
                        NotificationEvent(
                            dedupe_key=dec.dedupe_key,
                            kind="circuit_breaker",
                            title=f"Circuit breaker tripped on {target.name or target.address}",
                            summary=dec.summary,
                            terminal_key=tkey,
                            group_key=target.group,
                        ),
                    )
                )
            outcomes.append(
                {
                    "terminal_key": tkey,
                    "action": action,
                    "outcome": "sent",
                    "breaker_tripped": breaker.tripped,
                }
            )
            continue

        if action == "escalate":
            repo.upsert_terminal(
                tkey,
                paused=True,
                pause_reason="escalate",
                handled_key=hkey,
                triage=item,
            )
            dec = repo.upsert_decision(
                dedupe_key=f"escalate:{tkey}:{hkey or ''}",
                terminal_key=tkey,
                group_key=target.group,
                category=item.get("category", "general"),
                summary=item["summary"],
                recommendation=item.get("recommendation", ""),
                detail={"next_step": item.get("next_step", "")},
            )
            warnings.extend(
                _emit_notifications(
                    registry,
                    NotificationEvent(
                        dedupe_key=dec.dedupe_key,
                        kind="escalate",
                        title=f"Decision needed on {target.name or target.address}",
                        summary=item["summary"],
                        terminal_key=tkey,
                        group_key=target.group,
                    ),
                )
            )
            repo.append_audit(
                actor="hcc-daemon",
                action="auto_escalate",
                outcome="paused",
                terminal_key=tkey,
                group_key=target.group,
                detail={"decision_id": dec.id},
            )
            outcomes.append(
                {
                    "terminal_key": tkey,
                    "action": action,
                    "outcome": "escalated",
                    "decision_id": dec.id,
                }
            )
            continue

        # wait_external or noop resets consecutive auto counter.
        breaker = record_auto_outcome(
            int(db_row.get("consecutive_auto", 0)),
            bool(db_row.get("breaker_tripped", 0)),
            max_consecutive=config.core.max_consecutive_auto,
            is_auto_send=False,
        )
        repo.upsert_terminal(
            tkey,
            handled_key=hkey,
            triage=item,
            consecutive_auto=breaker.consecutive,
            breaker_tripped=breaker.tripped,
        )
        repo.append_audit(
            actor="hcc-daemon",
            action=f"auto_{action}",
            outcome="ok",
            terminal_key=tkey,
            group_key=target.group,
        )
        outcomes.append({"terminal_key": tkey, "action": action, "outcome": action})

    repo.set_meta("last_decide_at", utc_now_iso())
    return {
        "skipped_llm": False,
        "launcher": chosen_launcher,
        "candidate_count": len(candidates),
        "skipped": skipped,
        "archived_decisions": archived,
        "outcomes": outcomes,
        "warnings": warnings,
    }
