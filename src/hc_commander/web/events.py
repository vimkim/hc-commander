"""Realtime event hub backing SSE streams for hcc-web."""

from __future__ import annotations

import os
import threading
from pathlib import Path

from hc_commander.transport.hc_client import HcClient

__all__ = ["WebEventHub"]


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


class WebEventHub:
    """Thread-safe change broadcaster watching state.db WAL and herdr-core events."""

    def __init__(
        self,
        state_dir: Path,
        *,
        session: str | None = None,
        socket_path: str | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.session = session
        self.socket_path = socket_path
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._seq = 0
        self._last_reason = "init"
        self._started = False
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    @property
    def current_seq(self) -> int:
        with self._lock:
            return self._seq

    def notify(self, reason: str) -> int:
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
        with self._cond:
            self._cond.notify_all()

    def _db_watcher(self) -> None:
        last_sig = _stat_signature(self.state_dir)
        while not self._stop.wait(1.0):
            cur_sig = _stat_signature(self.state_dir)
            if cur_sig != last_sig:
                last_sig = cur_sig
                self.notify("state")

    def _hc_watcher(self) -> None:
        backoff = 0.5
        while not self._stop.is_set():
            try:
                with HcClient(
                    session=self.session,
                    socket_path=self.socket_path,
                    timeout=5.0,
                ) as sub:
                    _, events = sub.subscribe_events(docs=["hcc.*"], event_timeout=1.5)
                    backoff = 0.5
                    for ev in events:
                        if self._stop.is_set():
                            return
                        if ev.get("type") != "heartbeat":
                            self.notify("hc")
            except Exception:
                if self._stop.is_set():
                    return
                self._stop.wait(backoff)
                backoff = min(backoff * 2.0, 10.0)
