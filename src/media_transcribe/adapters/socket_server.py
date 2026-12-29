"""Unix-сокет службы: NDJSON по docs/reference/protocol.md (v1).

Соединение: клиент первым шлёт `hello`; версия клиента вне `[min_v, v]` службы (`core/protocol.py`) — ответ
`VERSION` и закрытие; иначе ответ с `caps` — необязательными возможностями службы. Неизвестная операция —
`UNSUPPORTED`, сбой обработчика — `INTERNAL` с коротким текстом (след — в журнал). Дальше запросы с `id`;
после `subscribe` в то же соединение идут события. Ответы и события пишет одна очередь соединения, поэтому
порядок сохраняется. Папка службы 0700, сокет 0600; путь сокета не длиннее 103 байт (macOS).
"""

import asyncio
import contextlib
import json
import logging
import os
import socket
import traceback
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

from .. import __version__
from ..app.paths import Paths
from ..app.ports import JSON, Options
from ..app.service import AlreadyDone, Service
from ..core import errors as E
from ..core import protocol
from ..core.engine import hotwords_value
from ..core.errors import MTError
from . import proc
from .common import log

LINE_LIMIT = 1 << 20
QUEUE_LIMIT = 1000

type Handler = Callable[["_Conn", JSON], Awaitable[JSON]]


class AlreadyRunning(RuntimeError):
    """На сокете уже отвечает другая служба."""


class _Conn:
    def __init__(self, service: Service, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.service = service
        self.reader = reader
        self.writer = writer
        self.out: asyncio.Queue[JSON | None] = asyncio.Queue(QUEUE_LIMIT)
        self.unsubscribe: Callable[[], None] | None = None
        self.greeted = False

    def send(self, msg: JSON) -> None:
        try:
            self.out.put_nowait(msg)
        except asyncio.QueueFull:
            # Клиент не читает: отключаем, а не копим события без предела.
            self.close()

    def close(self) -> None:
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None
        with contextlib.suppress(asyncio.QueueFull):
            self.out.put_nowait(None)

    async def pump(self) -> None:
        try:
            while (msg := await self.out.get()) is not None:
                self.writer.write(_encode(msg))
                await self.writer.drain()
        finally:
            # Закрытие транспорта будит readline() концом потока: обработчик соединения тоже завершится.
            self.writer.close()


class Server:
    def __init__(self, service: Service, paths: Paths) -> None:
        self.service = service
        self.paths = paths
        self._conns: set[_Conn] = set()
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self.paths.ensure_home()
        self.paths.check_socket_path()
        sock = self.paths.socket
        if sock.exists() or sock.is_symlink():
            if _alive(sock):
                raise AlreadyRunning(f"служба уже отвечает на {sock}")
            sock.unlink()
        old = os.umask(0o177)  # сокет сразу 0600, без окна между bind и chmod
        try:
            self._server = await asyncio.start_unix_server(self._handle, path=str(sock), limit=LINE_LIMIT)
        finally:
            os.umask(old)
        sock.chmod(0o600)

    async def stop(self) -> None:
        for conn in list(self._conns):
            conn.close()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 5)
        with contextlib.suppress(FileNotFoundError):
            self.paths.socket.unlink()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = _Conn(self.service, reader, writer)
        self._conns.add(conn)
        pump = asyncio.create_task(conn.pump())
        try:
            while not pump.done():
                try:
                    line = await reader.readline()
                except ValueError, asyncio.LimitOverrunError:
                    conn.send(_error(None, E.BAD_REQUEST, f"строка длиннее {LINE_LIMIT} байт"))
                    break
                if not line:
                    break
                if not await self._request(conn, line):
                    break
        except ConnectionError:
            pass
        finally:
            self._conns.discard(conn)
            conn.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(pump, 5)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _request(self, conn: _Conn, line: bytes) -> bool:  # noqa: PLR0911 — выход на каждую ошибку разбора
        """Обрабатывает строку; False — закрыть соединение."""
        try:
            msg = json.loads(line)
        except UnicodeDecodeError, json.JSONDecodeError:
            conn.send(_error(None, E.BAD_REQUEST, "строка — не JSON"))
            return True
        if not isinstance(msg, dict):
            conn.send(_error(None, E.BAD_REQUEST, "сообщение — объект JSON"))
            return True
        m = cast(JSON, msg)
        rid = m.get("id")
        if not isinstance(rid, int) or isinstance(rid, bool):
            conn.send(_error(None, E.BAD_REQUEST, "нет числового id"))
            return True
        op = m.get("op")
        args = m.get("args", {})
        if not isinstance(op, str) or not isinstance(args, dict):
            conn.send(_error(rid, E.BAD_REQUEST, "нужны op (строка) и args (объект)"))
            return True
        a = cast(JSON, args)
        if not conn.greeted and op != "hello":
            conn.send(_error(rid, E.BAD_REQUEST, "первым сообщением — hello"))
            return False
        if op == "hello":
            return self._hello(conn, rid, a)
        handler = _HANDLERS.get(op)
        if handler is None:
            # Операции нет в этой службе (клиент новее или опечатка): UNSUPPORTED, соединение живо.
            conn.send(_error(rid, E.UNSUPPORTED, f"операция {op[:80]} не поддерживается этой версией службы"))
            return True
        try:
            result = await handler(conn, a)
        except MTError as err:
            conn.send(_error(rid, err.code, err.message))
        except Exception:
            # Подробности — в журнал службы; клиенту — без repr исключения (пути, внутренние данные).
            _log_internal(op)
            conn.send(_error(rid, E.INTERNAL, f"внутренняя ошибка службы при {op}; подробности — в service.log"))
        else:
            conn.send({"id": rid, "ok": True, "result": result})
        return True

    def _hello(self, conn: _Conn, rid: int, a: JSON) -> bool:
        v = a.get("v")
        if not protocol.accepts(v):
            want = (
                f"v{protocol.VERSION}"
                if protocol.MIN_VERSION == protocol.VERSION
                else f"v{protocol.MIN_VERSION}…v{protocol.VERSION}"
            )
            hint = "обновите службу" if isinstance(v, int) and v > protocol.VERSION else "обновите клиент"
            shown = repr(v)[:40]
            conn.send(_error(rid, E.VERSION, f"служба говорит на {want}, клиент — {shown}: {hint}"))
            return False
        conn.greeted = True
        conn.send({"id": rid, "ok": True, "result": hello_result()})
        return True


