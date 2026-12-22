"""Unix socket JSON-RPC 2.0 client for herdr-core (hc)."""

from __future__ import annotations

import base64
import json
import os
import socket
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from hc_commander.domain.models import (
    EXIT_DOMAIN,
    EXIT_TEMPFAIL,
    AgentStatus,
    CommanderError,
    FirstMessageInfo,
    ForegroundInfo,
    Target,
)

__all__ = [
    "resolve_socket_path",
    "parse_target",
    "HcClient",
]

_TRANSIENT_KINDS = {"unavailable", "cancelled"}
_KIND_TO_CODE = {
    "not_found": "HC_NOT_FOUND",
    "needs_target": "HC_NEEDS_TARGET",
    "blocked": "HC_BLOCKED",
    "status_mismatch": "HC_STATUS_MISMATCH",
    "finished": "HC_FINISHED",
    "conflict": "HC_CONFLICT",
    "name_taken": "HC_NAME_TAKEN",
    "invalid_params": "HC_INVALID_PARAMS",
    "invalid_template": "HC_INVALID_TEMPLATE",
    "spawn_failed": "HC_SPAWN_FAILED",
    "machine_unknown": "HC_MACHINE_UNKNOWN",
    "unsupported_generation": "HC_UNSUPPORTED_GENERATION",
    "unavailable": "HC_UNAVAILABLE",
    "cancelled": "HC_CANCELLED",
}


def resolve_socket_path(
    *,
    session: str | None = None,
    socket_path: str | None = None,
) -> Path:
    """Resolve the herdr-core Unix socket path from explicit args and env."""
    if socket_path:
        return Path(socket_path).expanduser()
    env_sock = os.environ.get("HC_SOCKET")
    if env_sock:
        return Path(env_sock).expanduser()
    sess = session or os.environ.get("HC_SESSION") or "default"
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return Path(runtime_dir) / "herdr-core" / f"{sess}.sock"
    return Path(f"/tmp/herdr-core-{os.getuid()}") / f"{sess}.sock"


def _parse_status(raw: Any) -> AgentStatus | None:
    if not isinstance(raw, Mapping):
        return None
    state = raw.get("state")
    if not isinstance(state, str) or not state:
        return None
    progress_raw = raw.get("progress")
    progress = int(progress_raw) if isinstance(progress_raw, int) else None
    kind_raw = raw.get("kind")
    return AgentStatus(
        state=state,
        kind=str(kind_raw) if isinstance(kind_raw, str) else None,
        msg=str(raw.get("msg", "") or ""),
        title=str(raw.get("title", "") or ""),
        app=str(raw.get("app", "") or ""),
        progress=progress,
    )


def _parse_foreground(raw: Any) -> ForegroundInfo | None:
    if not isinstance(raw, Mapping):
        return None
    pid = raw.get("pid")
    if not isinstance(pid, int):
        return None
    argv_raw = raw.get("argv")
    argv = tuple(str(x) for x in argv_raw) if isinstance(argv_raw, list) else ()
    return ForegroundInfo(
        pid=pid,
        name=str(raw.get("name", "") or ""),
        argv=argv,
        cwd=str(raw.get("cwd", "") or ""),
    )


def _parse_first_message(raw: Any) -> FirstMessageInfo | None:
    if not isinstance(raw, Mapping):
        return None
    sent = raw.get("sent")
    if not isinstance(sent, bool):
        return None
    started_raw = raw.get("started")
    turn_raw = raw.get("turn")
    reason_raw = raw.get("reason")
    return FirstMessageInfo(
        sent=sent,
        started=started_raw if isinstance(started_raw, bool) else None,
        turn=int(turn_raw) if isinstance(turn_raw, int) else None,
        reason=str(reason_raw) if isinstance(reason_raw, str) else None,
    )


