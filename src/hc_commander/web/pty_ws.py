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
from http import HTTPStatus
from typing import Any

from hc_commander.domain.models import CommanderError
from hc_commander.transport.hc_client import HcClient

__all__ = [
    "WS_GUID",
    "compute_ws_accept",
    "encode_ws_frame",
    "read_ws_frame",
    "handle_terminal_ws",
]

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WS_PAYLOAD = 1024 * 1024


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


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    c = max(20, min(int(cols), 400))
    r = max(5, min(int(rows), 200))
    winsize = struct.pack("HHHH", r, c, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)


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
    cols: int,
    rows: int,
    observe: bool,
    shutdown_event: threading.Event,
) -> None:
    """Upgrade an HTTP request to WebSocket and bridge to `hc attach` over a PTY."""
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
            address = target.address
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

    accept_val = compute_ws_accept(sec_key)
    handler.send_response(HTTPStatus.SWITCHING_PROTOCOLS)
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept_val)
    handler.end_headers()
    handler.close_connection = True

    sock = handler.connection
    sock.settimeout(None)
    master_fd, slave_fd = pty.openpty()
    _set_winsize(master_fd, cols, rows)

    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    if session:
        env["HC_SESSION"] = session
    if socket_path:
        env["HC_SOCKET"] = socket_path

    cmd = [hc_bin, "attach", "--history", "200"]
    if observe:
        cmd.append("--observe")
    cmd.append(address)

    proc: subprocess.Popen[bytes] | None = None
    sel = selectors.DefaultSelector()
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave_fd)
        slave_fd = -1

        sel.register(master_fd, selectors.EVENT_READ, data="pty")
        sel.register(sock, selectors.EVENT_READ, data="ws")

        while not shutdown_event.is_set() and proc.poll() is None:
            events = sel.select(timeout=0.5)
            for key, _ in events:
                if key.data == "pty":
                    try:
                        chunk = os.read(master_fd, 8192)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        return
                    sock.sendall(encode_ws_frame(0x2, chunk))
                else:
                    frame = read_ws_frame(sock)
                    if frame is None:
                        return
                    opcode, data = frame
                    if opcode == 0x8:  # close
                        try:
                            sock.sendall(encode_ws_frame(0x8))
                        except OSError:
                            pass
                        return
                    if opcode == 0x9:  # ping
                        sock.sendall(encode_ws_frame(0xA, data))
                        continue
                    if opcode == 0x1:
                        text = data.decode("utf-8", errors="replace")
                        handled_ctrl = False
                        if text.startswith("{"):
                            try:
                                msg = json.loads(text)
                                if isinstance(msg, dict) and msg.get("type") == "resize":
                                    _set_winsize(
                                        master_fd,
                                        int(msg.get("cols", cols)),
                                        int(msg.get("rows", rows)),
                                    )
                                    os.kill(proc.pid, signal.SIGWINCH)
                                    handled_ctrl = True
                                elif isinstance(msg, dict) and msg.get("type") == "input":
                                    if not observe:
                                        os.write(
                                            master_fd, str(msg.get("data", "")).encode("utf-8")
                                        )
                                    handled_ctrl = True
                            except (ValueError, TypeError, OSError):
                                pass
                        if not handled_ctrl and not observe:
                            os.write(master_fd, data)
                    elif opcode == 0x2 and not observe:
                        os.write(master_fd, data)
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        sel.close()
        if slave_fd >= 0:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        if proc is not None and proc.poll() is None:
            try:
                os.write(master_fd, b"\x1c")
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        try:
            os.close(master_fd)
        except OSError:
            pass
        try:
            sock.sendall(encode_ws_frame(0x8))
        except OSError:
            pass
