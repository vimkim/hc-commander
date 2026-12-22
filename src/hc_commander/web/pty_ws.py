"""RFC 6455 WebSocket-to-PTY bridge wrapping `hc attach` for live terminal I/O."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import pty
import selectors
import shutil
import signal
import struct
import subprocess
import termios
import threading
import time
from collections.abc import Callable, Mapping
from http import HTTPStatus
from typing import Any
from urllib.parse import urlsplit

from hc_commander.domain.models import CommanderError, Target
from hc_commander.transport.hc_client import HcClient

__all__ = [
    "WS_GUID",
    "compute_ws_accept",
    "encode_ws_frame",
    "read_ws_frame",
    "handle_terminal_ws",
    "is_same_origin",
]

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WS_PAYLOAD = 1024 * 1024
_SIZE_POLL_SECONDS = 2.0
_FALLBACK_SIZE = (100, 30)


def is_same_origin(headers: Mapping[str, str]) -> bool:
    """Accept requests without an Origin (non-browser clients) or whose Origin host is ours.

    Only host and port are compared because a TLS-terminating proxy changes the scheme.
    """
    origin = str(headers.get("Origin") or "").strip()
    if not origin:
        return True
    host = str(headers.get("Host") or "").strip().lower()
    return bool(host) and urlsplit(origin).netloc.lower() == host


def compute_ws_accept(sec_key: str) -> str:
    digest = hashlib.sha1((sec_key.strip() + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_ws_frame(opcode: int, payload: bytes = b"") -> bytes:
    """Encode a single unmasked server-to-client RFC 6455 frame."""
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


def _recv_exact(sock: Any, count: int) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < count:
        try:
            piece = sock.recv(count - len(chunks))
        except (OSError, TimeoutError):
            return None
        if not piece:
            return None
        chunks.extend(piece)
    return bytes(chunks)


def read_ws_frame(sock: Any) -> tuple[int, bytes] | None:
    """Read and unmask a single RFC 6455 frame from a socket; return None on EOF/error."""
    head = _recv_exact(sock, 2)
    if head is None:
        return None
    b1, b2 = head[0], head[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        ext = _recv_exact(sock, 2)
        if ext is None:
            return None
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = _recv_exact(sock, 8)
        if ext is None:
            return None
        length = struct.unpack("!Q", ext)[0]
    if length > _MAX_WS_PAYLOAD:
        return None
    mask_key = _recv_exact(sock, 4) if masked else b""
    if masked and mask_key is None:
        return None
    data = _recv_exact(sock, length) if length else b""
    if data is None:
        return None
    if masked and mask_key:
        data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
    return opcode, data


def _set_winsize(fd: int, size: tuple[int, int]) -> None:
    cols, rows = size
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _requested_size(msg: Mapping[str, Any]) -> tuple[int, int]:
    """Clamp a browser-requested size to something a terminal program can use."""
    return max(20, min(int(msg["cols"]), 400)), max(5, min(int(msg["rows"]), 200))


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _address_from_key(client: HcClient, terminal_key: str) -> str:
    if ":" in terminal_key:
        core_part, tail = terminal_key.split(":", 1)
        if not client.core_id or core_part == client.core_id:
            return tail
    return terminal_key


def handle_terminal_ws(
    handler: Any,
    *,
    terminal_key: str,
    session: str | None,
    socket_path: str | None,
    observe: bool,
    shutdown_event: threading.Event,
) -> None:
    """Upgrade an HTTP request to WebSocket and bridge to `hc attach` over a PTY.

    `hc attach` resizes the shared terminal to its own PTY, so the PTY mirrors the terminal's
    live size and the browser is told about it in `{"type": "size"}` text frames. Only an
    explicit `{"type": "resize"}` message changes the real terminal; `{"type": "original"}`
    goes back to the size it had before.
    """
    upgrade = str(handler.headers.get("Upgrade", "")).strip().lower()
    sec_key = str(handler.headers.get("Sec-WebSocket-Key", "")).strip()
    if upgrade != "websocket" or not sec_key:
        handler._send_json(
            HTTPStatus.BAD_REQUEST,
            {
                "ok": False,
                "error": {"code": "BAD_REQUEST", "message": "WebSocket upgrade required"},
            },
        )
        return

    hc_bin = shutil.which("hc")
    if not hc_bin:
        handler._send_json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {
                "ok": False,
                "error": {"code": "HC_MISSING", "message": "hc binary not found on PATH"},
            },
        )
        return

    try:
        with HcClient(session=session, socket_path=socket_path, timeout=5.0) as client:
            target = client.get_terminal(_address_from_key(client, terminal_key))
    except CommanderError as exc:
        status = (
            HTTPStatus.NOT_FOUND
            if exc.code == "HC_NOT_FOUND"
            else (HTTPStatus.SERVICE_UNAVAILABLE if exc.transient else HTTPStatus.BAD_REQUEST)
        )
        handler._send_json(
            status,
            {"ok": False, "error": {"code": exc.code, "message": exc.message}},
        )
        return

    handler.send_response(HTTPStatus.SWITCHING_PROTOCOLS)
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", compute_ws_accept(sec_key))
    handler.end_headers()
    handler.close_connection = True

    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    if session:
        env["HC_SESSION"] = session
    if socket_path:
        env["HC_SOCKET"] = socket_path

    cmd = [hc_bin, "attach", "--history", "200"]
    if observe:
        cmd.append("--observe")
    cmd.append(target.address)

    def live_size() -> tuple[int, int] | None:
        try:
            with HcClient(session=session, socket_path=socket_path, timeout=2.0) as client:
                return _size_of(client.get_terminal(target.address))
        except CommanderError:
            return None

    sock = handler.connection
    sock.settimeout(None)
    try:
        _bridge(
            sock,
            cmd,
            env,
            size=_size_of(target) or _FALLBACK_SIZE,
            live_size=live_size,
            observe=observe,
            shutdown_event=shutdown_event,
        )
    except OSError:
        pass
    try:
        sock.sendall(encode_ws_frame(0x8))
    except OSError:
        pass


def _size_of(target: Target) -> tuple[int, int] | None:
    return (target.cols, target.rows) if target.cols > 0 and target.rows > 0 else None


def _bridge(
    sock: Any,
    cmd: list[str],
    env: dict[str, str],
    *,
    size: tuple[int, int],
    live_size: Callable[[], tuple[int, int] | None],
    observe: bool,
    shutdown_event: threading.Event,
) -> None:
    """Run `cmd` on a PTY of `size` and relay bytes until either side closes."""
    master_fd, slave_fd = pty.openpty()
    proc: subprocess.Popen[bytes] | None = None
    sel = selectors.DefaultSelector()
    original = size
    fitted = False

    def apply_size(new_size: tuple[int, int]) -> None:
        nonlocal size
        size = new_size
        _set_winsize(master_fd, size)
        if proc is not None:
            proc.send_signal(signal.SIGWINCH)
        frame = json.dumps({"type": "size", "cols": size[0], "rows": size[1]})
        sock.sendall(encode_ws_frame(0x1, frame.encode("utf-8")))

    def handle_text(data: bytes) -> None:
        nonlocal fitted
        try:
            msg = json.loads(data)
            kind = msg["type"]
            if observe:
                return
            if kind == "input":
                _write_all(master_fd, str(msg["data"]).encode("utf-8"))
            elif kind == "resize":
                fitted = True
                apply_size(_requested_size(msg))
            elif kind == "original":
                fitted = False
                apply_size(original)
        except (ValueError, TypeError, KeyError):
            return  # Ignore malformed control messages; raw input uses binary frames.

    try:
        try:
            apply_size(size)
            proc = subprocess.Popen(
                cmd,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            os.close(slave_fd)

        sel.register(master_fd, selectors.EVENT_READ, data="pty")
        sel.register(sock, selectors.EVENT_READ, data="ws")
        next_size_check = time.monotonic() + _SIZE_POLL_SECONDS
        last_seen = size

        while not shutdown_event.is_set() and proc.poll() is None:
            for key, _ in sel.select(timeout=0.5):
                if key.data == "pty":
                    chunk = os.read(master_fd, 8192)
                    if not chunk:
                        return
                    sock.sendall(encode_ws_frame(0x2, chunk))
                    continue
                frame = read_ws_frame(sock)
                if frame is None:
                    return
                opcode, data = frame
                if opcode == 0x8:  # close
                    return
                if opcode == 0x9:  # ping
                    sock.sendall(encode_ws_frame(0xA, data))
                elif opcode == 0x1:
                    handle_text(data)
                elif opcode == 0x2 and not observe:
                    _write_all(master_fd, data)

            # Another client may resize the shared terminal while this one is attached. Follow a
            # size only when two checks agree, because our own resize takes a moment to land.
            if not fitted and time.monotonic() >= next_size_check:
                next_size_check = time.monotonic() + _SIZE_POLL_SECONDS
                current = live_size()
                if current is None:
                    continue
                if current != size and current == last_seen:
                    original = current
                    apply_size(current)
                last_seen = current
    finally:
        sel.close()
        if proc is not None and proc.poll() is None:
            _detach(proc, master_fd)
        os.close(master_fd)


def _detach(proc: subprocess.Popen[bytes], master_fd: int) -> None:
    """Ask `hc attach` to detach with ctrl+\\, then escalate if it does not exit."""
    try:
        os.write(master_fd, b"\x1c")
    except OSError:
        pass
    for stop in (None, proc.terminate, proc.kill):
        if stop is not None:
            stop()
        try:
            proc.wait(timeout=1.0)
            return
        except subprocess.TimeoutExpired:
            continue
