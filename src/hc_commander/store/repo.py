"""Repository operations over the unified SQLite WAL state database."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from hc_commander.domain.models import (
    CommanderError,
    DecisionRecord,
    OperatorCommand,
    WaitState,
    to_jsonable,
)
from hc_commander.domain.state_machine import transition_decision
from hc_commander.store.db import open_db

__all__ = ["StateRepo", "utc_now_iso"]

_UNSET: Any = object()
_T = TypeVar("_T")


def _is_sqlite_locked(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _wait_identity(payload: dict[str, Any]) -> tuple[str, str]:
    kind = str(payload.get("kind") or "")
    sig = str(payload.get("signature") or payload.get("label") or "")
    return kind, sig


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class StateRepo:
    """Thin data-access layer wrapping the 7 core tables in state.db."""

    def __init__(
        self,
        path: Path,
        *,
        readonly: bool = False,
        busy_timeout_ms: int | None = None,
    ) -> None:
        self.path = path
        self.readonly = readonly
        self._conn = open_db(path, readonly=readonly, busy_timeout_ms=busy_timeout_ms)

    def _write(self, fn: Callable[[], _T], *, retries: int = 3) -> _T:
        for attempt in range(retries + 1):
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                result = fn()
                self._conn.execute("COMMIT")
                return result
            except sqlite3.OperationalError as exc:
                if self._conn.in_transaction:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                if _is_sqlite_locked(exc) and attempt < retries:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
            except BaseException:
                if self._conn.in_transaction:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
        raise AssertionError("unreachable")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> StateRepo:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # --- meta ---

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        def _op() -> None:
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

        self._write(_op)

    # --- cursors ---

    def get_cursor(self, scope: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        row = self._conn.execute(
            "SELECT committed_json, pending_json FROM cursors WHERE scope = ?",
            (scope,),
        ).fetchone()
        if row is None:
            return None, None
        committed = json.loads(row["committed_json"]) if row["committed_json"] else None
        pending = json.loads(row["pending_json"]) if row["pending_json"] else None
        return committed, pending

    def stage_cursor(self, scope: str, payload: dict[str, Any]) -> None:
        now = utc_now_iso()
        encoded = json.dumps(to_jsonable(payload), separators=(",", ":"))

        def _op() -> None:
            self._conn.execute(
                "INSERT INTO cursors (scope, pending_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(scope) DO UPDATE SET pending_json = excluded.pending_json, "
                "updated_at = excluded.updated_at",
                (scope, encoded, now),
            )

        self._write(_op)

    def commit_cursor(self, scope: str, payload: dict[str, Any] | None = None) -> None:
        now = utc_now_iso()
        encoded = (
            json.dumps(to_jsonable(payload), separators=(",", ":")) if payload is not None else None
        )

        def _op() -> None:
            if encoded is not None:
                self._conn.execute(
                    "INSERT INTO cursors (scope, committed_json, pending_json, updated_at) "
                    "VALUES (?, ?, NULL, ?) "
                    "ON CONFLICT(scope) DO UPDATE SET committed_json = excluded.committed_json, "
                    "pending_json = NULL, updated_at = excluded.updated_at",
                    (scope, encoded, now),
                )
            else:
                self._conn.execute(
                    "UPDATE cursors SET committed_json = COALESCE(pending_json, committed_json), "
                    "pending_json = NULL, updated_at = ? WHERE scope = ?",
                    (now, scope),
                )

        self._write(_op)

    def clear_pending_cursor(self, scope: str) -> None:
        now = utc_now_iso()

        def _op() -> None:
            self._conn.execute(
                "UPDATE cursors SET pending_json = NULL, updated_at = ? WHERE scope = ?",
                (now, scope),
            )

        self._write(_op)

    # --- terminal_state ---

    def upsert_terminal(
        self,
        terminal_key: str,
        *,
        group_key: str | None = None,
        role: str | None = None,
        paused: bool | None = None,
        excluded: bool | None = None,
        pause_reason: str | None = None,
        handled_key: str | None = None,
        triage: dict[str, Any] | None = None,
        signals: dict[str, Any] | None = None,
        consecutive_auto: int | None = None,
        breaker_tripped: bool | None = None,
        finished_at: str | None = None,
        last_turn: int | None = None,
        last_status: str | None = None,
        last_user_activity_at: str | None = None,
        wait_state: Any = _UNSET,
    ) -> None:
        now = utc_now_iso()

        def _op() -> None:
            existing = self.get_terminal(terminal_key)
            if wait_state is _UNSET:
                wait_state_json = (existing or {}).get("wait_state_json")
                wait_since = (existing or {}).get("wait_since")
            elif wait_state is None:
                wait_state_json = None
                wait_since = None
            else:
                raw_wait = (
                    to_jsonable(wait_state)
                    if isinstance(wait_state, WaitState)
                    else dict(wait_state)
                )
                if not raw_wait or not (raw_wait.get("kind") or raw_wait.get("label")):
                    wait_state_json = None
                    wait_since = None
                else:
                    prev_raw = None
                    prev_json = (existing or {}).get("wait_state_json")
                    if prev_json:
                        try:
                            prev_raw = json.loads(prev_json)
                        except json.JSONDecodeError:
                            prev_raw = None
                    prev_since = (existing or {}).get("wait_since")
                    if (
                        isinstance(prev_raw, dict)
                        and prev_since
                        and _wait_identity(prev_raw) == _wait_identity(raw_wait)
                    ):
                        wait_since = prev_since
                    else:
                        wait_since = str(raw_wait.get("since") or now)
                    raw_wait["since"] = wait_since
                    wait_state_json = json.dumps(to_jsonable(raw_wait), separators=(",", ":"))
            row = {
                "group_key": (
                    group_key if group_key is not None else (existing or {}).get("group_key")
                ),
                "role": role if role is not None else (existing or {}).get("role"),
                "paused": (
                    int(paused) if paused is not None else int((existing or {}).get("paused", 0))
                ),
                "excluded": (
                    int(excluded)
                    if excluded is not None
                    else int((existing or {}).get("excluded", 0))
                ),
                "pause_reason": (
                    pause_reason
                    if pause_reason is not None
                    else (existing or {}).get("pause_reason", "")
                ),
                "handled_key": (
                    handled_key if handled_key is not None else (existing or {}).get("handled_key")
                ),
                "triage_json": (
                    json.dumps(to_jsonable(triage), separators=(",", ":"))
                    if triage is not None
                    else (existing or {}).get("triage_json")
                ),
                "signals_json": (
                    json.dumps(to_jsonable(signals), separators=(",", ":"))
                    if signals is not None
                    else (existing or {}).get("signals_json")
                ),
                "consecutive_auto": (
                    consecutive_auto
                    if consecutive_auto is not None
                    else int((existing or {}).get("consecutive_auto", 0))
                ),
                "breaker_tripped": (
                    int(breaker_tripped)
                    if breaker_tripped is not None
                    else int((existing or {}).get("breaker_tripped", 0))
                ),
                "finished_at": (
                    finished_at if finished_at is not None else (existing or {}).get("finished_at")
                ),
                "last_turn": (
                    last_turn if last_turn is not None else (existing or {}).get("last_turn")
                ),
                "last_status": (
                    last_status
                    if last_status is not None
                    else (existing or {}).get("last_status", "")
                ),
                "last_user_activity_at": (
                    last_user_activity_at
                    if last_user_activity_at is not None
                    else (existing or {}).get("last_user_activity_at")
                ),
                "wait_state_json": wait_state_json,
                "wait_since": wait_since,
            }
            self._conn.execute(
                """
                INSERT INTO terminal_state (
                    terminal_key, group_key, role, paused, excluded, pause_reason,
                    handled_key, triage_json, signals_json, consecutive_auto,
                    breaker_tripped, last_seen_at, finished_at,
                    last_turn, last_status, last_user_activity_at,
                    wait_state_json, wait_since
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(terminal_key) DO UPDATE SET
                    group_key = excluded.group_key,
                    role = excluded.role,
                    paused = excluded.paused,
                    excluded = excluded.excluded,
                    pause_reason = excluded.pause_reason,
                    handled_key = excluded.handled_key,
                    triage_json = excluded.triage_json,
                    signals_json = excluded.signals_json,
                    consecutive_auto = excluded.consecutive_auto,
                    breaker_tripped = excluded.breaker_tripped,
                    last_seen_at = excluded.last_seen_at,
                    finished_at = excluded.finished_at,
                    last_turn = excluded.last_turn,
                    last_status = excluded.last_status,
                    last_user_activity_at = excluded.last_user_activity_at,
                    wait_state_json = excluded.wait_state_json,
                    wait_since = excluded.wait_since
                """,
                (
                    terminal_key,
                    row["group_key"],
                    row["role"],
                    row["paused"],
                    row["excluded"],
                    row["pause_reason"],
                    row["handled_key"],
                    row["triage_json"],
                    row["signals_json"],
                    row["consecutive_auto"],
                    row["breaker_tripped"],
                    now,
                    row["finished_at"],
                    row["last_turn"],
                    row["last_status"],
                    row["last_user_activity_at"],
                    row["wait_state_json"],
                    row["wait_since"],
                ),
            )

        self._write(_op)

    def get_terminal(self, terminal_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM terminal_state WHERE terminal_key = ?",
            (terminal_key,),
        ).fetchone()
        return dict(row) if row is not None else None

    def list_terminals(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM terminal_state ORDER BY last_seen_at DESC"
        ).fetchall()
        return [dict(row) for row in rows]

    # --- decisions ---

    @staticmethod
    def _row_to_decision(row: sqlite3.Row) -> DecisionRecord:
        keys = row.keys()
        raw_turn = row["terminal_turn"] if "terminal_turn" in keys else None
        raw_status = row["terminal_status"] if "terminal_status" in keys else ""
        raw_reminders = row["reminders_sent_json"] if "reminders_sent_json" in keys else "[]"
        reminders_tuple: tuple[int, ...] = ()
        if raw_reminders:
            try:
                parsed_rem = json.loads(raw_reminders)
                if isinstance(parsed_rem, list):
                    reminders_tuple = tuple(int(m) for m in parsed_rem if isinstance(m, int))
            except (json.JSONDecodeError, TypeError, ValueError):
                reminders_tuple = ()
        last_reminded_at = row["last_reminded_at"] if "last_reminded_at" in keys else None
        raw_reply_prompt = row["reply_prompt"] if "reply_prompt" in keys else ""
        return DecisionRecord(
            id=int(row["id"]),
            dedupe_key=str(row["dedupe_key"]),
            terminal_key=str(row["terminal_key"]),
            group_key=row["group_key"],
            category=str(row["category"]),
            summary=str(row["summary"]),
            recommendation=str(row["recommendation"]),
            detail_json=str(row["detail_json"]),
            status=row["status"],
            resolution_note=str(row["resolution_note"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            resolved_at=row["resolved_at"],
            terminal_turn=int(raw_turn) if raw_turn is not None else None,
            terminal_status=str(raw_status or ""),
            reminders_sent=reminders_tuple,
            last_reminded_at=last_reminded_at,
            reply_prompt=str(raw_reply_prompt or ""),
        )

    def upsert_decision(
        self,
        *,
        dedupe_key: str,
        terminal_key: str,
        group_key: str | None,
        summary: str,
        recommendation: str = "",
        reply_prompt: str = "",
        category: str = "general",
        detail: dict[str, Any] | None = None,
        terminal_turn: int | None = None,
        terminal_status: str = "",
        reopen: bool = False,
    ) -> DecisionRecord:
        now = utc_now_iso()
        detail_json = json.dumps(to_jsonable(detail or {}), separators=(",", ":"))
        if reopen:
            conflict_sql = """
                ON CONFLICT(dedupe_key) DO UPDATE SET
                    terminal_key = excluded.terminal_key,
                    group_key = excluded.group_key,
                    category = excluded.category,
                    summary = excluded.summary,
                    recommendation = excluded.recommendation,
                    reply_prompt = excluded.reply_prompt,
                    detail_json = excluded.detail_json,
                    status = 'open',
                    resolution_note = CASE
                        WHEN decisions.status != 'open' THEN ''
                        ELSE decisions.resolution_note
                    END,
                    resolved_at = NULL,
                    updated_at = excluded.updated_at,
                    terminal_turn = CASE
                        WHEN decisions.status != 'open' THEN excluded.terminal_turn
                        ELSE COALESCE(decisions.terminal_turn, excluded.terminal_turn)
                    END,
                    terminal_status = CASE
                        WHEN decisions.status != 'open' THEN excluded.terminal_status
                        WHEN decisions.terminal_status != '' THEN decisions.terminal_status
                        ELSE excluded.terminal_status
                    END,
                    reminders_sent_json = CASE
                        WHEN decisions.status != 'open' THEN '[]'
                        ELSE decisions.reminders_sent_json
                    END,
                    last_reminded_at = CASE
                        WHEN decisions.status != 'open' THEN NULL
                        ELSE decisions.last_reminded_at
                    END
            """
        else:
            conflict_sql = """
                ON CONFLICT(dedupe_key) DO UPDATE SET
                    terminal_key = excluded.terminal_key,
                    group_key = excluded.group_key,
                    category = excluded.category,
                    summary = excluded.summary,
                    recommendation = excluded.recommendation,
                    reply_prompt = excluded.reply_prompt,
                    detail_json = excluded.detail_json,
                    updated_at = excluded.updated_at,
                    terminal_turn = COALESCE(decisions.terminal_turn, excluded.terminal_turn),
                    terminal_status = CASE
                        WHEN decisions.terminal_status != '' THEN decisions.terminal_status
                        ELSE excluded.terminal_status
                    END
            """

        def _op() -> DecisionRecord:
            self._conn.execute(
                f"""
                INSERT INTO decisions (
                    dedupe_key, terminal_key, group_key, category, summary,
                    recommendation, reply_prompt, detail_json, status, resolution_note,
                    created_at, updated_at, terminal_turn, terminal_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', '', ?, ?, ?, ?)
                {conflict_sql}
                """,
                (
                    dedupe_key,
                    terminal_key,
                    group_key,
                    category,
                    summary,
                    recommendation,
                    reply_prompt,
                    detail_json,
                    now,
                    now,
                    terminal_turn,
                    terminal_status,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM decisions WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone()
            assert row is not None
            return self._row_to_decision(row)

        return self._write(_op)

    def dismiss_superseded_decisions(
        self,
        terminal_key: str,
        *,
        keep_dedupe_key: str | None = None,
        note: str = "superseded by newer escalation",
    ) -> int:
        """Dismiss any older open decisions on terminal_key (except keep_dedupe_key)."""
        if not terminal_key:
            return 0
        now = utc_now_iso()

        def _op() -> int:
            if keep_dedupe_key:
                cur = self._conn.execute(
                    "UPDATE decisions SET status = 'dismissed', resolution_note = ?, "
                    "resolved_at = ?, updated_at = ? "
                    "WHERE terminal_key = ? AND status = 'open' AND dedupe_key != ?",
                    (note, now, now, terminal_key, keep_dedupe_key),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE decisions SET status = 'dismissed', resolution_note = ?, "
                    "resolved_at = ?, updated_at = ? "
                    "WHERE terminal_key = ? AND status = 'open'",
                    (note, now, now, terminal_key),
                )
            return cur.rowcount

        return self._write(_op)

    def list_decisions(self, *, status: str | None = None) -> list[DecisionRecord]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM decisions WHERE status = ? ORDER BY updated_at DESC, id DESC",
                (status,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM decisions ORDER BY updated_at DESC, id DESC"
            ).fetchall()
        return [self._row_to_decision(row) for row in rows]

    def update_decision_status(
        self,
        decision_id: int,
        action: str,
        *,
        note: str = "",
    ) -> DecisionRecord:
        now = utc_now_iso()

        def _op() -> DecisionRecord:
            row = self._conn.execute(
                "SELECT * FROM decisions WHERE id = ?", (decision_id,)
            ).fetchone()
            if row is None:
                raise CommanderError("DECISION_NOT_FOUND", f"decision {decision_id} not found")
            next_status = transition_decision(row["status"], action)
            resolved_at = now if next_status in ("resolved", "dismissed") else None
            if action == "reopen":
                tkey = str(row["terminal_key"] or "")
                term = self.get_terminal(tkey) if tkey else None
                terminal_turn = term.get("last_turn") if term else None
                terminal_status = str(term.get("last_status") or "") if term else ""
                self._conn.execute(
                    "UPDATE decisions SET status = ?, resolution_note = ?, updated_at = ?, "
                    "resolved_at = ?, terminal_turn = ?, terminal_status = ?, "
                    "reminders_sent_json = '[]', last_reminded_at = NULL WHERE id = ?",
                    (
                        next_status,
                        note,
                        now,
                        resolved_at,
                        terminal_turn,
                        terminal_status,
                        decision_id,
                    ),
                )
            else:
                self._conn.execute(
                    "UPDATE decisions SET status = ?, resolution_note = ?, updated_at = ?, "
                    "resolved_at = ? WHERE id = ?",
                    (next_status, note, now, resolved_at, decision_id),
                )
            updated = self._conn.execute(
                "SELECT * FROM decisions WHERE id = ?", (decision_id,)
            ).fetchone()
            assert updated is not None
            return self._row_to_decision(updated)

        return self._write(_op)

    def record_decision_reminder(
        self,
        decision_id: int,
        milestones: Sequence[int],
        *,
        reminded_at: str | None = None,
    ) -> None:
        ts = reminded_at or utc_now_iso()

        def _op() -> None:
            row = self._conn.execute(
                "SELECT reminders_sent_json FROM decisions WHERE id = ?",
                (decision_id,),
            ).fetchone()
            if row is None:
                return
            existing: set[int] = set()
            try:
                parsed = json.loads(row["reminders_sent_json"] or "[]")
                if isinstance(parsed, list):
                    existing.update(int(x) for x in parsed if isinstance(x, int))
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
            existing.update(int(m) for m in milestones if int(m) > 0)
            self._conn.execute(
                "UPDATE decisions SET reminders_sent_json = ?, last_reminded_at = ? WHERE id = ?",
                (json.dumps(sorted(existing), separators=(",", ":")), ts, decision_id),
            )

        self._write(_op)

    # --- operator_commands ---

    @staticmethod
    def _row_to_command(row: sqlite3.Row) -> OperatorCommand:
        return OperatorCommand(
            id=int(row["id"]),
            actor=str(row["actor"]),
            terminal_key=str(row["terminal_key"]),
            expected_group=row["expected_group"],
            action=str(row["action"]),
            payload_json=str(row["payload_json"]),
            status=str(row["status"]),
            error=str(row["error"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            processed_at=row["processed_at"],
        )

    def enqueue_command(
        self,
        *,
        actor: str,
        terminal_key: str,
        action: str,
        payload: dict[str, Any] | None = None,
        expected_group: str | None = None,
    ) -> OperatorCommand:
        now = utc_now_iso()
        payload_json = json.dumps(to_jsonable(payload or {}), separators=(",", ":"))

        def _op() -> OperatorCommand:
            cur = self._conn.execute(
                """
                INSERT INTO operator_commands (
                    actor, terminal_key, expected_group, action, payload_json,
                    status, error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', '', ?, ?)
                """,
                (actor, terminal_key, expected_group, action, payload_json, now, now),
            )
            row = self._conn.execute(
                "SELECT * FROM operator_commands WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            return self._row_to_command(row)

        return self._write(_op)

    def list_commands(self, *, status: str | None = None, limit: int = 50) -> list[OperatorCommand]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM operator_commands WHERE status = ? "
                "ORDER BY created_at ASC, id ASC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM operator_commands ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_command(row) for row in rows]

    def mark_command(self, command_id: int, status: str, *, error: str = "") -> OperatorCommand:
        now = utc_now_iso()
        processed_at = now if status in ("done", "failed", "cancelled") else None

        def _op() -> OperatorCommand:
            self._conn.execute(
                "UPDATE operator_commands SET status = ?, error = ?, updated_at = ?, "
                "processed_at = ? WHERE id = ?",
                (status, error, now, processed_at, command_id),
            )
            row = self._conn.execute(
                "SELECT * FROM operator_commands WHERE id = ?", (command_id,)
            ).fetchone()
            if row is None:
                raise CommanderError("COMMAND_NOT_FOUND", f"command {command_id} not found")
            return self._row_to_command(row)

        return self._write(_op)

    # --- watcher_state ---

    def get_watcher_item(self, plugin_id: str, item_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM watcher_state WHERE plugin_id = ? AND item_key = ?",
            (plugin_id, item_key),
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["state"] = json.loads(data["state_json"]) if data["state_json"] else {}
        return data

    def upsert_watcher_item(
        self,
        plugin_id: str,
        item_key: str,
        *,
        state: dict[str, Any] | None = None,
        attempts: int = 0,
        last_sig: str = "",
        cooldown_until: str | None = None,
    ) -> None:
        now = utc_now_iso()
        state_json = json.dumps(to_jsonable(state or {}), separators=(",", ":"))

        def _op() -> None:
            self._conn.execute(
                """
                INSERT INTO watcher_state (
                    plugin_id, item_key, state_json, attempts, last_sig,
                    cooldown_until, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(plugin_id, item_key) DO UPDATE SET
                    state_json = excluded.state_json,
                    attempts = excluded.attempts,
                    last_sig = excluded.last_sig,
                    cooldown_until = excluded.cooldown_until,
                    updated_at = excluded.updated_at
                """,
                (plugin_id, item_key, state_json, attempts, last_sig, cooldown_until, now),
            )

        self._write(_op)

    def list_watcher_items(self, plugin_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM watcher_state WHERE plugin_id = ? ORDER BY updated_at DESC",
            (plugin_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["state"] = json.loads(item["state_json"]) if item["state_json"] else {}
            out.append(item)
        return out

    # --- audit_log ---

    def append_audit(
        self,
        *,
        actor: str,
        action: str,
        outcome: str,
        terminal_key: str | None = None,
        group_key: str | None = None,
        rule_id: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        if self.readonly:
            return
        now = utc_now_iso()
        detail_json = json.dumps(to_jsonable(detail or {}), separators=(",", ":"))

        def _op() -> None:
            self._conn.execute(
                """
                INSERT INTO audit_log (
                    ts, actor, terminal_key, group_key, action, outcome, rule_id, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    actor,
                    terminal_key,
                    group_key,
                    action,
                    outcome,
                    rule_id,
                    detail_json,
                ),
            )

        self._write(_op)

    def list_audit(self, *, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["detail"] = json.loads(item["detail_json"]) if item["detail_json"] else {}
            out.append(item)
        return out

    # --- push_subscriptions ---

    def upsert_push_subscription(
        self,
        endpoint: str,
        p256dh: str,
        auth: str,
        *,
        actor: str = "web",
        user_agent: str = "",
    ) -> dict[str, Any]:
        now = utc_now_iso()

        def _op() -> dict[str, Any]:
            self._conn.execute(
                """
                INSERT INTO push_subscriptions (
                    endpoint, p256dh, auth, actor, user_agent, created_at, updated_at, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '')
                ON CONFLICT(endpoint) DO UPDATE SET
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    actor = excluded.actor,
                    user_agent = excluded.user_agent,
                    updated_at = excluded.updated_at,
                    last_error = ''
                """,
                (endpoint, p256dh, auth, actor, user_agent, now, now),
            )
            row = self._conn.execute(
                "SELECT * FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            ).fetchone()
            assert row is not None
            return dict(row)

        return self._write(_op)

    def delete_push_subscription(self, endpoint: str) -> bool:
        def _op() -> bool:
            cur = self._conn.execute(
                "DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            )
            return cur.rowcount > 0

        return self._write(_op)

    def list_push_subscriptions(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM push_subscriptions ORDER BY id ASC").fetchall()
        return [dict(row) for row in rows]

    def mark_push_error(self, endpoint: str, error: str) -> None:
        now = utc_now_iso()

        def _op() -> None:
            self._conn.execute(
                "UPDATE push_subscriptions SET last_error = ?, updated_at = ? WHERE endpoint = ?",
                (error[:400], now, endpoint),
            )

        self._write(_op)
