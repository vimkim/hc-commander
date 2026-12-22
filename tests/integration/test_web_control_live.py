"""Live tests for the Control WebSocket and hc change events against an isolated session."""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from hc_commander.config import CommanderConfig
from hc_commander.plugins.api import PluginRegistry
from hc_commander.transport.hc_client import HcClient
from hc_commander.web.events import WebEventHub
from hc_commander.web.pty_ws import encode_ws_frame, read_ws_frame
from hc_commander.web.server import create_server


def _wait_until(check: Callable[[], bool], timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.1)
    return check()


@pytest.fixture()
def hc_session(tmp_path_factory, monkeypatch) -> Iterator[str]:
    if shutil.which("hc") is None:
        pytest.skip("hc binary not installed")
    # Unix socket paths are length-limited, so avoid pytest's long per-test directory names.
    tmp = tmp_path_factory.mktemp("w")
    session = f"hccw{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("HC_SESSION", session)
    monkeypatch.delenv("HC_SOCKET", raising=False)
    for key in ("XDG_RUNTIME_DIR", "XDG_STATE_HOME", "XDG_CONFIG_HOME"):
        path = tmp / key[4:7].lower()
        path.mkdir(mode=0o700)
        monkeypatch.setenv(key, str(path))
    subprocess.run(["hc", "server", "start", "--json"], check=True, capture_output=True, timeout=15)
    try:
        yield session
    finally:
        subprocess.run(["hc", "server", "stop"], capture_output=True, timeout=10)


class _Browser:
    """Minimal WebSocket client that collects terminal output and reported sizes."""

    def __init__(self, port: int, token: str, address: str, *, observe: bool) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            (
                f"GET /api/terminals/{address}/ws?observe={int(observe)} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\nOrigin: http://127.0.0.1:{port}\r\n"
                f"Authorization: Bearer {token}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n"
            ).encode()
        )
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            head += self.sock.recv(1)
        assert b" 101 " in head.split(b"\r\n")[0], head
        self.output = b""
        self.sizes: list[tuple[int, int]] = []
        self.sock.settimeout(None)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        while (frame := read_ws_frame(self.sock)) is not None:
            opcode, data = frame
            if opcode == 0x1:
                msg = json.loads(data)
                self.sizes.append((msg["cols"], msg["rows"]))
            elif opcode == 0x2:
                self.output += data

    def send(self, **msg: object) -> None:
        data = json.dumps(msg).encode()
        header = bytearray(encode_ws_frame(0x1, data)[: -len(data)])
        header[1] |= 0x80
        mask = struct.pack("!I", 0)
        self.sock.sendall(bytes(header) + mask + data)


@pytest.fixture()
def control(hc_session: str, tmp_path: Path) -> Iterator[tuple[HcClient, str, Callable]]:
    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        session=hc_session,
        state_dir=tmp_path / "state",
        token_path=tmp_path / "web-token",
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    token = (tmp_path / "web-token").read_text(encoding="utf-8").strip()
    browsers: list[_Browser] = []

    with HcClient(session=hc_session, timeout=10) as client:
        address = client.run_terminal(argv=["bash", "--norc"], cwd=str(tmp_path)).address

        def open_browser(*, observe: bool = False) -> _Browser:
            browser = _Browser(server.server_address[1], token, address, observe=observe)
            browsers.append(browser)
            assert _wait_until(lambda: b"$" in browser.output)
            return browser

        try:
            yield client, address, open_browser
        finally:
            for browser in browsers:
                browser.sock.close()
            server.shutdown()
            server.server_close()


def _size(client: HcClient, address: str) -> tuple[int, int]:
    target = client.get_terminal(address)
    return target.cols, target.rows


@pytest.mark.parametrize("observe", [False, True])
def test_opening_control_keeps_the_real_terminal_size(control, observe: bool) -> None:
    client, address, open_browser = control
    before = _size(client, address)
    assert before[0] > 0

    browser = open_browser(observe=observe)

    assert browser.sizes == [before]
    time.sleep(0.5)
    assert _size(client, address) == before


def test_control_types_resizes_on_request_and_restores(control, tmp_path: Path) -> None:
    client, address, open_browser = control
    before = _size(client, address)
    browser = open_browser()

    browser.send(type="input", data="stty size > size.txt\r")
    size_file = tmp_path / "size.txt"
    assert _wait_until(lambda: size_file.exists() and bool(size_file.read_text()))
    assert size_file.read_text().split() == [str(before[1]), str(before[0])]

    browser.send(type="resize", cols=90, rows=25)
    assert _wait_until(lambda: _size(client, address) == (90, 25))
    browser.send(type="original")
    assert _wait_until(lambda: _size(client, address) == before)
    assert browser.sizes == [before, (90, 25), before]


def test_control_delivers_a_large_paste(control, tmp_path: Path) -> None:
    _, _, open_browser = control
    browser = open_browser()
    lines = "".join(f"{i:05d} {'x' * 60}\n" for i in range(2000))

    browser.send(type="input", data="stty -echo; cat > paste.txt\r")
    assert _wait_until((tmp_path / "paste.txt").exists)
    browser.send(type="input", data=lines + "\x04")

    assert _wait_until(lambda: (tmp_path / "paste.txt").stat().st_size >= len(lines))
    assert (tmp_path / "paste.txt").read_text() == lines


def test_read_only_control_ignores_typing(control, tmp_path: Path) -> None:
    _, _, open_browser = control
    browser = open_browser(observe=True)
    browser.send(type="input", data="touch typed\r")
    browser.send(type="resize", cols=50, rows=10)
    time.sleep(1.0)
    assert not (tmp_path / "typed").exists()
    assert len(browser.sizes) == 1


def test_event_hub_reports_terminal_changes(hc_session: str, tmp_path: Path) -> None:
    hub = WebEventHub(tmp_path, session=hc_session)
    hub.ensure_started()
    try:
        time.sleep(1.0)
        seq = hub.current_seq
        with HcClient(session=hc_session, timeout=10) as client:
            client.run_terminal(argv=["bash", "--norc"], cwd=str(tmp_path))
        assert _wait_until(lambda: hub.current_seq > seq, timeout=5.0)
    finally:
        hub.stop()
