"""A fake Codex app-server daemon: WebSocket JSON-RPC on ``$CODEX_HOME/app-server-control/app-server-control.sock``.

Handlers map a method to ``handler(server, connection, params)``, which returns the result, raises
``RpcError``, and may push notifications with ``connection.notify``. Every request is recorded in
``server.requests`` as ``(method, params)``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class RpcError(Exception):
    def __init__(self, message: str, code: int = -32600) -> None:
        super().__init__(message)
        self.code = code


class FakeConnection:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.lock = threading.Lock()
        self.buffer = b""

    def _read(self, count: int) -> bytes:
        while len(self.buffer) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError
            self.buffer += chunk
        data, self.buffer = self.buffer[:count], self.buffer[count:]
        return data

    def read_message(self) -> dict[str, Any]:
        first, second = self._read(2)
        length = second & 0x7F
        if length == 126:
            (length,) = struct.unpack(">H", self._read(2))
        elif length == 127:
            (length,) = struct.unpack(">Q", self._read(8))
        mask = self._read(4)
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(self._read(length)))
        if first & 0x0F == 0x8:
            raise EOFError
        return json.loads(payload)

    def send(self, message: dict[str, Any]) -> None:
        payload = json.dumps(message).encode()
        header = bytes([0x81])
        if len(payload) < 126:
            header += bytes([len(payload)])
        elif len(payload) < 1 << 16:
            header += bytes([126]) + struct.pack(">H", len(payload))
        else:
            header += bytes([127]) + struct.pack(">Q", len(payload))
        with self.lock:
            self.sock.sendall(header + payload)

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self.send({"method": method, "params": params})


Handler = Callable[["FakeAppServer", FakeConnection, dict[str, Any]], Any]


def thread_result(thread_id: str, status: str = "idle") -> dict[str, Any]:
    return {"thread": {"id": thread_id, "status": {"type": status}}}


def completing_turn(
    text: str = "done", *, status: str = "completed", error: dict[str, Any] | None = None, items: list[str] = ()
) -> Handler:
    """A turn/start handler that streams ``items`` started, an agent message, then turn/completed."""

    def handler(server: FakeAppServer, connection: FakeConnection, params: dict[str, Any]) -> Any:
        server.turns += 1
        turn_id = f"turn-{server.turns}"
        thread_id = params["threadId"]

        def stream() -> None:
            connection.notify("turn/started", {"threadId": thread_id, "turn": {"id": turn_id}})
            for item_type in items:
                connection.notify("item/started", {"threadId": thread_id, "item": {"type": item_type, "id": "i"}})
            if status == "completed":
                connection.notify(
                    "item/completed",
                    {"threadId": thread_id, "item": {"type": "agentMessage", "id": "m", "text": text}},
                )
            turn: dict[str, Any] = {"id": turn_id, "status": status, "error": error}
            connection.notify("turn/completed", {"threadId": thread_id, "turn": turn})

        threading.Timer(0.05, stream).start()
        return {"turn": {"id": turn_id, "status": "inProgress"}}

    return handler


class FakeAppServer:
    def __init__(self, codex_home: Path, handlers: dict[str, Handler]) -> None:
        self.codex_home = codex_home
        self.handlers = {"initialize": lambda *_: {"userAgent": "fake"}, **handlers}
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.turns = 0
        # macOS limits Unix socket paths to about 104 bytes; the daemon also links its socket from /tmp.
        self._socket_dir = Path(tempfile.mkdtemp(prefix="fas", dir="/tmp"))
        path = self._socket_dir / "s"
        link = codex_home / "app-server-control" / "app-server-control.sock"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(path)
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(path))
        self._listener.listen()
        self._link = link
        threading.Thread(target=self._accept, daemon=True).start()

    def methods(self) -> list[str]:
        return [method for method, _ in self.requests if method != "initialize"]

    def params(self, method: str) -> dict[str, Any]:
        return next(params for name, params in self.requests if name == method)

    def close(self) -> None:
        self._listener.close()
        self._link.unlink(missing_ok=True)
        for child in self._socket_dir.iterdir():
            child.unlink()
        self._socket_dir.rmdir()

    def __enter__(self) -> FakeAppServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _accept(self) -> None:
        while True:
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock: socket.socket) -> None:
        connection = FakeConnection(sock)
        try:
            request = b""
            while b"\r\n\r\n" not in request:
                request += sock.recv(4096)
            head, connection.buffer = request.split(b"\r\n\r\n", 1)
            key = next(
                line.split(b":", 1)[1].strip().decode()
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"sec-websocket-key")
            )
            accept = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
            sock.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode()
            )
            while True:
                message = connection.read_message()
                method = message.get("method")
                if "id" not in message or method is None:
                    continue  # notifications and responses to our requests
                params = message.get("params") or {}
                self.requests.append((method, params))
                handler = self.handlers.get(method)
                try:
                    if handler is None:
                        raise RpcError(f"unhandled method {method}", -32601)
                    result = handler(self, connection, params)
                except RpcError as exc:
                    connection.send({"id": message["id"], "error": {"code": exc.code, "message": str(exc)}})
                else:
                    connection.send({"id": message["id"], "result": result})
        except (EOFError, OSError):
            pass
        finally:
            sock.close()


def fake_codex_home() -> Path:
    return Path(tempfile.mkdtemp(prefix="codette-home-"))


def environ_with_home(home: Path) -> dict[str, str]:
    return {**os.environ, "CODEX_HOME": str(home)}