def hello_result() -> JSON:
    """Ответ на `hello`: версия протокола, самая старая принимаемая, необязательные возможности, версия пакета."""
    return {"v": protocol.VERSION, "min_v": protocol.MIN_VERSION, "caps": list(protocol.CAPS), "server": __version__}


def _log_internal(op: str) -> None:
    log(f"сбой операции {op}:", logging.ERROR)
    traceback.print_exc()


async def serve(service: Service, paths: Paths, stop: asyncio.Event) -> None:
    """Служба целиком: сокет и планировщик, пока не придёт `stop`.

    Сокет занят своей копией — до журнала групп не доходим (`AlreadyRunning`). Дальше: сироты прежней службы из
    журнала групп завершаются до уборки `*.part` (`proc.reap`), новые группы пишутся в журнал, а при выходе
    завершаются дети, которые ещё живы (сбой остановки шага, брошенный поток)."""
    server = Server(service, paths)
    await server.start()
    try:
        orphans = await asyncio.to_thread(proc.reap, paths.procs)
        if orphans:
            log(f"завершены процессы прежней службы: {len(orphans)} ({', '.join(map(str, orphans))})")
        proc.track(paths.procs, str(paths.home))
        await service.run(stop)
    finally:
        proc.track(None)
        await asyncio.to_thread(proc.reap, paths.procs, mine=True)
        await server.stop()


def _alive(sock: Path) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1)
    try:
        s.connect(str(sock))
    except OSError:
        return False
    else:
        return True
    finally:
        s.close()


def _encode(msg: JSON) -> bytes:
    # ensure_ascii=False и без отступов: в строке нет переводов строки (JSON их экранирует).
    return json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def _error(rid: int | None, code: str, message: str) -> JSON:
    return {"id": rid, "ok": False, "error": {"code": code, "message": message}}


# --- разбор аргументов ---


def _opt_str(a: JSON, name: str, allowed: frozenset[str] | None = None) -> str | None:
    v = a.get(name)
    if v is None:
        return None
    if not isinstance(v, str) or (allowed is not None and v not in allowed):
        hint = f" (одно из {sorted(allowed)})" if allowed else ""
        raise MTError(E.BAD_REQUEST, f"{name} — строка{hint}")
    return v


def _opt_int(a: JSON, name: str) -> int | None:
    v = a.get(name)
    if v is None:
        return None
    if not isinstance(v, int) or isinstance(v, bool):
        raise MTError(E.BAD_REQUEST, f"{name} — целое число")
    return v


def _need_int(a: JSON, name: str) -> int:
    v = _opt_int(a, name)
    if v is None:
        raise MTError(E.BAD_REQUEST, f"нужен {name}")
    return v


def _opt_bool(a: JSON, name: str) -> bool:
    v = a.get(name, False)
    if not isinstance(v, bool):
        raise MTError(E.BAD_REQUEST, f"{name} — true или false")
    return v


# --- операции ---


