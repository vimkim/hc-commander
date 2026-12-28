"""Read-only snapshot loader combining state.db, hc terminals, and WebContributor plugins."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from hc_commander.config import CommanderConfig
from hc_commander.domain.models import (
    CommanderError,
    SignalEntry,
    Target,
    classify_attention_state,
    resolve_wait_state,
    to_jsonable,
)
from hc_commander.domain.screen_blocks import (
    ScreenView,
    detect_screen_prompt,
    parse_screen_to_turns,
    with_revision,
)
from hc_commander.plugins.api import PLUGIN_API_VERSION, PluginRegistry
from hc_commander.runtime.daemon import get_auto_status
from hc_commander.runtime.ops import collect_signals
from hc_commander.store.repo import StateRepo
from hc_commander.transport.hc_client import HcClient
from hc_commander.transport.herdr_app import parse_herdr_app_doc
from hc_commander.transport.transcripts import load_terminal_transcript

_SIGNAL_CACHE_TTL = 60.0
_SIGNAL_STALE_TTL = 300.0
_SIGNAL_CACHE_LOCK = threading.Lock()
_SIGNAL_CACHE: dict[
    tuple[int, tuple[str, ...]],
    tuple[float, dict[str, SignalEntry], list[dict[str, Any]], list[str]],
] = {}
_SIGNAL_INFLIGHT: dict[tuple[int, tuple[str, ...]], threading.Event] = {}
_SIGNAL_REFRESHING: set[tuple[int, tuple[str, ...]]] = set()

_TERMINALS_CACHE_TTL = 0.5
_TERMINALS_CACHE_LOCK = threading.Lock()
_TERMINALS_CACHE: dict[
    tuple[str | None, str | None],
    tuple[float, list[dict[str, Any]], list[Any]],
] = {}
_COMMANDER_DOC_CACHE: dict[tuple[str | None, str | None], tuple[float, Any]] = {}
_TERMINALS_INFLIGHT: dict[tuple[str | None, str | None], threading.Event] = {}


def _cached_collect_signals(
    registry: PluginRegistry,
    targets: Sequence[Target],
) -> tuple[dict[str, SignalEntry], list[dict[str, Any]], list[str]]:
    key = (id(registry), tuple(t.terminal_key for t in targets))
    while True:
        now = time.monotonic()
        wait_ev: threading.Event | None = None
        own_ev: threading.Event | None = None
        start_bg = False
        stale_val: tuple[dict[str, SignalEntry], list[dict[str, Any]], list[str]] | None = None

        with _SIGNAL_CACHE_LOCK:
            cached = _SIGNAL_CACHE.get(key)
            if cached is not None:
                age = now - cached[0]
                if age < _SIGNAL_CACHE_TTL:
                    return cached[1], list(cached[2]), list(cached[3])
                if age < _SIGNAL_STALE_TTL:
                    stale_val = (cached[1], list(cached[2]), list(cached[3]))
                    if key not in _SIGNAL_REFRESHING:
                        _SIGNAL_REFRESHING.add(key)
                        start_bg = True

            if stale_val is None:
                wait_ev = _SIGNAL_INFLIGHT.get(key)
                if wait_ev is None:
                    own_ev = threading.Event()
                    _SIGNAL_INFLIGHT[key] = own_ev

        if stale_val is not None:
            if start_bg:

                def _bg_refresh(
                    bg_key: tuple[int, tuple[str, ...]] = key,
                    bg_targets: tuple[Target, ...] = tuple(targets),
                ) -> None:
                    try:
                        sig_map, sig_banners, sig_warnings = collect_signals(registry, bg_targets)
                        with _SIGNAL_CACHE_LOCK:
                            _SIGNAL_CACHE[bg_key] = (
                                time.monotonic(),
                                sig_map,
                                list(sig_banners),
                                list(sig_warnings),
                            )
                    except Exception:
                        pass
                    finally:
                        with _SIGNAL_CACHE_LOCK:
                            _SIGNAL_REFRESHING.discard(bg_key)

                threading.Thread(
                    target=_bg_refresh,
                    name="hcc-web-sig-refresh",
                    daemon=True,
                ).start()
            return stale_val

        if wait_ev is not None:
            wait_ev.wait(timeout=15.0)
            with _SIGNAL_CACHE_LOCK:
                cached = _SIGNAL_CACHE.get(key)
                if cached is not None:
                    return cached[1], list(cached[2]), list(cached[3])
            continue

        assert own_ev is not None
        try:
            sig_map, sig_banners, sig_warnings = collect_signals(registry, targets)
            with _SIGNAL_CACHE_LOCK:
                _SIGNAL_CACHE[key] = (
                    time.monotonic(),
                    sig_map,
                    list(sig_banners),
                    list(sig_warnings),
                )
            return sig_map, sig_banners, sig_warnings
        finally:
            with _SIGNAL_CACHE_LOCK:
                if _SIGNAL_INFLIGHT.get(key) is own_ev:
                    _SIGNAL_INFLIGHT.pop(key, None)
            own_ev.set()


__all__ = [
    "load_web_status",
    "load_web_terminals",
    "load_web_terminal_screen",
    "load_web_decisions",
    "load_web_commands",
    "load_web_audit",
    "load_web_plugins",
    "load_web_views",
    "load_web_view_data",
]


def _open_ro_if_exists(state_dir: Path) -> StateRepo | None:
    db_path = state_dir / "state.db"
    if not db_path.exists():
        return None
    return StateRepo(db_path, readonly=True)


def _get_cached_commander_doc(session: str | None, socket_path: str | None) -> Any:
    cache_key = (session, socket_path)
    with _TERMINALS_CACHE_LOCK:
        cached = _COMMANDER_DOC_CACHE.get(cache_key)
        if cached is not None and (time.monotonic() - cached[0]) < max(_TERMINALS_CACHE_TTL, 5.0):
            return cached[1]
    return None


def _fetch_live_terminals(
    session: str | None,
    socket_path: str | None,
) -> tuple[list[dict[str, Any]], list[Any], str]:
    cache_key = (session, socket_path)
    while True:
        now = time.monotonic()
        wait_ev: threading.Event | None = None
        own_ev: threading.Event | None = None
        with _TERMINALS_CACHE_LOCK:
            cached = _TERMINALS_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < _TERMINALS_CACHE_TTL:
                return [dict(r) for r in cached[1]], list(cached[2]), ""
            wait_ev = _TERMINALS_INFLIGHT.get(cache_key)
            if wait_ev is None:
                own_ev = threading.Event()
                _TERMINALS_INFLIGHT[cache_key] = own_ev

        if wait_ev is not None:
            wait_ev.wait(timeout=5.0)
            with _TERMINALS_CACHE_LOCK:
                cached = _TERMINALS_CACHE.get(cache_key)
                if cached is not None and (time.monotonic() - cached[0]) < _TERMINALS_CACHE_TTL:
                    return [dict(r) for r in cached[1]], list(cached[2]), ""
            continue

        assert own_ev is not None
        try:
            with HcClient(session=session, socket_path=socket_path, timeout=5.0) as client:
                targets = client.list_terminals(all=False)
                targets.sort(key=lambda t: (t.attention_rank, t.group or "", t.address))
                hints: dict[str, Any] = {}
                try:
                    doc_val, _ = client.doc_get("herdr-app")
                    hints = parse_herdr_app_doc(doc_val)
                except Exception:
                    hints = {}
                commander_doc: Any = None
                try:
                    commander_doc, _ = client.doc_get("hcc.commander")
                except Exception:
                    commander_doc = None
                rows = []
                for t in targets:
                    hint = hints.get(t.address) or hints.get(t.terminal_key)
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
                            "status_kind": t.status.kind if (t.status and t.status.kind) else "",
                            "attention_rank": t.attention_rank,
                            "reported": t.reported,
                            "turn": t.turn,
                            "cwd": t.cwd,
                            "where": t.where,
                            "title": t.title,
                            "app": t.status.app if t.status else "",
                            "status_title": t.status.title if t.status else "",
                            "status_msg": t.status.msg if t.status else "",
                            "first_message": (
                                to_jsonable(t.first_message) if t.first_message else None
                            ),
                            "space_hint": to_jsonable(hint) if hint else None,
                        }
                    )
                cached_at = time.monotonic()
                with _TERMINALS_CACHE_LOCK:
                    _TERMINALS_CACHE[cache_key] = (
                        cached_at,
                        [dict(r) for r in rows],
                        list(targets),
                    )
                    _COMMANDER_DOC_CACHE[cache_key] = (cached_at, commander_doc)
                return rows, targets, ""
        except CommanderError as exc:
            return [], [], exc.message
        except Exception as exc:
            return [], [], f"{type(exc).__name__}: {exc}"
        finally:
            with _TERMINALS_CACHE_LOCK:
                if _TERMINALS_INFLIGHT.get(cache_key) is own_ev:
                    _TERMINALS_INFLIGHT.pop(cache_key, None)
            own_ev.set()


def _dedupe_badges(items: Sequence[dict[str, str]]) -> list[dict[str, str]]:
    """Return badges with empty labels dropped and duplicate labels removed, preserving order."""
    seen: set[str] = set()
    result: list[dict[str, str]] = []
    for item in items:
        label = str(item.get("label") or item.get("text") or "").strip()
        if not label:
            continue
        key = label.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(dict(item))
    return result


def _dedupe_links(items: Sequence[dict[str, str]]) -> list[dict[str, str]]:
    """Return links deduplicated by URL (or label when URL is empty), preserving order."""
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, str]] = []
    for item in items:
        url = str(item.get("url") or "").strip()
        label = str(item.get("label") or "").strip()
        if not url and not label:
            continue
        key = ("url", url) if url else ("label", label.casefold())
        if key in seen:
            continue
        seen.add(key)
        result.append(dict(item))
    return result


def _dedupe_banners(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return banners deduplicated by normalized label/text or serialized payload."""
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        label = str(item.get("label") or item.get("text") or "").strip()
        key = label.casefold() if label else json.dumps(item, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        result.append(dict(item))
    return result


def _apply_web_contributors(
    registry: PluginRegistry,
    snapshot: dict[str, Any],
) -> tuple[
    dict[str, list[dict[str, str]]],
    dict[str, list[dict[str, str]]],
    list[dict[str, Any]],
    list[str],
]:
    badges_map: dict[str, list[dict[str, str]]] = {}
    links_map: dict[str, list[dict[str, str]]] = {}
    banners: list[dict[str, Any]] = []
    warnings: list[str] = []
    for contributor in registry.web_contributors:
        try:
            enr = contributor.enrich(snapshot)
        except Exception as exc:
            warnings.append(f"web:{contributor.plugin_id}: {type(exc).__name__}: {exc}")
            continue
        banners.extend(dict(b) for b in enr.banners)
        for tkey, items in enr.badges_by_terminal.items():
            badges_map.setdefault(tkey, []).extend(dict(i) for i in items)
        for tkey, items in enr.links_by_terminal.items():
            links_map.setdefault(tkey, []).extend(dict(i) for i in items)
    return badges_map, links_map, banners, warnings


def _enrich_terminal_rows(
    rows: Sequence[dict[str, Any]],
    *,
    db_map: Mapping[str, Mapping[str, Any]],
    open_by_term: Mapping[str, int],
    sig_map: Mapping[str, SignalEntry],
    badges_map: Mapping[str, list[dict[str, str]]],
    links_map: Mapping[str, list[dict[str, str]]],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for row in rows:
        tkey = row["terminal_key"]
        db_row = db_map.get(tkey, {})
        sig_entry = sig_map.get(tkey)
        badges: list[dict[str, str]] = []
        links: list[dict[str, str]] = []
        if sig_entry is not None:
            badges.extend(dict(b) for b in sig_entry.badges)
            links.extend(dict(lnk) for lnk in sig_entry.links)
        badges.extend(badges_map.get(tkey, []))
        links.extend(links_map.get(tkey, []))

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
        open_dec = open_by_term.get(tkey, 0)
        wait_state = resolve_wait_state(
            sig_entry.wait_state if sig_entry is not None else None,
            persisted_wait,
            db_row.get("wait_since"),
            triage_data,
            effective_status=str(row.get("effective_status") or ""),
        )
        attn_state, attn_prio = classify_attention_state(
            state=str(row.get("state") or "live"),
            effective_status=str(row.get("effective_status") or ""),
            open_decisions=open_dec,
            paused=paused,
            pause_reason=pause_reason,
            breaker_tripped=breaker_tripped,
            wait_state=wait_state,
            triage=triage_data,
        )
        enriched.append(
            {
                **row,
                "paused": paused,
                "pause_reason": pause_reason,
                "breaker_tripped": breaker_tripped,
                "consecutive_auto": int(db_row.get("consecutive_auto", 0)),
                "open_decisions": open_dec,
                "attention_state": attn_state,
                "attention_priority": attn_prio,
                "wait_state": wait_state,
                "triage": triage_data,
                "badges": _dedupe_badges(badges),
                "links": _dedupe_links(links),
            }
        )
    enriched.sort(
        key=lambda item: (
            int(item.get("attention_priority", 5)),
            str(item.get("group") or ""),
            str(item.get("address") or ""),
        )
    )
    return enriched


def load_web_status(
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    state_dir: Path,
    session: str | None = None,
    socket_path: str | None = None,
) -> dict[str, Any]:
    db_map: dict[str, dict[str, Any]] = {}
    open_by_term: dict[str, int] = {}
    repo = _open_ro_if_exists(state_dir)
    if repo is None:
        auto: dict[str, Any] = {
            "effective_mode": "off",
            "auto_decide_enabled": False,
            "watch_only": False,
            "daemon_running": False,
            "daemon_pid": None,
            "daemon_started_at": None,
            "daemon_heartbeat_at": None,
            "last_decide_at": None,
            "hc_connected": False,
            "last_error": "",
            "open_decisions": 0,
            "pending_commands": 0,
            "paused_terminals": 0,
            "decide_interval_seconds": config.core.decide_interval_seconds,
            "state_dir": str(state_dir),
        }
    else:
        try:
            auto = get_auto_status(repo, config, state_dir=state_dir)
            for item in repo.list_terminals():
                db_map[item["terminal_key"]] = item
            for dec in repo.list_decisions(status="open"):
                open_by_term[dec.terminal_key] = open_by_term.get(dec.terminal_key, 0) + 1
        finally:
            repo.close()

    rows, targets, hc_err = _fetch_live_terminals(session, socket_path)
    warnings: list[str] = []
    if hc_err:
        warnings.append(f"hc: {hc_err}")

    sig_map: dict[str, SignalEntry] = {}
    banners: list[dict[str, Any]] = []
    if registry.signals and targets:
        sig_map, sig_banners, sig_warnings = _cached_collect_signals(registry, targets)
        banners.extend(sig_banners)
        warnings.extend(sig_warnings)

    _, _, web_banners, web_warnings = _apply_web_contributors(
        registry, {"auto": auto, "terminals": rows}
    )
    banners.extend(web_banners)
    warnings.extend(web_warnings)

    enriched = _enrich_terminal_rows(
        rows,
        db_map=db_map,
        open_by_term=open_by_term,
        sig_map=sig_map,
        badges_map={},
        links_map={},
    )
    needs_decision_count = sum(1 for r in enriched if r["attention_state"] == "needs_decision")
    waiting_external_count = sum(1 for r in enriched if r["attention_state"] == "waiting_external")

    return {
        "auto": auto,
        "hc_reachable": not bool(hc_err),
        "live_terminals": len(rows),
        "attention_terminals": needs_decision_count,
        "waiting_external_terminals": waiting_external_count,
        "commander": _get_cached_commander_doc(session, socket_path),
        "banners": _dedupe_banners(banners),
        "warnings": warnings,
    }


def load_web_terminals(
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    state_dir: Path,
    session: str | None = None,
    socket_path: str | None = None,
) -> dict[str, Any]:
    rows, targets, hc_err = _fetch_live_terminals(session, socket_path)
    warnings: list[str] = []
    if hc_err:
        warnings.append(f"hc: {hc_err}")

    db_map: dict[str, dict[str, Any]] = {}
    open_by_term: dict[str, int] = {}
    repo = _open_ro_if_exists(state_dir)
    if repo is not None:
        try:
            for item in repo.list_terminals():
                db_map[item["terminal_key"]] = item
            for dec in repo.list_decisions(status="open"):
                open_by_term[dec.terminal_key] = open_by_term.get(dec.terminal_key, 0) + 1
        finally:
            repo.close()

    sig_map = {}
    banners: list[dict[str, Any]] = []
    if registry.signals and targets:
        sig_map, sig_banners, sig_warnings = _cached_collect_signals(registry, targets)
        banners.extend(sig_banners)
        warnings.extend(sig_warnings)

    badges_map, links_map, web_banners, web_warnings = _apply_web_contributors(
        registry, {"terminals": rows}
    )
    banners.extend(web_banners)
    warnings.extend(web_warnings)

    enriched = _enrich_terminal_rows(
        rows,
        db_map=db_map,
        open_by_term=open_by_term,
        sig_map=sig_map,
        badges_map=badges_map,
        links_map=links_map,
    )

    return {
        "terminals": enriched,
        "commander": _get_cached_commander_doc(session, socket_path),
        "banners": _dedupe_banners(banners),
        "warnings": warnings,
    }


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Return True if any ETag token in If-None-Match matches the current strong ETag."""
    if not if_none_match:
        return False
    for raw_token in if_none_match.split(","):
        token = raw_token.strip()
        if not token:
            continue
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token == etag:
            return True
    return False


def _compute_screen_etag(
    render_mode: str,
    target: Target,
    read_res: Mapping[str, Any],
    text: str,
    view: ScreenView | None,
) -> str:
    """Compute a strong ETag covering terminal metadata, read status, and rendered view/text."""
    parts = [
        render_mode,
        target.state,
        target.effective_status,
        target.group or "",
        target.cwd,
        bool(read_res.get("complete", True)),
        str(read_res.get("how", "screen")),
        read_res.get("why"),
        view.revision if view is not None else text,
    ]
    raw = json.dumps(parts, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:20]
    return f'"{digest}"'


def load_web_terminal_screen(
    terminal_key: str,
    *,
    session: str | None = None,
    socket_path: str | None = None,
    lines: int = 120,
    render: str = "raw",
    max_turns: int = 80,
    if_none_match: str | None = None,
) -> dict[str, Any]:
    clamped = max(0, min(int(lines), 1000))
    clamped_turns = max(10, min(int(max_turns), 200))
    render_mode = render if render in {"raw", "auto", "screen"} else "raw"
    with HcClient(session=session, socket_path=socket_path, timeout=5.0) as client:
        addr = terminal_key
        if ":" in terminal_key:
            core_part, tail = terminal_key.split(":", 1)
            if not client.core_id or core_part == client.core_id:
                addr = tail
        target = client.get_terminal(addr)
        app = target.status.app if target.status else ""
        view: ScreenView | None = None

        if render_mode == "auto":
            view, reason = load_terminal_transcript(target, max_turns=clamped_turns)
            if view is not None and view.turns:
                # Native JSONL transcript replaces scrollback, so fetch only the live bottom screen
                # to detect active prompts without triggering slow alternate-screen stitching.
                read_lines = 0
                read_res = client.read_terminal(target.address, lines=0)
                text = str(read_res.get("text", ""))
                prompt = detect_screen_prompt(text, app=app)
                if prompt is not None:
                    if view.revision:
                        prompt_rev = hashlib.sha256(
                            f"{view.revision}:{prompt.fingerprint}:{prompt.detail}".encode()
                        ).hexdigest()[:16]
                        view = replace(view, prompt=prompt, revision=prompt_rev)
                    else:
                        view = with_revision(replace(view, prompt=prompt))
            else:
                read_lines = clamped
                read_res = client.read_terminal(target.address, lines=clamped)
                text = str(read_res.get("text", ""))
                view = parse_screen_to_turns(
                    text,
                    app=app,
                    cols=target.cols,
                    fallback_reason=reason,
                )
        elif render_mode == "screen":
            read_lines = clamped
            read_res = client.read_terminal(target.address, lines=clamped)
            text = str(read_res.get("text", ""))
            view = parse_screen_to_turns(text, app=app, cols=target.cols)
        else:
            read_lines = clamped
            read_res = client.read_terminal(target.address, lines=clamped)
            text = str(read_res.get("text", ""))

        etag = _compute_screen_etag(render_mode, target, read_res, text, view)
        if _etag_matches(if_none_match, etag):
            return {"ok": True, "not_modified": True, "etag": etag}

        payload: dict[str, Any] = {
            "ok": True,
            "terminal_key": target.terminal_key,
            "address": target.address,
            "name": target.name,
            "group": target.group,
            "state": target.state,
            "effective_status": target.effective_status,
            "cwd": target.cwd,
            "app": app,
            "cols": target.cols,
            "rows": target.rows,
            "text": text,
            "complete": bool(read_res.get("complete", True)),
            "how": str(read_res.get("how", "screen")),
            "why": read_res.get("why"),
            "lines": read_lines,
            "etag": etag,
        }
        if view is not None:
            payload["view"] = to_jsonable(view)
        return payload


def load_web_decisions(
    *,
    state_dir: Path,
    status: str | None = "open",
) -> dict[str, Any]:
    repo = _open_ro_if_exists(state_dir)
    if repo is None:
        return {"decisions": []}
    try:
        filter_status = None if status == "all" else status
        items: list[dict[str, Any]] = []
        for dec in repo.list_decisions(status=filter_status):
            row = to_jsonable(dec)
            parsed_detail: dict[str, Any] = {}
            if dec.detail_json:
                try:
                    loaded = json.loads(dec.detail_json)
                    if isinstance(loaded, dict):
                        parsed_detail = loaded
                except json.JSONDecodeError:
                    parsed_detail = {}
            row["detail"] = parsed_detail
            items.append(row)
        return {"decisions": items}
    finally:
        repo.close()


def load_web_commands(
    *,
    state_dir: Path,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    repo = _open_ro_if_exists(state_dir)
    if repo is None:
        return {"commands": []}
    try:
        items = [to_jsonable(c) for c in repo.list_commands(status=status, limit=limit)]
        return {"commands": items}
    finally:
        repo.close()


def load_web_audit(*, state_dir: Path, limit: int = 50) -> dict[str, Any]:
    repo = _open_ro_if_exists(state_dir)
    if repo is None:
        return {"audit": []}
    try:
        return {"audit": repo.list_audit(limit=limit)}
    finally:
        repo.close()


def load_web_plugins(registry: PluginRegistry) -> dict[str, Any]:
    views = load_web_views(registry)
    actions = sorted(f"{pid}:{aid}" for pid, aid in registry.action_handlers)
    return {
        "api_version": PLUGIN_API_VERSION,
        "plugins": list(registry.loaded_plugins.values()),
        "diagnostics": [to_jsonable(d) for d in registry.diagnostics],
        "guards": [getattr(g, "guard_id", "") for g in registry.guards],
        "watchers": [w.plugin_id for w in registry.watchers],
        "notifiers": sorted(registry.notifiers.keys()),
        "provisioners": sorted(registry.provisioners.keys()),
        "web_views": views,
        "plugin_actions": actions,
    }


def load_web_views(registry: PluginRegistry) -> list[dict[str, Any]]:
    """Return all registered plugin WebViewSpecs sorted by (order, view_id)."""
    specs: list[tuple[int, str, dict[str, Any]]] = []
    seen: set[str] = set()
    for provider in registry.web_view_providers:
        try:
            items = provider.views()
        except Exception:
            continue
        for spec in items:
            if spec.view_id in seen:
                continue
            seen.add(spec.view_id)
            specs.append((spec.order, spec.view_id, to_jsonable(spec)))
    specs.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in specs]


def _enrich_space_entry(
    entry: dict[str, Any],
    term_by_key: Mapping[str, Mapping[str, Any]],
) -> None:
    """Backfill attention_state, wait_state, and runtime fields on a plugin space entry."""
    tkey = str(entry.get("terminal_key") or "").strip()
    live = term_by_key.get(tkey) if tkey else None
    if live is not None:
        for field_name in (
            "attention_state",
            "attention_priority",
            "wait_state",
            "paused",
            "pause_reason",
            "breaker_tripped",
            "triage",
        ):
            val = entry.get(field_name)
            if val is None or val == "":
                if live.get(field_name) is not None:
                    entry[field_name] = live[field_name]
        if not entry.get("effective_status") and live.get("effective_status"):
            entry["effective_status"] = live["effective_status"]
        if entry.get("open_decisions") is None and live.get("open_decisions") is not None:
            entry["open_decisions"] = live["open_decisions"]

    if not entry.get("attention_state"):
        triage_val = entry.get("triage")
        wait_val = entry.get("wait_state")
        attn_state, attn_prio = classify_attention_state(
            state=str(entry.get("state") or "live"),
            effective_status=str(entry.get("effective_status") or ""),
            open_decisions=int(entry.get("open_decisions") or 0),
            paused=bool(entry.get("paused", False)),
            pause_reason=str(entry.get("pause_reason") or ""),
            breaker_tripped=bool(entry.get("breaker_tripped", False)),
            wait_state=wait_val if isinstance(wait_val, Mapping) else None,
            triage=triage_val if isinstance(triage_val, Mapping) else None,
        )
        entry["attention_state"] = attn_state
        entry.setdefault("attention_priority", attn_prio)


def _enrich_view_spaces(
    payload: dict[str, Any],
    terminals: Sequence[Mapping[str, Any]],
) -> None:
    """Enrich spaces inside kanban cards, state_graph items, and unregistered_items."""
    data = payload.get("data")
    if not isinstance(data, dict):
        return
    term_by_key = {
        str(row.get("terminal_key") or ""): row for row in terminals if row.get("terminal_key")
    }

    def _enrich_list(entries: Any) -> None:
        if not isinstance(entries, list):
            return
        for sp in entries:
            if isinstance(sp, dict):
                _enrich_space_entry(sp, term_by_key)

    columns = data.get("columns")
    if isinstance(columns, list):
        for col in columns:
            if isinstance(col, dict) and isinstance(col.get("cards"), list):
                for card in col["cards"]:
                    if isinstance(card, dict):
                        _enrich_list(card.get("spaces"))

    items = data.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                _enrich_list(item.get("spaces"))

    _enrich_list(data.get("unregistered_items"))


def load_web_view_data(
    view_id: str,
    config: CommanderConfig,
    registry: PluginRegistry,
    *,
    state_dir: Path,
    session: str | None = None,
    socket_path: str | None = None,
    params: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Resolve and render a registered plugin WebViewData snapshot."""
    target_provider = None
    target_spec = None
    for provider in registry.web_view_providers:
        try:
            for spec in provider.views():
                if spec.view_id == view_id:
                    target_provider = provider
                    target_spec = spec
                    break
        except Exception:
            continue
        if target_provider is not None:
            break
    if target_provider is None or target_spec is None:
        return None

    term_snapshot = load_web_terminals(
        config,
        registry,
        state_dir=state_dir,
        session=session,
        socket_path=socket_path,
    )
    context = {
        "terminals": term_snapshot.get("terminals", []),
        "banners": term_snapshot.get("banners", []),
        "warnings": term_snapshot.get("warnings", []),
        "state_dir": str(state_dir),
        "session": session,
    }
    try:
        rendered = target_provider.render_view(view_id, context, dict(params or {}))
        payload = to_jsonable(rendered)
        _enrich_view_spaces(payload, term_snapshot.get("terminals", []))
        if term_snapshot.get("warnings"):
            existing_warnings = list(payload.get("warnings") or [])
            payload["warnings"] = [*existing_warnings, *term_snapshot["warnings"]]
        return payload
    except Exception as exc:
        return {
            "view_id": target_spec.view_id,
            "kind": target_spec.kind,
            "title": target_spec.title,
            "data": {},
            "warnings": [f"view:{target_provider.plugin_id}: {type(exc).__name__}: {exc}"],
            "generated_at": "",
        }
