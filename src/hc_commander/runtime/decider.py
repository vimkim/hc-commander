"""Auto-decider cycle: 0-token pre-filter, 1-shot LLM, fail-closed guards, and breaker."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from hc_commander.config import CommanderConfig, is_within_active_hours, load_policy_fragments
from hc_commander.domain.models import (
    CommanderError,
    NotificationEvent,
    Target,
    TriageHint,
    to_jsonable,
)
from hc_commander.domain.policy import evaluate_guards, format_guard_recommendation
from hc_commander.domain.state_machine import record_auto_outcome
from hc_commander.domain.triage import (
    compute_handled_key,
    normalize_screen_tail,
    parse_check_response,
    policy_fingerprint,
    should_skip_triage,
)
from hc_commander.plugins.api import PluginRegistry
from hc_commander.plugins.builtins import invoke_script_llm_with_fallback
from hc_commander.runtime.ops import (
    _emit_notifications,
    collect_signals,
    resolve_send_if_status,
)
from hc_commander.runtime.trust import FolderTrustMatch, detect_folder_trust_prompt
from hc_commander.store.repo import StateRepo, utc_now_iso
from hc_commander.transport.hc_client import HcClient

__all__ = [
    "DECIDE_RESPONSE_SCHEMA",
    "build_decide_prompt",
    "parse_decide_response",
    "collect_global_policy_fragments",
    "evaluate_triage_hints",
    "archive_stale_decisions",
    "reconcile_terminal_activity",
    "run_decision_reminders",
    "run_decide_cycle",
]

_GLOBAL_POLICY_TARGET = Target(core_id="", address="", name=None, state="", cwd="", labels={})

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
                    "suggested_replies": {
                        "type": "array",
                        "maxItems": 3,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["label", "prompt"],
                            "properties": {
                                "label": {"type": "string"},
                                "prompt": {"type": "string"},
                            },
                        },
                    },
                    "next_step": {"type": "string"},
                    "category": {"type": "string"},
                    "wait_kind": {
                        "type": "string",
                        "enum": [
                            "ci",
                            "external_review",
                            "orchestrator",
                            "sub_workers",
                            "remote_job",
                            "other",
                        ],
                    },
                    "wait_label": {"type": "string"},
                },
            },
        }
    },
}

_VALID_ACTIONS = {"send", "wait_external", "escalate", "noop"}
_MAX_SUGGESTED_REPLIES = 3
_MAX_SUGGESTED_LABEL_CHARS = 80


def _normalize_suggested_replies(raw: Any) -> list[dict[str, str]]:
    """Validate and cap optional quick-reply choices from decider output."""
    if not isinstance(raw, (list, tuple)):
        return []
    normalized: list[dict[str, str]] = []
    seen_prompts: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        label = str(item.get("label", "")).strip()[:_MAX_SUGGESTED_LABEL_CHARS]
        prompt = str(item.get("prompt", "")).strip()
        if not label or not prompt or prompt in seen_prompts:
            continue
        seen_prompts.add(prompt)
        normalized.append({"label": label, "prompt": prompt})
        if len(normalized) >= _MAX_SUGGESTED_REPLIES:
            break
    return normalized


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
        "Field rules:\n"
        "- recommendation: concise guidance or recommended action for the HUMAN operator "
        "(what to inspect, trade-offs, manual steps). Never sent to the terminal.\n"
        "- reply_prompt: the EXACT verbatim message to type into the AGENT terminal. "
        "Required for action='send'. For action='escalate', whenever there is a concrete "
        "recommended reply or default choice to send to the agent terminal (including when "
        "Option A vs Option B is presented with a recommended default), you MUST populate "
        "reply_prompt with that exact ready-to-send verbatim message. Reserve reply_prompt='' "
        "ONLY for purely external/manual tasks where nothing should be sent to the terminal "
        "yet, or for ambiguous choices with no recommended default. Never put instructions "
        "addressed to the human in reply_prompt. When reply_prompt invokes a slash command "
        "(starting with '/'), write ONLY the single-line slash command with no leading "
        "commentary or extra lines. When status='blocked' and status_kind='question' with a "
        "numbered choice menu on screen, set reply_prompt (and suggested_replies[].prompt) "
        "to the exact single option number (e.g. '1', '2') rather than free-text prose or a "
        "slash command that cannot run while the menu is open; when status='blocked' and "
        "status_kind is 'permission' or 'auth', leave reply_prompt as ''.\n"
        "- suggested_replies: optional array of up to 3 discrete quick-reply choices "
        '(each {"label": "...", "prompt": "..."}) for action=\'escalate\' when the '
        "human faces genuine discrete alternatives (e.g. Option A vs Option B) that can be "
        "sent verbatim to the agent in one click. Omit or use [] when not applicable.\n"
        "When action is wait_external, also provide wait_kind and a concise wait_label.\n"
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
                "suggested_replies": [],
                "next_step": item["verdict"].next_step,
                "category": item["verdict"].category,
                "wait_kind": item["verdict"].wait_kind,
                "wait_label": item["verdict"].wait_label,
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
                "suggested_replies": _normalize_suggested_replies(entry.get("suggested_replies")),
                "next_step": str(entry.get("next_step", "")),
                "category": str(entry.get("category", "general")),
                "wait_kind": str(entry.get("wait_kind", "")),
                "wait_label": str(entry.get("wait_label", "")),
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


def reconcile_terminal_activity(
    client: HcClient,
    repo: StateRepo,
    *,
    targets: Sequence[Target] | None = None,
    now: datetime | None = None,
    transitions: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Resolve superseded open decisions and clear escalation pauses on direct replies."""
    live_targets = list(targets) if targets is not None else client.list_terminals(all=False)
    existing_terms = {row["terminal_key"]: row for row in repo.list_terminals()}
    open_by_term: dict[str, list[Any]] = {}
    for dec in repo.list_decisions(status="open"):
        if dec.terminal_key:
            open_by_term.setdefault(dec.terminal_key, []).append(dec)

    now_iso = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    outcomes: list[dict[str, Any]] = []

    for target in live_targets:
        if target.state != "live":
            continue
        tkey = target.terminal_key
        db_row = existing_terms.get(tkey)
        prev_turn = db_row.get("last_turn") if db_row is not None else None
        prev_status = str(db_row.get("last_status") or "") if db_row is not None else ""
        cur_turn = target.turn
        cur_status = target.effective_status

        turn_advanced_from_state = prev_turn is not None and cur_turn > prev_turn
        entered_working = cur_status == "working" and prev_status != "working" and prev_status != ""

        if transitions is not None and (target.is_managed or target.reported):
            is_paused = bool(db_row.get("paused", 0)) if db_row is not None else False
            is_excluded = bool(db_row.get("excluded", 0)) if db_row is not None else False
            is_breaker = bool(db_row.get("breaker_tripped", 0)) if db_row is not None else False
            if not is_paused and not is_excluded and not is_breaker:
                became_urgent = cur_status in (
                    "blocked",
                    "error",
                    "first_message_unsent",
                ) and prev_status not in ("blocked", "error", "first_message_unsent")
                finished_turn = prev_status == "working" and cur_status in ("done", "idle")
                if became_urgent or finished_turn:
                    transitions.append(
                        {
                            "terminal_key": tkey,
                            "from_status": prev_status,
                            "to_status": cur_status,
                            "urgent": became_urgent,
                        }
                    )

        resolved_decs: list[Any] = []
        term_outcome_indices: list[int] = []
        for dec in open_by_term.get(tkey, ()):
            if dec.category == "circuit_breaker" or dec.dedupe_key.startswith("breaker:"):
                continue
            reason = ""
            if dec.terminal_turn is not None and cur_turn > dec.terminal_turn:
                reason = "turn_advanced"
            elif dec.terminal_turn is None and prev_turn is not None and cur_turn > prev_turn:
                reason = "turn_advanced"
            elif cur_status == "working" and dec.terminal_status != "working":
                reason = "terminal_working"
            if not reason:
                continue

            repo.update_decision_status(
                dec.id,
                "resolve",
                note="auto-resolved: answered directly in terminal",
            )
            repo.append_audit(
                actor="hcc-daemon",
                action="decision_auto_resolve",
                outcome="ok",
                terminal_key=tkey,
                group_key=target.group,
                detail={
                    "decision_id": dec.id,
                    "reason": reason,
                    "turn": cur_turn,
                    "status": cur_status,
                },
            )
            resolved_decs.append(dec)
            term_outcome_indices.append(len(outcomes))
            outcomes.append(
                {
                    "terminal_key": tkey,
                    "decision_id": dec.id,
                    "reason": reason,
                    "unpaused": False,
                }
            )

        unpaused = False
        if (
            db_row is not None
            and bool(db_row.get("paused", 0))
            and not bool(db_row.get("breaker_tripped", 0))
        ):
            pause_reason = str(db_row.get("pause_reason") or "")
            is_escalation_pause = pause_reason in ("escalate", "empty_auto_reply") or any(
                d.dedupe_key == f"auto-guard:{pause_reason}:{tkey}" for d in resolved_decs
            )
            if is_escalation_pause and (
                bool(resolved_decs) or turn_advanced_from_state or entered_working
            ):
                unpaused = True
                if term_outcome_indices:
                    for idx in term_outcome_indices:
                        outcomes[idx]["unpaused"] = True
                else:
                    outcomes.append(
                        {
                            "terminal_key": tkey,
                            "decision_id": None,
                            "reason": "terminal_activity",
                            "unpaused": True,
                        }
                    )
                repo.append_audit(
                    actor="hcc-daemon",
                    action="auto_unpause",
                    outcome="ok",
                    terminal_key=tkey,
                    group_key=target.group,
                    detail={
                        "prev_pause_reason": pause_reason,
                        "turn": cur_turn,
                        "status": cur_status,
                    },
                )

        user_activity = turn_advanced_from_state or entered_working or bool(resolved_decs)
        next_turn = max(prev_turn, cur_turn) if prev_turn is not None else cur_turn
        needs_write = (
            (db_row is None)
            or (prev_turn != next_turn)
            or (prev_status != cur_status)
            or unpaused
            or user_activity
            or (cur_status == "working" and bool(db_row and db_row.get("wait_state_json")))
        )
        if needs_write:
            upsert_kwargs: dict[str, Any] = {
                "group_key": target.group,
                "role": target.role,
                "last_turn": next_turn,
                "last_status": cur_status,
            }
            if cur_status == "working":
                upsert_kwargs["wait_state"] = None
            if unpaused:
                upsert_kwargs["paused"] = False
                upsert_kwargs["pause_reason"] = ""
                upsert_kwargs["consecutive_auto"] = 0
            if user_activity:
                upsert_kwargs["last_user_activity_at"] = now_iso
            repo.upsert_terminal(tkey, **upsert_kwargs)

    return outcomes


