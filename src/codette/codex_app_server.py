"""Client for an account's Codex app-server daemon.

Each Codex home runs one long-lived app-server daemon, which the interactive Codex TUI uses. It listens
on ``$CODEX_HOME/app-server-control/app-server-control.sock`` and speaks JSON-RPC over WebSocket text
frames on that socket. A thread loaded in the daemon holds that home's writer lock until the daemon
exits; ``thread/archive`` followed by ``thread/unarchive`` unloads it without stopping the daemon.
"""

from __future__ import annotations

import base64
import json
import os
import select
import socket
import struct
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from .common import CodetteError

_CONNECT_TIMEOUT_SECONDS = 5.0
_DAEMON_START_TIMEOUT_SECONDS = 60.0
_REQUEST_TIMEOUT_SECONDS = 120.0


class AppServerError(CodetteError):
    """An app-server request failed; ``code`` is the JSON-RPC error code."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class AppServerDisconnected(CodetteError):
    pass


def socket_path(codex_home: Path) -> Path:
    return codex_home / "app-server-control" / "app-server-control.sock"


def default_codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


class AppServerConnection:
    """One JSON-RPC client connection to a daemon. Notifications and server requests seen while waiting for
    a response are queued for :meth:`messages`."""

    def __init__(self, sock: socket.socket, client_name: str = "codette") -> None:
        self._sock = sock
        self._buffer = b""
        self._next_id = 0
        self._queued: list[dict[str, Any]] = []
        self._handshake()
        self.request("initialize", {"clientInfo": {"name": client_name, "title": None, "version": "0"}})
        self.notify("initialized")

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> AppServerConnection:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # WebSocket framing. Client frames must be masked; the server's are not.
    def _handshake(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        self._sock.sendall(
            (
                "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        while b"\r\n\r\n" not in self._buffer:
            self._buffer += self._recv()
        head, self._buffer = self._buffer.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise AppServerError(f"Codex app-server rejected the connection: {status.decode(errors='replace')}")

    def _recv(self) -> bytes:
        try:
            chunk = self._sock.recv(65536)
        except OSError as exc:
            raise AppServerDisconnected(f"Codex app-server connection failed: {exc}") from exc
        if not chunk:
            raise AppServerDisconnected("Codex app-server closed the connection")
        return chunk

    def _send_frame(self, payload: bytes, opcode: int = 1) -> None:
        header = bytes([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header += bytes([0x80 | length])
        elif length < 1 << 16:
            header += bytes([0x80 | 126]) + struct.pack(">H", length)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", length)
        mask = os.urandom(4)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        try:
            self._sock.sendall(header + mask + masked)
        except OSError as exc:
            raise AppServerDisconnected(f"Codex app-server connection failed: {exc}") from exc

    def _read(self, count: int) -> bytes:
        while len(self._buffer) < count:
            self._buffer += self._recv()
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def _read_message(self) -> dict[str, Any]:
        payload = b""
        while True:
            first, second = self._read(2)
            opcode, length = first & 0x0F, second & 0x7F
            if length == 126:
                (length,) = struct.unpack(">H", self._read(2))
            elif length == 127:
                (length,) = struct.unpack(">Q", self._read(8))
            data = self._read(length)
            if opcode == 0x9:  # ping
                self._send_frame(data, opcode=0xA)
                continue
            if opcode == 0x8:
                raise AppServerDisconnected("Codex app-server closed the connection")
            if opcode == 0xA:  # pong
                continue
            payload += data
            if first & 0x80:
                message = json.loads(payload)
                if not isinstance(message, dict):
                    raise AppServerError(f"Unexpected app-server message: {payload[:200]!r}")
                return message

    def _readable(self, timeout: float) -> bool:
        if self._buffer:
            return True
        return bool(select.select([self._sock], [], [], max(timeout, 0.0))[0])

    # JSON-RPC.
    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"method": method}
        if params is not None:
            message["params"] = params
        self._send_frame(json.dumps(message).encode())

    def respond_error(self, request_id: Any, message: str) -> None:
        self._send_frame(json.dumps({"id": request_id, "error": {"code": -32601, "message": message}}).encode())

    def request(self, method: str, params: dict[str, Any], timeout: float = _REQUEST_TIMEOUT_SECONDS) -> Any:
        self._next_id += 1
        request_id = self._next_id
        self._send_frame(json.dumps({"id": request_id, "method": method, "params": params}).encode())
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AppServerError(f"Codex app-server did not answer {method} within {timeout:g}s")
            if not self._readable(min(remaining, 1.0)):
                continue
            message = self._read_message()
            if message.get("id") == request_id and "method" not in message:
                error = message.get("error")
                if error is not None:
                    detail = error.get("message", error) if isinstance(error, dict) else error
                    code = error.get("code") if isinstance(error, dict) else None
                    raise AppServerError(f"{method}: {detail}", code if isinstance(code, int) else None)
                return message.get("result")
            self._queued.append(message)

    def messages(self, timeout: float) -> Iterator[dict[str, Any]]:
        """Queued, then incoming, notifications and server requests, until ``timeout`` passes without one."""
        while self._queued:
            yield self._queued.pop(0)
        while self._readable(timeout):
            yield self._read_message()


def _connect_socket(path: Path) -> socket.socket:
    # The control socket is a link into a short temp path; connect to its target, since Unix socket paths
    # are limited to about 104 bytes and Codex homes can be deeper than that.
    path = Path(os.path.realpath(path))
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(_CONNECT_TIMEOUT_SECONDS)
    try:
        sock.connect(str(path))
    except OSError:
        sock.close()
        raise
    sock.settimeout(None)
    return sock


def connect(
    codex_home: Path,
    *,
    binary: str = "codex",
    start: bool = True,
    on_start: Callable[[], None] | None = None,
) -> AppServerConnection | None:
    """Connect to the daemon for ``codex_home``, starting it if needed when ``start`` is set.

    Returns None when the daemon is not running and ``start`` is false.
    """
    path = socket_path(codex_home)
    try:
        return AppServerConnection(_connect_socket(path))
    except OSError:
        if not start:
            return None
    if on_start is not None:
        on_start()
    environment = {**os.environ, "CODEX_HOME": str(codex_home)}
    try:
        process = subprocess.run(
            [binary, "app-server", "daemon", "start"],
            env=environment,
            capture_output=True,
            text=True,
            timeout=_DAEMON_START_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CodetteError(f"Could not start the Codex app-server daemon for {codex_home}: {exc}") from exc
    if process.returncode != 0:
        detail = " ".join((process.stderr or process.stdout).split())[:500]
        raise CodetteError(f"Could not start the Codex app-server daemon for {codex_home}: {detail}")
    deadline = time.monotonic() + _DAEMON_START_TIMEOUT_SECONDS
    while True:
        try:
            return AppServerConnection(_connect_socket(path))
        except OSError as exc:
            if time.monotonic() >= deadline:
                raise CodetteError(f"Codex app-server daemon for {codex_home} is not accepting connections: {exc}") from exc
            time.sleep(0.5)


def thread_status(connection: AppServerConnection, thread_id: str) -> str:
    """The thread's runtime status in this daemon: notLoaded, idle, active or systemError."""
    result = connection.request("thread/read", {"threadId": thread_id})
    status = (result or {}).get("thread", {}).get("status", {})
    return str(status.get("type", "notLoaded")) if isinstance(status, dict) else "notLoaded"


def release_thread(connection: AppServerConnection, thread_id: str) -> None:
    """Unload a thread from every daemon holding it, keeping its history: archive it, then unarchive it."""
    connection.request("thread/archive", {"threadId": thread_id})
    connection.request("thread/unarchive", {"threadId": thread_id})
