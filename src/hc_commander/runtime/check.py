"""Two-phase cursor digest and zero-token / 1-shot LLM check pipeline."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from hc_commander.config import CommanderConfig
from hc_commander.domain.models import Target, to_jsonable
from hc_commander.domain.triage import (
    CHECK_RESPONSE_SCHEMA,
    build_check_prompt,
    compute_handled_key,
    normalize_screen_tail,
    parse_check_response,
    policy_fingerprint,
    should_skip_triage,
)
from hc_commander.plugins.api import PluginRegistry
from hc_commander.plugins.builtins import invoke_script_llm_with_fallback
from hc_commander.runtime.decider import collect_global_policy_fragments, evaluate_triage_hints
from hc_commander.runtime.ops import collect_signals
from hc_commander.store.repo import StateRepo
from hc_commander.transport.hc_client import HcClient

__all__ = ["run_digest", "run_check"]


def _snapshot_targets(targets: list[Target]) -> dict[str, dict[str, Any]]:
    return {
        t.terminal_key: {
            "address": t.address,
            "name": t.name,
            "group": t.group,
            "state": t.state,
            "effective_status": t.effective_status,
            "turn": t.turn,
            "cwd": t.cwd,
        }
        for t in targets
    }


def _compute_delta(
    current: dict[str, dict[str, Any]],
    committed: dict[str, dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    prev = committed or {}
    changes: list[dict[str, Any]] = []
    for key, cur in sorted(current.items()):
        old = prev.get(key)
        if old is None:
            changes.append({"kind": "new", "terminal_key": key, **cur})
        elif old.get("effective_status") != cur.get("effective_status") or old.get(
            "turn"
        ) != cur.get("turn"):
            changes.append(
                {
                    "kind": "changed",
                    "terminal_key": key,
                    "prev_status": old.get("effective_status"),
                    "prev_turn": old.get("turn"),
                    **cur,
                }
            )
    for key, old in sorted(prev.items()):
        if key not in current:
            changes.append({"kind": "removed", "terminal_key": key, **old})
    return changes


def run_digest(
    client: HcClient,
    repo: StateRepo,
    *,
    scope: str = "default",
    since_last: bool = False,
    no_advance: bool = False,
    managed_only: bool = False,
) -> dict[str, Any]:
    """Compute terminal status summary or delta against the last committed cursor."""
    labels = {"hcc.managed": "1"} if managed_only else None
    targets = client.list_terminals(all=False, labels=labels)
    targets.sort(key=lambda t: (t.attention_rank, t.group or "", t.address))
    snapshot = _snapshot_targets(targets)

    committed, _ = repo.get_cursor(scope)
    if since_last:
        changes = _compute_delta(snapshot, committed)
    else:
        changes = [{"kind": "live", "terminal_key": k, **v} for k, v in snapshot.items()]

    if not no_advance:
        repo.commit_cursor(scope, snapshot)

    attention = [snapshot[t.terminal_key] for t in targets if t.attention_rank == 0]
    return {
        "scope": scope,
        "since_last": since_last,
        "advanced": not no_advance,
        "total_live": len(targets),
        "change_count": len(changes),
        "attention_count": len(attention),
        "changes": changes,
        "attention": attention,
    }


def _signals_digest(facts: dict[str, Any]) -> str:
    if not facts:
        return ""
    raw = json.dumps(to_jsonable(facts), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def run_check(
    client: HcClient,
    repo: StateRepo,
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    scope: str = "default",
    dry_run: bool = False,
    no_advance: bool = False,
    managed_only: bool = False,
    launcher: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    timeout: int | None = None,
) -> dict[str, Any]:
    """Two-phase delta check: zero-token fast path, deep peek, 1-shot LLM, cursor commit."""
    labels = {"hcc.managed": "1"} if managed_only else None
    targets = client.list_terminals(all=False, labels=labels)
    targets.sort(key=lambda t: (t.attention_rank, t.group or "", t.address))
    snapshot = _snapshot_targets(targets)

    committed, _ = repo.get_cursor(scope)
    changes = _compute_delta(snapshot, committed)
    open_decisions = repo.list_decisions(status="open")
    changed_keys = {c["terminal_key"] for c in changes if c["kind"] in ("new", "changed")}
    attention_keys = {t.terminal_key for t in targets if t.attention_rank == 0}

    signals_map, _, warnings = (
        collect_signals(registry, targets) if registry.signals else ({}, [], [])
    )
    policy_fragments, policy_warnings = collect_global_policy_fragments(config, registry)
    warnings.extend(policy_warnings)
    policy_fp = policy_fingerprint(policy_fragments)

    # Zero-token fast path: nothing changed and nothing blocked/open.
    if not changed_keys and not attention_keys and not open_decisions:
        if not no_advance and not dry_run:
            repo.commit_cursor(scope, snapshot)
        return {
            "scope": scope,
            "skipped_llm": True,
            "reason": "no_changes",
            "overview": f"No changes: {len(targets)} live terminals.",
            "items": [],
            "open_decisions": 0,
            "warnings": warnings,
        }

    # Gather deep reads for blocked/error/changed candidates.
    candidates: list[dict[str, Any]] = []
    handled_keys: dict[str, str] = {}
    for target in targets:
        if target.terminal_key not in (changed_keys | attention_keys):
            continue
        db_row = repo.get_terminal(target.terminal_key) or {}
        lines = 60 if target.attention_rank == 0 else 40
        screen_raw = ""
        try:
            rd = client.read_terminal(target.address, lines=lines)
            screen_raw = str(rd.get("text", ""))
        except Exception as exc:
            warnings.append(f"read:{target.address}: {type(exc).__name__}: {exc}")
        tail = normalize_screen_tail(screen_raw, max_lines=40)
        sig_entry = signals_map.get(target.terminal_key)
        sig_facts = sig_entry.facts if sig_entry is not None else {}
        sig_digest = _signals_digest(sig_facts)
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
            in_cooldown=False,
            prev_handled_key=db_row.get("handled_key"),
            new_handled_key=new_hkey,
        )
        if skip and target.attention_rank != 0:
            warnings.append(f"skip:{target.address}:{skip_reason}")
            continue

        hint, hint_warnings = evaluate_triage_hints(registry.guards, target, sig_facts)
        warnings.extend(hint_warnings)
        if hint is not None and hint.skip:
            warnings.append(f"skip:{target.address}:{hint.reason}")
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
        if not no_advance and not dry_run:
            repo.commit_cursor(scope, snapshot)
        return {
            "scope": scope,
            "skipped_llm": True,
            "reason": "no_candidates",
            "overview": f"No triage candidates: {len(targets)} live terminals.",
            "items": [],
            "open_decisions": len(open_decisions),
            "warnings": warnings,
        }

    prompt = build_check_prompt(candidates, policy_fragments, locale=config.policy.locale)
    if dry_run:
        return {
            "scope": scope,
            "dry_run": True,
            "skipped_llm": True,
            "candidate_count": len(candidates),
            "candidates": candidates,
            "prompt": prompt,
            "open_decisions": len(open_decisions),
            "warnings": warnings,
        }

    # Stage cursor BEFORE calling LLM so failures never lose the delta.
    if not no_advance:
        repo.stage_cursor(scope, snapshot)

    llm_res = invoke_script_llm_with_fallback(
        config,
        launcher=launcher,
        prompt=prompt,
        schema=CHECK_RESPONSE_SCHEMA,
        model=model or config.llm.default_model,
        effort=effort or config.llm.default_effort,
        timeout=timeout or config.llm.decider_timeout_seconds,
    )
    for attempt in llm_res.attempts:
        warnings.append(f"llm_fallback:{attempt['launcher']}:{attempt['code']}:{attempt['error']}")
    parsed = parse_check_response(llm_res.raw_text)

    # Persist triage verdicts and commit staged cursor only after success.
    target_by_key = {t.terminal_key: t for t in targets}
    rendered_items: list[dict[str, Any]] = []
    for item in parsed["items"]:
        tkey = item["terminal_key"]
        verdict = item["verdict"]
        target = target_by_key.get(tkey)
        repo.upsert_terminal(
            tkey,
            group_key=target.group if target else None,
            role=target.role if target else None,
            handled_key=handled_keys.get(tkey),
            triage=to_jsonable(verdict),
        )
        rendered_items.append({"terminal_key": tkey, **to_jsonable(verdict)})

    if not no_advance:
        repo.commit_cursor(scope)

    return {
        "scope": scope,
        "skipped_llm": False,
        "launcher": llm_res.launcher,
        "model": llm_res.model,
        "elapsed_ms": llm_res.elapsed_ms,
        "overview": parsed["overview"],
        "items": rendered_items,
        "open_decisions": len(open_decisions),
        "warnings": warnings,
    }
