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