def parse_target(core_id: str, raw: Mapping[str, Any]) -> Target:
    """Parse a herdr-core Terminal JSON object into a domain Target."""
    labels_raw = raw.get("labels")
    labels = (
        {str(k): str(v) for k, v in labels_raw.items()} if isinstance(labels_raw, Mapping) else {}
    )
    name_raw = raw.get("name")
    parent_raw = raw.get("parent")
    status_ms_raw = raw.get("status_ms")
    exit_code_raw = raw.get("exit_code")
    signal_raw = raw.get("signal")
    reason_raw = raw.get("reason")
    finished_ms_raw = raw.get("finished_ms")
    return Target(
        core_id=core_id,
        address=str(raw.get("address", "")),
        name=str(name_raw) if isinstance(name_raw, str) and name_raw else None,
        state=str(raw.get("state", "live")),
        cwd=str(raw.get("cwd", "")),
        labels=labels,
        parent=str(parent_raw) if isinstance(parent_raw, str) and parent_raw else None,
        status=_parse_status(raw.get("status")),
        status_ms=int(status_ms_raw) if isinstance(status_ms_raw, int) else None,
        reported=bool(raw.get("reported", False)),
        turn=int(raw.get("turn", 0) or 0),
        keep=bool(raw.get("keep", False)),
        foreground=_parse_foreground(raw.get("foreground")),
        first_message=_parse_first_message(raw.get("first_message")),
        exit_code=int(exit_code_raw) if isinstance(exit_code_raw, int) else None,
        signal=int(signal_raw) if isinstance(signal_raw, int) else None,
        reason=str(reason_raw) if isinstance(reason_raw, str) else None,
        created_ms=int(raw.get("created_ms", 0) or 0),
        finished_ms=int(finished_ms_raw) if isinstance(finished_ms_raw, int) else None,
        title=str(raw.get("title", "") or ""),
        cols=int(raw.get("cols", 0) or 0),
        rows=int(raw.get("rows", 0) or 0),
    )


def _rpc_error_to_commander(error: Mapping[str, Any]) -> CommanderError:
    data = error.get("data") if isinstance(error.get("data"), Mapping) else {}
    kind = str(data.get("kind", "internal"))
    hint = str(data.get("hint", "") or "")
    message = str(error.get("message", kind))
    code = _KIND_TO_CODE.get(kind, "HC_ERROR")
    transient = kind in _TRANSIENT_KINDS
    return CommanderError(
        code,
        message,
        fix=hint,
        exit_code=EXIT_TEMPFAIL if transient else EXIT_DOMAIN,
        transient=transient,
        details={"kind": kind},
    )