async def _add(c: _Conn, a: JSON) -> JSON:
    target = _opt_str(a, "target")
    if not target:
        raise MTError(E.BAD_REQUEST, "нужен target")
    opts = Options(
        frames=_opt_str(a, "frames") or "slides",
        every=_opt_int(a, "every"),
        subs=_opt_str(a, "subs") or "manual",
        title=_opt_str(a, "title"),
        out=_opt_str(a, "out"),
        now=_opt_bool(a, "now"),
        lang=_opt_str(a, "lang"),
        keep_media=_opt_bool(a, "keep_media"),
        again=_opt_bool(a, "again"),
        check=_opt_bool(a, "check"),
        engine=_opt_str(a, "engine"),
        hotwords=tuple(hotwords_value(a.get("hotwords"))),
    )
    try:
        job, existing = await c.service.add(target, opts)
    except AlreadyDone as done:  # только с `check`: клиенты без него (expert-corpus) получают `job`, как раньше
        return {"already": done.view}
    return {"job": c.service.job_view(job), "existing": existing}


async def _decide(c: _Conn, a: JSON) -> JSON:
    await c.service.decide(_need_int(a, "job"), _opt_str(a, "action", frozenset({"continue", "cancel"})) or "")
    return {}


async def _status(c: _Conn, a: JSON) -> JSON:
    return c.service.status()


async def _show(c: _Conn, a: JSON) -> JSON:
    return await c.service.show(_opt_int(a, "job"), _opt_str(a, "target"))


async def _pause(c: _Conn, a: JSON) -> JSON:
    c.service.pause(_opt_int(a, "job"), _opt_str(a, "reason"))
    return {}


async def _resume(c: _Conn, a: JSON) -> JSON:
    c.service.resume(_opt_int(a, "job"), _opt_str(a, "reason"))
    return {}


async def _cancel(c: _Conn, a: JSON) -> JSON:
    await c.service.cancel(_need_int(a, "job"), _opt_bool(a, "delete_files"))
    return {}


async def _retry(c: _Conn, a: JSON) -> JSON:
    c.service.retry(_need_int(a, "job"))
    return {}


async def _forget(c: _Conn, a: JSON) -> JSON:
    await c.service.forget(_need_int(a, "job"))
    return {}


async def _open(c: _Conn, a: JSON) -> JSON:
    return {"path": c.service.open_path(_need_int(a, "job"), _opt_str(a, "what") or "folder")}


async def _speakers(c: _Conn, a: JSON) -> JSON:
    names = a.get("names", {})
    if not isinstance(names, dict):
        raise MTError(E.BAD_REQUEST, "names — объект {ключ спикера: имя}")
    raw = cast(dict[str, Any], names)
    if not all(isinstance(v, str) for v in raw.values()):
        raise MTError(E.BAD_REQUEST, "имена спикеров — строки")
    return c.service.speakers(_need_int(a, "job"), {k: str(v) for k, v in raw.items()})


async def _krisp_space(c: _Conn, a: JSON) -> JSON:
    return await c.service.krisp_space(_opt_bool(a, "fresh"))


async def _krisp_probe(c: _Conn, a: JSON) -> JSON:
    return await c.service.krisp_probe_now(_opt_str(a, "meeting"))


async def _youtube_login(c: _Conn, a: JSON) -> JSON:
    return await c.service.youtube_login()


async def _update_check(c: _Conn, a: JSON) -> JSON:
    return await c.service.update_check()


async def _update(c: _Conn, a: JSON) -> JSON:
    return await c.service.update_start()


async def _settings_set(c: _Conn, a: JSON) -> JSON:
    key = _opt_str(a, "key")
    if key is None:
        raise MTError(E.BAD_REQUEST, "нужен key")
    return await c.service.settings_set(key, a.get("value"))


async def _settings_get(c: _Conn, a: JSON) -> JSON:
    return c.service.settings_get()


async def _subscribe(c: _Conn, a: JSON) -> JSON:
    if c.unsubscribe is None:
        c.unsubscribe = c.service.subscribe(lambda event, data: c.send({"event": event, "data": data}))
    return {}


_HANDLERS: dict[str, Handler] = {
    "add": _add,
    "status": _status,
    "show": _show,
    "pause": _pause,
    "resume": _resume,
    "cancel": _cancel,
    "retry": _retry,
    "forget": _forget,
    "decide": _decide,
    "open": _open,
    "speakers": _speakers,
    "subscribe": _subscribe,
    "krisp_space": _krisp_space,
    "krisp_probe": _krisp_probe,
    "youtube_login": _youtube_login,
    "settings_set": _settings_set,
    "settings_get": _settings_get,
    "update_check": _update_check,
    "update": _update,
}
