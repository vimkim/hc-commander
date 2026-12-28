"""SQLite WAL connection and schema migrations for hc-commander."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import quote

__all__ = [
    "DEFAULT_BUSY_TIMEOUT_MS",
    "READONLY_BUSY_TIMEOUT_MS",
    "SCHEMA_VERSION_SQL",
    "open_db",
]

DEFAULT_BUSY_TIMEOUT_MS = 30_000
READONLY_BUSY_TIMEOUT_MS = 10_000
SCHEMA_VERSION_SQL = 5

_MIGRATION_V1 = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cursors (
    scope TEXT PRIMARY KEY,
    committed_json TEXT,
    pending_json TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS terminal_state (
    terminal_key TEXT PRIMARY KEY,
    group_key TEXT,
    role TEXT,
    paused INTEGER NOT NULL DEFAULT 0,
    excluded INTEGER NOT NULL DEFAULT 0,
    pause_reason TEXT NOT NULL DEFAULT '',
    handled_key TEXT,
    triage_json TEXT,
    signals_json TEXT,
    consecutive_auto INTEGER NOT NULL DEFAULT 0,
    breaker_tripped INTEGER NOT NULL DEFAULT 0,
    last_seen_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    terminal_key TEXT NOT NULL,
    group_key TEXT,
    category TEXT NOT NULL DEFAULT 'general',
    summary TEXT NOT NULL,
    recommendation TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open',
    resolution_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_decisions_status ON decisions(status);

CREATE TABLE IF NOT EXISTS operator_commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    terminal_key TEXT NOT NULL,
    expected_group TEXT,
    action TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    processed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_operator_commands_status_created
    ON operator_commands(status, created_at);

CREATE TABLE IF NOT EXISTS watcher_state (
    plugin_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    state_json TEXT NOT NULL DEFAULT '{}',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_sig TEXT NOT NULL DEFAULT '',
    cooldown_until TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (plugin_id, item_key)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    terminal_key TEXT,
    group_key TEXT,
    action TEXT NOT NULL,
    outcome TEXT NOT NULL,
    rule_id TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_log_ts ON audit_log(ts);
"""

_MIGRATION_V2 = """
CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'web',
    user_agent TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_error TEXT NOT NULL DEFAULT ''
);
"""

_MIGRATION_V3 = """
ALTER TABLE terminal_state ADD COLUMN last_turn INTEGER;
ALTER TABLE terminal_state ADD COLUMN last_status TEXT NOT NULL DEFAULT '';
ALTER TABLE terminal_state ADD COLUMN last_user_activity_at TEXT;
ALTER TABLE decisions ADD COLUMN terminal_turn INTEGER;
ALTER TABLE decisions ADD COLUMN terminal_status TEXT NOT NULL DEFAULT '';
"""

_MIGRATION_V4 = """
ALTER TABLE terminal_state ADD COLUMN wait_state_json TEXT;
ALTER TABLE terminal_state ADD COLUMN wait_since TEXT;
ALTER TABLE decisions ADD COLUMN reminders_sent_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE decisions ADD COLUMN last_reminded_at TEXT;
"""

_MIGRATION_V5 = """
ALTER TABLE decisions ADD COLUMN reply_prompt TEXT NOT NULL DEFAULT '';
"""


def _migrate(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version < 1:
        conn.executescript(_MIGRATION_V1)
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    if version < 2:
        conn.executescript(_MIGRATION_V2)
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
    if version < 3:
        conn.executescript(_MIGRATION_V3)
        conn.execute("PRAGMA user_version = 3")
        conn.commit()
    if version < 4:
        conn.executescript(_MIGRATION_V4)
        conn.execute("PRAGMA user_version = 4")
        conn.commit()
    if version < 5:
        conn.executescript(_MIGRATION_V5)
        conn.execute("PRAGMA user_version = 5")
        conn.commit()


def open_db(
    path: Path,
    *,
    readonly: bool = False,
    busy_timeout_ms: int | None = None,
) -> sqlite3.Connection:
    """Open the SQLite WAL database and run idempotent migrations when writable."""
    if readonly:
        timeout_ms = (
            READONLY_BUSY_TIMEOUT_MS if busy_timeout_ms is None else max(0, int(busy_timeout_ms))
        )
        uri = f"file:{quote(str(path))}?mode=ro"
        conn = sqlite3.connect(
            uri,
            uri=True,
            timeout=timeout_ms / 1000.0,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
            conn.execute("PRAGMA query_only = ON")
            return conn
        except Exception:
            conn.close()
            raise

    timeout_ms = (
        DEFAULT_BUSY_TIMEOUT_MS if busy_timeout_ms is None else max(0, int(busy_timeout_ms))
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        timeout=timeout_ms / 1000.0,
        isolation_level=None,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
        mode_row = conn.execute("PRAGMA journal_mode").fetchone()
        current_mode = str(mode_row[0]).lower() if mode_row is not None else ""
        if current_mode != "wal":
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        _migrate(conn)
        return conn
    except Exception:
        conn.close()
        raise
