"""Unit tests for the unified SQLite WAL state repository."""

from __future__ import annotations

from pathlib import Path

from hc_commander.store.repo import StateRepo


def test_store_roundtrip_and_readonly_access(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with StateRepo(db_path) as repo:
        repo.set_meta("daemon_pid", "1234")
        assert repo.get_meta("daemon_pid") == "1234"

        # Two-phase cursor: staging does not overwrite committed until commit_cursor.
        repo.commit_cursor("default", {"c:t1": {"turn": 0}})
        repo.stage_cursor("default", {"c:t1": {"turn": 2}})
        committed, pending = repo.get_cursor("default")
        assert committed == {"c:t1": {"turn": 0}}
        assert pending == {"c:t1": {"turn": 2}}
        repo.commit_cursor("default")
        committed2, pending2 = repo.get_cursor("default")
        assert committed2 == {"c:t1": {"turn": 2}}
        assert pending2 is None

        # Decisions lifecycle.
        dec = repo.upsert_decision(
            dedupe_key="d1",
            terminal_key="c:t1",
            group_key="grp",
            summary="Need confirmation",
            recommendation="Approve",
        )
        assert dec.status == "open"
        resolved = repo.update_decision_status(dec.id, "resolve", note="approved")
        assert resolved.status == "resolved"
        assert resolved.resolved_at is not None
        reopened = repo.update_decision_status(dec.id, "reopen")
        assert reopened.status == "open"

        # Operator command queue.
        cmd = repo.enqueue_command(
            actor="ext-flow",
            terminal_key="c:t1",
            action="send",
            payload={"text": "ping"},
            expected_group="grp",
        )
        assert len(repo.list_commands(status="pending")) == 1
        done = repo.mark_command(cmd.id, "done")
        assert done.status == "done"

        # Watcher state and audit.
        repo.upsert_watcher_item("plug", "item-1", state={"ok": True}, attempts=2, last_sig="abc")
        w = repo.get_watcher_item("plug", "item-1")
        assert w is not None and w["attempts"] == 2 and w["state"] == {"ok": True}
        repo.append_audit(actor="user", action="spawn", outcome="ok", terminal_key="c:t1")
        assert len(repo.list_audit()) == 1

    # Read-only open works cleanly against WAL DB.
    with StateRepo(db_path, readonly=True) as ro:
        assert ro.get_meta("daemon_pid") == "1234"
        assert len(ro.list_decisions(status="open")) == 1


def test_store_v3_terminal_turn_and_reopen_pinning(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with StateRepo(db_path) as repo:
        repo.upsert_terminal(
            "c:t1",
            group_key="grp",
            last_turn=3,
            last_status="done",
            last_user_activity_at="2026-12-21T10:00:00+00:00",
        )
        trow = repo.get_terminal("c:t1")
        assert trow is not None
        assert trow["last_turn"] == 3
        assert trow["last_status"] == "done"
        assert trow["last_user_activity_at"] == "2026-12-21T10:00:00+00:00"

        # Conflict keeps original terminal_turn and terminal_status.
        dec = repo.upsert_decision(
            dedupe_key="d-pin",
            terminal_key="c:t1",
            group_key="grp",
            summary="Need answer",
            terminal_turn=3,
            terminal_status="done",
        )
        assert dec.terminal_turn == 3
        assert dec.terminal_status == "done"

        dec_again = repo.upsert_decision(
            dedupe_key="d-pin",
            terminal_key="c:t1",
            group_key="grp",
            summary="Need answer updated",
            terminal_turn=99,
            terminal_status="working",
        )
        assert dec_again.terminal_turn == 3
        assert dec_again.terminal_status == "done"

        # Advance terminal state, resolve, then reopen: reopen pins to current turn/status.
        repo.upsert_terminal("c:t1", last_turn=5, last_status="idle")
        repo.update_decision_status(dec.id, "resolve", note="auto-resolved")
        reopened = repo.update_decision_status(dec.id, "reopen", note="reopened")
        assert reopened.status == "open"
        assert reopened.terminal_turn == 5
        assert reopened.terminal_status == "idle"


def test_store_upsert_decision_reopen_flag(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with StateRepo(db_path) as repo:
        dec = repo.upsert_decision(
            dedupe_key="guard:rule1:c:t1",
            terminal_key="c:t1",
            group_key="grp",
            summary="Blocked once",
            terminal_turn=1,
            terminal_status="done",
            reopen=True,
        )
        repo.update_decision_status(dec.id, "resolve", note="auto-resolved")

        # Default reopen=False leaves resolved row resolved (e.g. repeating watcher).
        kept = repo.upsert_decision(
            dedupe_key="guard:rule1:c:t1",
            terminal_key="c:t1",
            group_key="grp",
            summary="Blocked again",
            terminal_turn=2,
            terminal_status="idle",
        )
        assert kept.status == "resolved"

        # Active escalation reopen=True reopens row and updates snapshot.
        reopened = repo.upsert_decision(
            dedupe_key="guard:rule1:c:t1",
            terminal_key="c:t1",
            group_key="grp",
            summary="Blocked again",
            terminal_turn=2,
            terminal_status="idle",
            reopen=True,
        )
        assert reopened.id == dec.id
        assert reopened.status == "open"
        assert reopened.resolution_note == ""
        assert reopened.resolved_at is None
        assert reopened.terminal_turn == 2
        assert reopened.terminal_status == "idle"

        # Already-open row preserves its original terminal_turn and terminal_status.
        still_open = repo.upsert_decision(
            dedupe_key="guard:rule1:c:t1",
            terminal_key="c:t1",
            group_key="grp",
            summary="Blocked still",
            terminal_turn=9,
            terminal_status="working",
            reopen=True,
        )
        assert still_open.terminal_turn == 2
        assert still_open.terminal_status == "idle"


def test_store_v4_wait_state_and_decision_reminders(tmp_path: Path) -> None:
    import json

    db_path = tmp_path / "state.db"
    with StateRepo(db_path) as repo:
        repo.upsert_terminal(
            "c:t1",
            group_key="grp",
            wait_state={"kind": "ci", "label": "CI #3", "signature": "ci:run1"},
        )
        trow = repo.get_terminal("c:t1")
        assert trow is not None
        assert trow["wait_since"]
        first_since = trow["wait_since"]

        # Unrelated update without wait_state preserves wait_state_json and wait_since.
        repo.upsert_terminal("c:t1", last_turn=2)
        trow2 = repo.get_terminal("c:t1")
        assert trow2 is not None
        assert trow2["wait_since"] == first_since
        assert json.loads(trow2["wait_state_json"])["signature"] == "ci:run1"

        # Updating with same identity preserves wait_since; changing signature resets wait_since.
        repo.upsert_terminal(
            "c:t1",
            wait_state={"kind": "ci", "label": "CI #2", "signature": "ci:run1"},
        )
        assert repo.get_terminal("c:t1")["wait_since"] == first_since

        # Explicit None clears wait_state.
        repo.upsert_terminal("c:t1", wait_state=None)
        cleared = repo.get_terminal("c:t1")
        assert cleared is not None
        assert cleared["wait_state_json"] is None
        assert cleared["wait_since"] is None

        # Reminders tracking and reset on reopen.
        dec = repo.upsert_decision(
            dedupe_key="d-rem",
            terminal_key="c:t1",
            group_key="grp",
            summary="Confirm",
        )
        assert dec.reminders_sent == ()
        repo.record_decision_reminder(dec.id, [30, 60], reminded_at="2026-12-22T05:00:00+00:00")
        updated = repo.list_decisions(status="open")[0]
        assert updated.reminders_sent == (30, 60)
        assert updated.last_reminded_at == "2026-12-22T05:00:00+00:00"

        repo.update_decision_status(dec.id, "resolve", note="done")
        reopened = repo.update_decision_status(dec.id, "reopen", note="again")
        assert reopened.reminders_sent == ()
        assert reopened.last_reminded_at is None


def test_store_v5_decision_reply_prompt_migration_and_upsert(tmp_path: Path) -> None:
    import sqlite3

    from hc_commander.store.db import _MIGRATION_V1, _MIGRATION_V2, _MIGRATION_V3, _MIGRATION_V4

    db_path = tmp_path / "v4.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(_MIGRATION_V1)
    conn.executescript(_MIGRATION_V2)
    conn.executescript(_MIGRATION_V3)
    conn.executescript(_MIGRATION_V4)
    conn.execute("PRAGMA user_version = 4")
    conn.execute(
        """
        INSERT INTO decisions (
            dedupe_key, terminal_key, group_key, category, summary,
            recommendation, detail_json, status, resolution_note, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, '{}', 'open', '', ?, ?)
        """,
        (
            "legacy-1",
            "c:t1",
            "grp",
            "general",
            "Legacy summary",
            "Review plan.md manually",
            "2026-12-22T00:00:00+00:00",
            "2026-12-22T00:00:00+00:00",
        ),
    )
    conn.commit()
    conn.close()

    with StateRepo(db_path) as repo:
        decs = repo.list_decisions(status="open")
        assert len(decs) == 1
        assert decs[0].recommendation == "Review plan.md manually"
        assert decs[0].reply_prompt == ""

        d_new = repo.upsert_decision(
            dedupe_key="v5-1",
            terminal_key="c:t1",
            group_key="grp",
            summary="Approve step",
            recommendation="Check diff then reply",
            reply_prompt="Approved, proceed.",
        )
        assert d_new.recommendation == "Check diff then reply"
        assert d_new.reply_prompt == "Approved, proceed."

        d_updated = repo.upsert_decision(
            dedupe_key="v5-1",
            terminal_key="c:t1",
            group_key="grp",
            summary="Approve step",
            recommendation="Manual check only",
            reply_prompt="",
        )
        assert d_updated.recommendation == "Manual check only"
        assert d_updated.reply_prompt == ""

        d_default = repo.upsert_decision(
            dedupe_key="v5-2",
            terminal_key="c:t1",
            group_key="grp",
            summary="Human only",
            recommendation="Inspect logs",
        )
        assert d_default.reply_prompt == ""


def test_store_pragmas_and_readonly_query_only(tmp_path: Path) -> None:
    from hc_commander.store.db import DEFAULT_BUSY_TIMEOUT_MS, READONLY_BUSY_TIMEOUT_MS

    db_path = tmp_path / "pragmas.db"
    with StateRepo(db_path) as repo:
        assert str(repo._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert int(repo._conn.execute("PRAGMA synchronous").fetchone()[0]) == 1
        assert (
            int(repo._conn.execute("PRAGMA busy_timeout").fetchone()[0]) == DEFAULT_BUSY_TIMEOUT_MS
        )
        assert int(repo._conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1

    with StateRepo(db_path, readonly=True) as ro:
        assert int(ro._conn.execute("PRAGMA query_only").fetchone()[0]) == 1
        assert (
            int(ro._conn.execute("PRAGMA busy_timeout").fetchone()[0]) == READONLY_BUSY_TIMEOUT_MS
        )


def test_store_write_retries_transient_lock_and_rolls_back_on_exhaustion(tmp_path: Path) -> None:
    import sqlite3
    import threading
    import time

    import pytest

    db_path = tmp_path / "lock_retry.db"
    with StateRepo(db_path, busy_timeout_ms=30) as repo:
        repo.set_meta("init", "1")

        def _hold_lock(duration_s: float) -> threading.Event:
            acquired = threading.Event()

            def _locker() -> None:
                raw = sqlite3.connect(str(db_path), timeout=0.05, isolation_level=None)
                try:
                    raw.execute("BEGIN IMMEDIATE")
                    acquired.set()
                    time.sleep(duration_s)
                    raw.execute("COMMIT")
                finally:
                    raw.close()

            t = threading.Thread(target=_locker, daemon=True)
            t.start()
            assert acquired.wait(timeout=2.0)
            return acquired

        _hold_lock(0.12)
        repo.set_meta("retry_key", "ok")
        assert repo.get_meta("retry_key") == "ok"
        assert repo._conn.in_transaction is False

        _hold_lock(0.12)
        repo.upsert_terminal("c:t1", group_key="grp", last_turn=1, last_status="done")
        trow = repo.get_terminal("c:t1")
        assert trow is not None and trow["group_key"] == "grp"
        assert repo._conn.in_transaction is False

        # Hold lock longer than busy_timeout + all retries so _write raises cleanly.
        raw_hold = sqlite3.connect(str(db_path), timeout=0.05, isolation_level=None)
        try:
            raw_hold.execute("BEGIN IMMEDIATE")
            with pytest.raises(sqlite3.OperationalError):
                repo.set_meta("fail_key", "nope")
            assert repo._conn.in_transaction is False
        finally:
            if raw_hold.in_transaction:
                raw_hold.execute("ROLLBACK")
            raw_hold.close()

        # Subsequent write succeeds once the external lock is released.
        repo.set_meta("after_fail", "recovered")
        assert repo.get_meta("after_fail") == "recovered"
        assert repo._conn.in_transaction is False