def run_decision_reminders(
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Send configured reminder notifications for open decisions during active local hours."""
    milestones = config.notifications.reminder_minutes
    if not milestones:
        return []
    local_now = now if now is not None else datetime.now().astimezone()
    if local_now.tzinfo is None:
        local_now = local_now.astimezone()
    if not is_within_active_hours(
        local_now,
        config.notifications.active_hours_start,
        config.notifications.active_hours_end,
    ):
        return []

    now_utc = local_now.astimezone(UTC)
    now_iso = now_utc.isoformat(timespec="seconds")
    term_rows = {row["terminal_key"]: row for row in repo.list_terminals()}
    sent: list[dict[str, Any]] = []

    for dec in repo.list_decisions(status="open"):
        if dec.terminal_key:
            trow = term_rows.get(dec.terminal_key)
            if trow and trow.get("finished_at"):
                continue
        created_dt = _parse_iso(dec.created_at)
        if created_dt is None:
            continue
        elapsed_min = (now_utc - created_dt).total_seconds() / 60.0
        already = set(dec.reminders_sent)
        due = [m for m in milestones if elapsed_min >= m and m not in already]
        if not due:
            continue
        highest = max(due)
        target_label = dec.group_key or dec.terminal_key or "global"
        _emit_notifications(
            registry,
            NotificationEvent(
                dedupe_key=f"reminder:{dec.id}:{highest}m",
                kind="decision_reminder",
                title=f"Reminder ({highest}m): Decision #{dec.id} ({target_label})",
                summary=dec.summary,
                terminal_key=dec.terminal_key or None,
                group_key=dec.group_key,
                metadata={
                    "decision_id": dec.id,
                    "milestone_minutes": highest,
                    "elapsed_minutes": int(elapsed_min),
                },
            ),
            repo=repo,
        )
        repo.record_decision_reminder(dec.id, due, reminded_at=now_iso)
        repo.append_audit(
            actor="hcc-daemon",
            action="decision_reminder",
            outcome="ok",
            terminal_key=dec.terminal_key or None,
            group_key=dec.group_key,
            detail={"decision_id": dec.id, "milestone_minutes": highest, "marked": due},
        )
        sent.append(
            {
                "decision_id": dec.id,
                "milestone_minutes": highest,
                "marked": due,
            }
        )
    return sent


def collect_global_policy_fragments(
    config: CommanderConfig,
    registry: PluginRegistry,
) -> tuple[list[str], list[str]]:
    """Gather global policy fragments without leaking any single terminal's state."""
    raw_fragments = list(load_policy_fragments(config))
    warnings: list[str] = []
    for guard in registry.guards:
        gpf_fn = getattr(guard, "global_prompt_fragments", None)
        pf_fn = getattr(guard, "prompt_fragments", None)
        try:
            if callable(gpf_fn):
                raw_fragments.extend(gpf_fn())
            elif callable(pf_fn):
                raw_fragments.extend(pf_fn(_GLOBAL_POLICY_TARGET, {}))
        except Exception as exc:
            warnings.append(f"guard:{guard.guard_id}: {type(exc).__name__}: {exc}")

    deduped: list[str] = []
    seen: set[str] = set()
    for fragment in raw_fragments:
        cleaned = str(fragment).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            deduped.append(cleaned)
    return deduped, warnings


def evaluate_triage_hints(
    guards: Sequence[Any],
    target: Target,
    signals: Mapping[str, Any],
) -> tuple[TriageHint | None, list[str]]:
    """Evaluate optional deterministic 0-token triage_hint hooks on guards."""
    if target.attention_rank == 0:
        return None, []
    warnings: list[str] = []
    for guard in guards:
        hint_fn = getattr(guard, "triage_hint", None)
        if not callable(hint_fn):
            continue
        try:
            hint = hint_fn(target, signals)
        except Exception as exc:
            guard_id = getattr(guard, "guard_id", guard.__class__.__name__)
            warnings.append(f"triage_hint:{guard_id}: {type(exc).__name__}: {exc}")
            continue
        if isinstance(hint, TriageHint) and hint.skip:
            return hint, warnings
    return None, warnings


def _apply_auto_trust(
    client: HcClient,
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    target: Target,
    db_row: Mapping[str, Any],
    sig_facts: Mapping[str, Any],
    new_hkey: str,
    trust_match: FolderTrustMatch,
    warnings: list[str],
) -> dict[str, Any]:
    """Execute a zero-token folder-trust key acceptance under fail-closed PolicyGuard."""
    tkey = target.terminal_key
    triage_item = {
        "terminal_key": tkey,
        "action": "auto_trust",
        "summary": f"Auto-accepted {trust_match.tool} folder trust prompt for {target.cwd}",
        "tool": trust_match.tool,
        "keys": list(trust_match.keys),
        "cursor_on": trust_match.cursor_on,
    }
    guard = evaluate_guards(
        registry.guards,
        target,
        text=f"[keys] {' '.join(trust_match.keys)}",
        action="auto_trust_keys",
        signals=sig_facts,
    )
    if guard.verdict == "defer":
        repo.append_audit(
            actor="hcc-daemon",
            action="auto_trust_cwd",
            outcome="deferred",
            terminal_key=tkey,
            group_key=target.group,
            rule_id=guard.rule_id,
            detail={"reason": guard.reason, "tool": trust_match.tool},
        )
        return {
            "terminal_key": tkey,
            "action": "auto_trust",
            "outcome": "guard_deferred",
            "rule_id": guard.rule_id,
        }

    if guard.verdict in ("deny", "escalate"):
        repo.upsert_terminal(
            tkey,
            paused=True,
            pause_reason=guard.rule_id,
            handled_key=new_hkey,
            triage=triage_item,
        )
        dec = repo.upsert_decision(
            dedupe_key=f"auto-guard:{guard.rule_id}:{tkey}",
            terminal_key=tkey,
            group_key=target.group,
            category="policy",
            summary=f"{triage_item['summary']} (blocked: {guard.reason})",
            recommendation=format_guard_recommendation(guard, has_reply_prompt=False),
            reply_prompt="",
            detail={"rule_id": guard.rule_id, "verdict": guard.verdict},
            terminal_turn=target.turn,
            terminal_status=target.effective_status,
            reopen=True,
        )
        repo.dismiss_superseded_decisions(
            tkey,
            keep_dedupe_key=dec.dedupe_key,
            note=f"superseded by decision #{dec.id}",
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
                repo=repo,
            )
        )
        repo.append_audit(
            actor="hcc-daemon",
            action="auto_trust_cwd",
            outcome=guard.verdict,
            terminal_key=tkey,
            group_key=target.group,
            rule_id=guard.rule_id,
            detail={"reason": guard.reason, "decision_id": dec.id},
        )
        return {
            "terminal_key": tkey,
            "action": "auto_trust",
            "outcome": "guard_escalated",
            "rule_id": guard.rule_id,
            "decision_id": dec.id,
        }

    try:
        live = client.get_terminal(target.address)
    except Exception as exc:
        return {
            "terminal_key": tkey,
            "action": "auto_trust",
            "outcome": "stale",
            "error": str(exc),
        }
    if live.state != "live" or live.effective_status == "working":
        return {"terminal_key": tkey, "action": "auto_trust", "outcome": "stale"}

    try:
        client.keys_terminal(live.address, list(trust_match.keys))
    except Exception as exc:
        repo.append_audit(
            actor="hcc-daemon",
            action="auto_trust_cwd",
            outcome="keys_error",
            terminal_key=tkey,
            group_key=target.group,
            detail={"error": str(exc), "tool": trust_match.tool},
        )
        return {
            "terminal_key": tkey,
            "action": "auto_trust",
            "outcome": "keys_error",
            "error": str(exc),
        }

    breaker = record_auto_outcome(
        int(db_row.get("consecutive_auto", 0)),
        bool(db_row.get("breaker_tripped", 0)),
        max_consecutive=config.core.max_consecutive_auto,
        is_auto_send=True,
    )
    repo.upsert_terminal(
        tkey,
        paused=breaker.tripped,
        pause_reason="circuit_breaker" if breaker.tripped else "",
        handled_key=new_hkey,
        triage=triage_item,
        consecutive_auto=breaker.consecutive,
        breaker_tripped=breaker.tripped,
        last_turn=live.turn,
        last_status=live.effective_status,
        wait_state=None,
    )
    repo.append_audit(
        actor="hcc-daemon",
        action="auto_trust_cwd",
        outcome="ok",
        terminal_key=tkey,
        group_key=target.group,
        rule_id=guard.rule_id,
        detail={
            "tool": trust_match.tool,
            "keys": list(trust_match.keys),
            "cursor_on": trust_match.cursor_on,
            "cwd": target.cwd,
        },
    )
    if breaker.tripped:
        dec = repo.upsert_decision(
            dedupe_key=f"breaker:{tkey}",
            terminal_key=tkey,
            group_key=target.group,
            category="circuit_breaker",
            summary=f"Circuit breaker tripped after {breaker.consecutive} auto sends",
            detail={"consecutive": breaker.consecutive},
            terminal_turn=live.turn,
            terminal_status=live.effective_status,
            reopen=True,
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
                repo=repo,
            )
        )
    return {
        "terminal_key": tkey,
        "action": "auto_trust",
        "outcome": "keys_sent",
        "tool": trust_match.tool,
        "keys": list(trust_match.keys),
        "breaker_tripped": breaker.tripped,
    }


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
    cancel_event: threading.Event | None = None,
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
        reconcile_terminal_activity(client, repo, targets=live_targets, now=current_now)
        for target in live_targets:
            sig_entry = signals_map.get(target.terminal_key)
            sig_wait = (
                to_jsonable(sig_entry.wait_state)
                if sig_entry is not None and sig_entry.wait_state is not None
                else None
            )
            sig_facts_payload = to_jsonable(sig_entry.facts) if sig_entry is not None else None
            if target.effective_status == "working":
                repo.upsert_terminal(
                    target.terminal_key,
                    group_key=target.group,
                    role=target.role,
                    signals=sig_facts_payload,
                    wait_state=None,
                )
            elif sig_wait is not None:
                repo.upsert_terminal(
                    target.terminal_key,
                    group_key=target.group,
                    role=target.role,
                    signals=sig_facts_payload,
                    wait_state=sig_wait,
                )
            else:
                repo.upsert_terminal(
                    target.terminal_key,
                    group_key=target.group,
                    role=target.role,
                    signals=sig_facts_payload,
                )
    archived = 0 if dry_run else archive_stale_decisions(repo, live_keys, now=current_now)

    policy_fragments, policy_warnings = collect_global_policy_fragments(config, registry)
    warnings.extend(policy_warnings)
    policy_fp = policy_fingerprint(policy_fragments)

    candidates: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    handled_keys: dict[str, str] = {}
    target_by_key: dict[str, Target] = {}
    outcomes: list[dict[str, Any]] = []
    auto_trust_preview: list[dict[str, Any]] = []

    for target in live_targets:
        target_by_key[target.terminal_key] = target
        if not target.is_managed and not target.reported:
            skipped.append({"terminal_key": target.terminal_key, "reason": "unmanaged_unreported"})
            continue

        db_row = repo.get_terminal(target.terminal_key) or {}
        sig_entry = signals_map.get(target.terminal_key)
        sig_facts = dict(sig_entry.facts) if sig_entry is not None else {}
        if sig_entry is not None and sig_entry.wait_state is not None:
            sig_facts["_wait_state"] = to_jsonable(sig_entry.wait_state)
        sig_digest = _signals_digest(sig_facts)

        if (
            sig_entry is not None
            and sig_entry.wait_state is not None
            and sig_entry.wait_state.kind == "orchestrator"
            and target.attention_rank != 0
        ):
            skipped.append(
                {
                    "terminal_key": target.terminal_key,
                    "reason": "waiting_external:orchestrator",
                }
            )
            continue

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

        hint, hint_warnings = evaluate_triage_hints(registry.guards, target, sig_facts)
        warnings.extend(hint_warnings)
        if hint is not None and hint.skip:
            skipped.append({"terminal_key": target.terminal_key, "reason": hint.reason})
            if not dry_run and hint.verdict is not None:
                repo.upsert_terminal(
                    target.terminal_key,
                    handled_key=new_hkey,
                    triage=to_jsonable(hint.verdict),
                )
            continue

        trust_match = detect_folder_trust_prompt(
            tail,
            target_cwd=target.cwd,
            trusted_cwd_prefixes=config.core.trusted_cwd_prefixes,
            target_status=target.effective_status,
            target_turn=target.turn,
        )
        if trust_match is not None:
            if dry_run:
                auto_trust_preview.append(
                    {
                        "terminal_key": target.terminal_key,
                        "tool": trust_match.tool,
                        "keys": list(trust_match.keys),
                        "cursor_on": trust_match.cursor_on,
                        "cwd": target.cwd,
                    }
                )
            else:
                outcomes.append(
                    _apply_auto_trust(
                        client,
                        repo,
                        config,
                        registry,
                        target=target,
                        db_row=db_row,
                        sig_facts=sig_facts,
                        new_hkey=new_hkey,
                        trust_match=trust_match,
                        warnings=warnings,
                    )
                )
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
                "status_kind": target.status.kind if target.status and target.status.kind else "",
                "turn": target.turn,
                "signals": to_jsonable(sig_facts),
                "screen_tail": tail,
            }
        )

    if not candidates:
        result: dict[str, Any] = {
            "skipped_llm": True,
            "reason": "auto_trust_only" if (outcomes or auto_trust_preview) else "no_candidates",
            "candidate_count": 0,
            "skipped": skipped,
            "archived_decisions": archived,
            "outcomes": outcomes,
            "warnings": warnings,
        }
        if dry_run:
            result["dry_run"] = True
            result["candidates"] = []
            result["auto_trust"] = auto_trust_preview
        return result

    prompt = build_decide_prompt(candidates, policy_fragments, locale=config.policy.locale)
    if dry_run:
        return {
            "dry_run": True,
            "skipped_llm": True,
            "candidate_count": len(candidates),
            "candidates": candidates,
            "auto_trust": auto_trust_preview,
            "skipped": skipped,
            "prompt": prompt,
            "warnings": warnings,
        }

    chosen_model: str | None = model or config.llm.default_model
    attempts: list[dict[str, Any]] = []
    t_start = time.monotonic()
    try:
        if llm_invoker is not None:
            raw_response = llm_invoker(prompt)
            chosen_launcher = "custom"
            elapsed_ms = int((time.monotonic() - t_start) * 1000)
        else:
            llm_res = invoke_script_llm_with_fallback(
                config,
                launcher=launcher or config.llm.decider_launcher,
                prompt=prompt,
                schema=DECIDE_RESPONSE_SCHEMA,
                model=model or config.llm.default_model,
                effort=effort or config.llm.default_effort,
                timeout=timeout or config.llm.decider_timeout_seconds,
                cancel_event=cancel_event,
            )
            raw_response = llm_res.raw_text
            chosen_launcher = llm_res.launcher
            chosen_model = llm_res.model
            elapsed_ms = llm_res.elapsed_ms
            attempts = list(llm_res.attempts)
            for attempt in attempts:
                warnings.append(
                    f"llm_fallback:{attempt['launcher']}:{attempt['code']}:{attempt['error']}"
                )

        decisions = parse_decide_response(raw_response)
    except CommanderError as exc:
        if exc.code != "LLM_CANCELLED":
            err_attempts = exc.details.get("attempts") if isinstance(exc.details, dict) else None
            repo.append_audit(
                actor="hcc-daemon",
                action="decide_cycle",
                outcome="error",
                detail={
                    "launcher": launcher or config.llm.decider_launcher,
                    "model": chosen_model,
                    "elapsed_ms": int((time.monotonic() - t_start) * 1000),
                    "candidate_count": len(candidates),
                    "error": exc.message,
                    "code": exc.code,
                    "attempts": err_attempts if err_attempts is not None else attempts,
                },
            )
        raise
    except Exception as exc:
        repo.append_audit(
            actor="hcc-daemon",
            action="decide_cycle",
            outcome="error",
            detail={
                "launcher": launcher or config.llm.decider_launcher,
                "model": chosen_model,
                "elapsed_ms": int((time.monotonic() - t_start) * 1000),
                "candidate_count": len(candidates),
                "error": f"{type(exc).__name__}: {exc}",
                "attempts": attempts,
            },
        )
        raise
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
                    terminal_turn=target.turn,
                    terminal_status=target.effective_status,
                    reopen=True,
                )
                repo.dismiss_superseded_decisions(
                    tkey,
                    keep_dedupe_key=dec.dedupe_key,
                    note=f"superseded by decision #{dec.id}",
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
                        repo=repo,
                    )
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
            if guard.verdict == "defer":
                wait_payload = (
                    to_jsonable(sig_entry.wait_state)
                    if sig_entry is not None and sig_entry.wait_state is not None
                    else {
                        "kind": "orchestrator",
                        "label": guard.rule_id,
                        "detail": guard.reason,
                        "signature": f"defer:{guard.rule_id}",
                    }
                )
                repo.upsert_terminal(
                    tkey,
                    handled_key=hkey,
                    triage=item,
                    wait_state=wait_payload,
                )
                repo.append_audit(
                    actor="hcc-daemon",
                    action="auto_send",
                    outcome="deferred",
                    terminal_key=tkey,
                    group_key=target.group,
                    rule_id=guard.rule_id,
                    detail={"reason": guard.reason},
                )
                outcomes.append(
                    {
                        "terminal_key": tkey,
                        "action": action,
                        "outcome": "guard_deferred",
                        "rule_id": guard.rule_id,
                    }
                )
                continue

            if guard.verdict in ("deny", "escalate"):
                repo.upsert_terminal(
                    tkey,
                    paused=True,
                    pause_reason=guard.rule_id,
                    handled_key=hkey,
                    triage=item,
                )
                guarded_reply = reply_text if guard.verdict == "escalate" else ""
                item_rec = str(item.get("recommendation", "")).strip()
                dec = repo.upsert_decision(
                    dedupe_key=f"auto-guard:{guard.rule_id}:{tkey}",
                    terminal_key=tkey,
                    group_key=target.group,
                    category="policy",
                    summary=f"{item['summary']} (blocked: {guard.reason})",
                    recommendation=(
                        item_rec
                        or format_guard_recommendation(
                            guard,
                            has_reply_prompt=bool(guarded_reply),
                        )
                    ),
                    reply_prompt=guarded_reply,
                    detail={"rule_id": guard.rule_id, "verdict": guard.verdict},
                    terminal_turn=target.turn,
                    terminal_status=target.effective_status,
                    reopen=True,
                )
                repo.dismiss_superseded_decisions(
                    tkey,
                    keep_dedupe_key=dec.dedupe_key,
                    note=f"superseded by decision #{dec.id}",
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
                        repo=repo,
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
                send_res = client.send_terminal(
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

            sent_turn = send_res.get("turn") if isinstance(send_res, dict) else None
            expected_turn = live.turn + 1
            if isinstance(sent_turn, int) and sent_turn > expected_turn:
                expected_turn = sent_turn
            expected_status = (
                "working"
                if (isinstance(send_res, dict) and send_res.get("started"))
                else live.effective_status
            )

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
                last_turn=expected_turn,
                last_status=expected_status,
                wait_state=None,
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
                    terminal_turn=expected_turn,
                    terminal_status=expected_status,
                    reopen=True,
                )
                repo.dismiss_superseded_decisions(
                    tkey,
                    keep_dedupe_key=dec.dedupe_key,
                    note=f"superseded by decision #{dec.id}",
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
                        repo=repo,
                    )
                )
            else:
                repo.dismiss_superseded_decisions(tkey, note="superseded by auto_send")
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
            esc_detail: dict[str, Any] = {"next_step": item.get("next_step", "")}
            suggested = _normalize_suggested_replies(item.get("suggested_replies"))
            if suggested:
                esc_detail["suggested_replies"] = suggested
            dec = repo.upsert_decision(
                dedupe_key=f"escalate:{tkey}:{hkey or ''}",
                terminal_key=tkey,
                group_key=target.group,
                category=item.get("category", "general"),
                summary=item["summary"],
                recommendation=item.get("recommendation", ""),
                reply_prompt=str(item.get("reply_prompt", "")).strip(),
                detail=esc_detail,
                terminal_turn=target.turn,
                terminal_status=target.effective_status,
                reopen=True,
            )
            repo.dismiss_superseded_decisions(
                tkey,
                keep_dedupe_key=dec.dedupe_key,
                note=f"superseded by decision #{dec.id}",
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
                    repo=repo,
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
        if action == "wait_external":
            if sig_entry is not None and sig_entry.wait_state is not None:
                wait_payload: dict[str, Any] | None = to_jsonable(sig_entry.wait_state)
            else:
                w_kind = str(item.get("wait_kind") or "other")
                w_label = str(item.get("wait_label") or "Waiting external")
                wait_payload = {
                    "kind": w_kind,
                    "label": w_label,
                    "detail": item["summary"],
                    "signature": f"llm:{w_kind}:{w_label}",
                }
        else:
            wait_payload = (
                to_jsonable(sig_entry.wait_state)
                if sig_entry is not None and sig_entry.wait_state is not None
                else None
            )
        repo.upsert_terminal(
            tkey,
            handled_key=hkey,
            triage=item,
            consecutive_auto=breaker.consecutive,
            breaker_tripped=breaker.tripped,
            wait_state=wait_payload,
        )
        repo.append_audit(
            actor="hcc-daemon",
            action=f"auto_{action}",
            outcome="ok",
            terminal_key=tkey,
            group_key=target.group,
        )
        outcomes.append({"terminal_key": tkey, "action": action, "outcome": action})

    outcome_counts: dict[str, int] = {}
    for o in outcomes:
        key = str(o.get("outcome") or o.get("action") or "unknown")
        outcome_counts[key] = outcome_counts.get(key, 0) + 1

    repo.append_audit(
        actor="hcc-daemon",
        action="decide_cycle",
        outcome="ok",
        detail={
            "launcher": chosen_launcher,
            "model": chosen_model,
            "elapsed_ms": elapsed_ms,
            "candidate_count": len(candidates),
            "skipped_count": len(skipped),
            "outcomes": outcome_counts,
            "attempts": attempts,
        },
    )
    repo.set_meta("last_decide_at", utc_now_iso())
    return {
        "skipped_llm": False,
        "launcher": chosen_launcher,
        "model": chosen_model,
        "elapsed_ms": elapsed_ms,
        "candidate_count": len(candidates),
        "skipped": skipped,
        "archived_decisions": archived,
        "outcomes": outcomes,
        "warnings": warnings,
    }
