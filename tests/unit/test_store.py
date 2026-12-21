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