class HcClient:
    """Line-delimited JSON-RPC 2.0 client for a herdr-core Unix socket."""

    def __init__(
        self,
        *,
        session: str | None = None,
        socket_path: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.socket_path = resolve_socket_path(session=session, socket_path=socket_path)
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._rfile: Any = None
        self._next_id = 0
        self.core_id: str = ""
        self.core_name: str = ""
        self.version: str = ""
        self.methods: tuple[str, ...] = ()
        self.features: tuple[str, ...] = ()

    def __enter__(self) -> HcClient:
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def connect(self) -> dict[str, Any]:
        """Connect to the Unix socket and complete the protocol-generation-1 handshake."""
        if self._sock is not None:
            return {"core": {"id": self.core_id, "name": self.core_name}}
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(str(self.socket_path))
        except OSError as exc:
            sock.close()
            raise CommanderError(
                "HC_UNAVAILABLE",
                f"cannot connect to herdr-core socket {self.socket_path}: {exc}",
                fix="Check that herdr-core is running (`hc server status`).",
                exit_code=EXIT_TEMPFAIL,
                transient=True,
            ) from exc
        self._sock = sock
        self._rfile = sock.makefile("rb", buffering=65536)
        result = self.call("hello", {"generation": 1})
        core = result.get("core") or {}
        self.core_id = str(core.get("id", ""))
        self.core_name = str(core.get("name", ""))
        self.version = str(result.get("version", ""))
        self.methods = tuple(str(m) for m in result.get("methods", ()))
        self.features = tuple(str(f) for f in result.get("features", ()))
        return result

    def close(self) -> None:
        if self._rfile is not None:
            try:
                self._rfile.close()
            except OSError:
                pass
            self._rfile = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _ensure_connected(self) -> None:
        if self._sock is None or self._rfile is None:
            self.connect()

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send one JSON-RPC request and return its result dict."""
        self._ensure_connected()
        assert self._sock is not None and self._rfile is not None
        self._next_id += 1
        req_id = self._next_id
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = dict(params)
        raw_req = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        old_timeout = self._sock.gettimeout()
        if timeout is not None:
            self._sock.settimeout(timeout)
        try:
            self._sock.sendall(raw_req)
            while True:
                line = self._rfile.readline()
                if not line:
                    raise CommanderError(
                        "HC_UNAVAILABLE",
                        f"herdr-core closed connection during {method}",
                        exit_code=EXIT_TEMPFAIL,
                        transient=True,
                    )
                msg = json.loads(line.decode("utf-8"))
                if msg.get("id") != req_id:
                    # Skip asynchronous notifications if any arrived before our reply.
                    continue
                if "error" in msg:
                    raise _rpc_error_to_commander(msg["error"])
                result = msg.get("result")
                return result if isinstance(result, dict) else {"value": result}
        except TimeoutError as exc:
            raise CommanderError(
                "HC_TIMEOUT",
                f"timed out waiting for herdr-core RPC {method}",
                exit_code=EXIT_TEMPFAIL,
                transient=True,
            ) from exc
        except OSError as exc:
            raise CommanderError(
                "HC_UNAVAILABLE",
                f"herdr-core socket error during {method}: {exc}",
                exit_code=EXIT_TEMPFAIL,
                transient=True,
            ) from exc
        finally:
            if timeout is not None:
                try:
                    self._sock.settimeout(old_timeout)
                except OSError:
                    pass

    def server_status(self) -> dict[str, Any]:
        return self.call("server.status", {})

    def list_templates(self) -> list[dict[str, Any]]:
        result = self.call("templates.list", {})
        items = result.get("templates", [])
        return [dict(item) for item in items] if isinstance(items, list) else []

    def list_terminals(
        self,
        *,
        all: bool = False,
        labels: Mapping[str, str] | None = None,
    ) -> list[Target]:
        params: dict[str, Any] = {"all": all}
        if labels:
            params["labels"] = dict(labels)
        result = self.call("terminal.list", params)
        items = result.get("terminals", [])
        return [parse_target(self.core_id, item) for item in items if isinstance(item, Mapping)]

    def get_terminal(self, terminal: str) -> Target:
        result = self.call("terminal.get", {"terminal": terminal})
        return parse_target(self.core_id, result)

    def run_terminal(
        self,
        *,
        argv: list[str] | None = None,
        line: str | None = None,
        cwd: str | None = None,
        name: str | None = None,
        labels: Mapping[str, str] | None = None,
        env: Mapping[str, str] | None = None,
        on: str | None = None,
        parent: str | None = None,
        no_parent: bool = False,
        outlive_parent: bool = False,
        no_notify: bool = False,
        keep: bool = False,
        rm: bool = False,
        wait: bool = False,
        timeout: int | None = None,
    ) -> Target:
        params: dict[str, Any] = {
            "no_parent": no_parent,
            "outlive_parent": outlive_parent,
            "no_notify": no_notify,
            "keep": keep,
            "rm": rm,
            "wait": wait,
        }
        if argv is not None:
            params["argv"] = argv
        if line is not None:
            params["line"] = line
        if cwd is not None:
            params["cwd"] = cwd
        if name is not None:
            params["name"] = name
        if labels:
            params["labels"] = dict(labels)
        if env:
            params["env"] = dict(env)
        if on is not None:
            params["on"] = on
        if parent is not None:
            params["parent"] = parent
        if timeout is not None:
            params["timeout"] = timeout
        rpc_timeout = float(timeout) + 15.0 if (wait and timeout) else self.timeout
        result = self.call("terminal.run", params, timeout=rpc_timeout)
        return parse_target(self.core_id, result)

    def send_terminal(
        self,
        terminal: str,
        text: str,
        *,
        if_status: str | None = None,
        force: bool = False,
        wait: bool = False,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "terminal": terminal,
            "text": text,
            "force": force,
            "wait": wait,
        }
        if if_status is not None:
            params["if"] = if_status
        if timeout is not None:
            params["timeout"] = timeout
        rpc_timeout = float(timeout) + 15.0 if (wait and timeout) else self.timeout
        return self.call("terminal.send", params, timeout=rpc_timeout)

    def read_terminal(self, terminal: str, *, lines: int = 0) -> dict[str, Any]:
        return self.call("terminal.read", {"terminal": terminal, "lines": lines})

    def keys_terminal(self, terminal: str, keys: Sequence[str]) -> dict[str, Any]:
        return self.call("terminal.keys", {"terminal": terminal, "keys": list(keys)})

    def wait_terminal(
        self,
        terminal: str | None = None,
        *,
        children: str | None = None,
        output: str | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if terminal is not None:
            params["terminal"] = terminal
        if children is not None:
            params["children"] = children
        if output is not None:
            params["output"] = output
        if timeout is not None:
            params["timeout"] = timeout
        rpc_timeout = float(timeout) + 15.0 if timeout else max(self.timeout, 195.0)
        return self.call("terminal.wait", params, timeout=rpc_timeout)

    def label_terminal(self, terminal: str, labels: Mapping[str, str]) -> dict[str, Any]:
        return self.call("terminal.label", {"terminal": terminal, "labels": dict(labels)})

    def keep_terminal(self, terminal: str, keep: bool) -> dict[str, Any]:
        return self.call("terminal.keep", {"terminal": terminal, "keep": keep})

    def kill_terminal(self, terminal: str) -> Target:
        result = self.call("terminal.kill", {"terminal": terminal})
        return parse_target(self.core_id, result)

    def rm_terminal(self, terminal: str) -> dict[str, Any]:
        return self.call("terminal.rm", {"terminal": terminal})

    def interrupt_terminal(self, terminal: str, *, timeout: int | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"terminal": terminal}
        if timeout is not None:
            params["timeout"] = timeout
        return self.call("terminal.interrupt", params)

    def put_terminal(self, terminal: str, name: str, data: bytes) -> dict[str, Any]:
        if not data or len(data) > 8 * 1024 * 1024:
            raise CommanderError(
                "INVALID_ARGUMENT",
                "terminal.put data must be between 1 byte and 8 MiB",
            )
        encoded = base64.b64encode(data).decode("ascii")
        return self.call(
            "terminal.put",
            {"terminal": terminal, "name": name, "data": encoded},
            timeout=max(self.timeout, 60.0),
        )

    def doc_get(self, name: str, *, on: str | None = None) -> tuple[Any, int]:
        params: dict[str, Any] = {"name": name}
        if on is not None:
            params["on"] = on
        result = self.call("doc.get", params)
        return result.get("value"), int(result.get("version", 0))

    def doc_set(
        self,
        name: str,
        value: Any,
        *,
        version: int,
        on: str | None = None,
    ) -> int:
        params: dict[str, Any] = {"name": name, "value": value, "version": version}
        if on is not None:
            params["on"] = on
        result = self.call("doc.set", params)
        return int(result.get("version", version + 1))

    def doc_cas_update(
        self,
        name: str,
        updater: Callable[[Any], Any],
        *,
        on: str | None = None,
        max_retries: int = 5,
    ) -> tuple[Any, int]:
        """Optimistic compare-and-swap update on a herdr-core document."""
        for attempt in range(max_retries):
            current, version = self.doc_get(name, on=on)
            new_value = updater(current)
            try:
                new_version = self.doc_set(name, new_value, version=version, on=on)
                return new_value, new_version
            except CommanderError as exc:
                if exc.code != "HC_CONFLICT" or attempt + 1 >= max_retries:
                    raise
        raise CommanderError("HC_CONFLICT", f"CAS update exhausted retries for doc '{name}'")

    def subscribe_events(
        self,
        *,
        labels: Mapping[str, str] | None = None,
        docs: list[str] | None = None,
        terminal: str | None = None,
        children_of: str | None = None,
        event_timeout: float = 30.0,
    ) -> tuple[dict[str, Any], Iterator[dict[str, Any]]]:
        """Subscribe on this connection; returns (initial_snapshot, event_iterator).

        Use a dedicated HcClient connection for event subscriptions so RPC calls do not
        interleave with streamed notifications.
        """
        params: dict[str, Any] = {}
        if labels:
            params["labels"] = dict(labels)
        if docs:
            params["docs"] = list(docs)
        if terminal is not None:
            params["terminal"] = terminal
        if children_of is not None:
            params["children_of"] = children_of
        snapshot = self.call("events.subscribe", params)

        def _iter_events() -> Iterator[dict[str, Any]]:
            assert self._sock is not None and self._rfile is not None
            self._sock.settimeout(event_timeout)
            while True:
                line = self._rfile.readline()
                if not line:
                    return
                msg = json.loads(line.decode("utf-8"))
                if msg.get("method") == "event" and isinstance(msg.get("params"), dict):
                    yield msg["params"]

        return snapshot, _iter_events()
