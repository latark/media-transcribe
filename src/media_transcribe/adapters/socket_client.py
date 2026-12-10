"""Клиент сокета службы для CLI (docs/reference/protocol.md): hello, затем запрос-ответ по строкам NDJSON."""

import json
import socket
from pathlib import Path
from types import TracebackType
from typing import Self, cast

from ..app.ports import JSON
from ..core.errors import MTError
from ..core.protocol import VERSION as PROTOCOL_VERSION


class NotRunning(ConnectionError):
    """Службы нет: сокета нет или на нём никто не отвечает."""


class Client:
    def __init__(self, path: Path, *, client: str = "cli", timeout: float = 60.0) -> None:
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.settimeout(timeout)
        try:
            self._sock.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            self._sock.close()
            raise NotRunning(str(path)) from exc
        self._file = self._sock.makefile("rb")
        self._next = 0
        self.hello = self.request("hello", {"v": PROTOCOL_VERSION, "client": client})  # v, min_v, caps, server
        self.server_version = str(self.hello.get("server"))

    def request(self, op: str, args: JSON | None = None) -> JSON:
        self._next += 1
        rid = self._next
        line = json.dumps({"id": rid, "op": op, "args": args or {}}, ensure_ascii=False, separators=(",", ":"))
        self._sock.sendall(line.encode() + b"\n")
        while True:
            msg = self.read()
            if msg.get("id") != rid:
                continue  # событие подписки или чужой ответ
            if msg.get("ok"):
                result = msg.get("result")
                return cast(JSON, result) if isinstance(result, dict) else {}
            err = msg.get("error")
            e = cast(JSON, err) if isinstance(err, dict) else {}
            raise MTError(str(e.get("code", "INTERNAL")), str(e.get("message", "")))

    def read(self) -> JSON:
        """Следующее сообщение службы (ответ или событие)."""
        raw = self._file.readline()
        if not raw:
            raise ConnectionError("служба закрыла соединение")
        msg = json.loads(raw)
        if not isinstance(msg, dict):
            raise ConnectionError("служба прислала не объект JSON")
        return cast(JSON, msg)

    def settimeout(self, seconds: float | None) -> None:
        """Срок следующего чтения; `None` — ждать без срока (`add --wait` без `--timeout`)."""
        self._sock.settimeout(seconds)

    def close(self) -> None:
        self._file.close()
        self._sock.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, t: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None) -> None:
        self.close()
