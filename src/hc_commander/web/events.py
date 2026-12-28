"""Realtime event hub backing SSE streams for hcc-web."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from hc_commander.store.db import open_db
from hc_commander.transport.hc_client import HcClient

__all__ = ["WebEventHub"]

# What the pages show. Bookkeeping such as the daemon heartbeat and last_seen_at is left out,
# because it changes on every daemon tick and would redraw every open page.
_VISIBLE_STATE_QUERIES = (
    "SELECT key, value FROM meta WHERE key != 'daemon_heartbeat_at' ORDER BY key",
    "SELECT terminal_key, paused, pause_reason, breaker_tripped, consecutive_auto, triage_json,"
    " wait_state_json, wait_since"
    " FROM terminal_state ORDER BY terminal_key",
    "SELECT id, status, summary, recommendation, reply_prompt, detail_json, resolution_note"
    " FROM decisions ORDER BY id",
    "SELECT id, status, error FROM operator_commands ORDER BY id DESC LIMIT 200",
    "SELECT max(id) FROM audit_log",
)

# Terminal events that change nothing the pages show.
_QUIET_HC_EVENTS = frozenset({"heartbeat", "foreground", "title", "doc", "size"})
_TERMINAL_FIELDS = ("address", "name", "state", "reported", "turn", "labels", "cwd")
_HC_EVENT_TIMEOUT = 15.0


def _stat_signature(state_dir: Path) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    sigs: list[tuple[int, int] | None] = []
    for name in ("state.db", "state.db-wal"):
        path = state_dir / name
        try:
            st = os.stat(path)
            sigs.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sigs.append(None)
    return sigs[0], sigs[1]


def _visible_state_signature(state_dir: Path) -> str | None:
    """Hash the state.db content that pages render; None when it cannot be read."""
    db_path = state_dir / "state.db"
    if not db_path.exists():
        return None
    digest = hashlib.sha256()
    try:
        conn = open_db(db_path, readonly=True, busy_timeout_ms=2000)
        try:
            conn.row_factory = None
            for query in _VISIBLE_STATE_QUERIES:
                for row in conn.execute(query):
                    digest.update(repr(row).encode("utf-8"))
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return digest.hexdigest()


def _agent_state(raw: Mapping[str, Any]) -> str | None:
    status = raw.get("status")
    return status.get("state") if isinstance(status, Mapping) else None


def _terminals_signature(terminals: Iterable[Mapping[str, Any]]) -> str:
    rows = [
        [_agent_state(term), *(term.get(name) for name in _TERMINAL_FIELDS)] for term in terminals
    ]
    return json.dumps(rows, sort_keys=True)


def _is_visible_event(event: Mapping[str, Any], agent_states: dict[str, str | None]) -> bool:
    """Tell whether an hc event changes the pages, tracking each terminal's agent state.

    Busy agents send `status` events for every new job title; only a new state is shown.
    """
    if event.get("type") in _QUIET_HC_EVENTS:
        return False
    if event.get("type") != "status":
        return True
    address = str(event.get("terminal"))
    data = event.get("data")
    state = _agent_state(data) if isinstance(data, Mapping) else None
    changed = address not in agent_states or agent_states[address] != state
    agent_states[address] = state
    return changed


class WebEventHub:
    """Thread-safe change broadcaster watching state.db WAL and herdr-core events."""

    def __init__(
        self,
        state_dir: Path,
        *,
        session: str | None = None,
        socket_path: str | None = None,
        idle_poll_interval: float = 1.0,
        fast_poll_interval: float = 0.15,
        fast_poll_window: float = 10.0,
    ) -> None:
        self.state_dir = state_dir
        self.session = session
        self.socket_path = socket_path
        self._idle_poll_interval = idle_poll_interval
        self._fast_poll_interval = fast_poll_interval
        self._fast_poll_window = fast_poll_window
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._seq = 0
        self._last_reason = "init"
        self._started = False
        self._stop = threading.Event()
        self._db_wake = threading.Event()
        self._fast_poll_until = 0.0
        self._threads: list[threading.Thread] = []

    @property
    def current_seq(self) -> int:
        with self._lock:
            return self._seq

    def notify(self, reason: str) -> int:
        if reason == "command":
            with self._lock:
                self._fast_poll_until = max(
                    self._fast_poll_until,
                    time.monotonic() + self._fast_poll_window,
                )
            self._db_wake.set()
        with self._lock:
            self._seq += 1
            self._last_reason = reason
            self._cond.notify_all()
            return self._seq

    def ensure_started(self) -> None:
        with self._lock:
            if self._started or self._stop.is_set():
                return
            self._started = True
            t_db = threading.Thread(target=self._db_watcher, name="hcc-web-db-watch", daemon=True)
            t_hc = threading.Thread(target=self._hc_watcher, name="hcc-web-hc-watch", daemon=True)
            self._threads.extend([t_db, t_hc])
            t_db.start()
            t_hc.start()

    def wait_for_change(self, last_seq: int, timeout: float = 15.0) -> tuple[int, str, bool]:
        with self._cond:
            if self._seq == last_seq and not self._stop.is_set():
                self._cond.wait(timeout=timeout)
            return self._seq, self._last_reason, self._seq != last_seq

    def stop(self) -> None:
        self._stop.set()
        self._db_wake.set()
        with self._cond:
            self._cond.notify_all()

    def _db_watcher(self) -> None:
        last_stat = _stat_signature(self.state_dir)
        last_sig = _visible_state_signature(self.state_dir)
        while not self._stop.is_set():
            with self._lock:
                fast_until = self._fast_poll_until
            wait_s = (
                self._fast_poll_interval
                if time.monotonic() < fast_until
                else self._idle_poll_interval
            )
            self._db_wake.wait(wait_s)
            self._db_wake.clear()
            if self._stop.is_set():
                break
            cur_stat = _stat_signature(self.state_dir)
            if cur_stat == last_stat:
                continue
            cur_sig = _visible_state_signature(self.state_dir)
            if cur_sig is None:
                continue  # Unreadable right now; keep last_stat so the next pass retries.
            last_stat = cur_stat
            if cur_sig != last_sig:
                last_sig = cur_sig
                self.notify("state")

    def _hc_watcher(self) -> None:
        backoff = 0.5
        last_terminals: str | None = None
        while not self._stop.is_set():
            try:
                with HcClient(
                    session=self.session,
                    socket_path=self.socket_path,
                    timeout=5.0,
                ) as sub:
                    snapshot, events = sub.subscribe_events(event_timeout=_HC_EVENT_TIMEOUT)
                    backoff = 0.5
                    # Events between two subscriptions are lost, so compare the snapshots.
                    terminals = snapshot.get("terminals") or []
                    agent_states = {str(t.get("address")): _agent_state(t) for t in terminals}
                    current = _terminals_signature(terminals)
                    if last_terminals is not None and current != last_terminals:
                        self.notify("hc")
                    last_terminals = current
                    for ev in events:
                        if self._stop.is_set():
                            return
                        if _is_visible_event(ev, agent_states):
                            last_terminals = ""
                            self.notify("hc")
            except TimeoutError:
                continue  # A quiet period; subscribe again to refresh the snapshot.
            except Exception:
                if self._stop.is_set():
                    return
                self._stop.wait(backoff)
                backoff = min(backoff * 2.0, 10.0)
