"""Настоящий unix-сокет во временной папке: hello, add, дубль, subscribe, ошибки, права."""

import asyncio
import contextlib
import json
import shutil
import stat
import tempfile
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from fakes import Fakes

from media_transcribe import __version__
from media_transcribe.adapters.socket_server import AlreadyRunning, Server
from media_transcribe.adapters.store import SQLiteStore
from media_transcribe.app.paths import SOCKET_PATH_MAX, Paths
from media_transcribe.app.ports import Ports
from media_transcribe.app.service import Service

URL = "https://www.youtube.com/watch?v=AbCdEfGhI_-"
type Msg = dict[str, Any]


@pytest.fixture
def short_root() -> Iterator[Path]:
    # tmp_path pytest на macOS длинный: путь сокета не влез бы в 103 байта.
    root = Path(tempfile.mkdtemp(prefix="mt-"))
    yield root
    shutil.rmtree(root, ignore_errors=True)


class Conn:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self.next = 0

    async def send(self, raw: bytes) -> None:
        self.writer.write(raw)
        await self.writer.drain()

    async def request(self, op: str, args: Msg | None = None) -> Msg:
        self.next += 1
        await self.send(json.dumps({"id": self.next, "op": op, "args": args or {}}).encode() + b"\n")
        while True:
            msg = await self.read()
            if msg.get("id") == self.next:
                return msg

    async def read(self) -> Msg:
        line = await asyncio.wait_for(self.reader.readline(), 5)
        assert line, "служба закрыла соединение"
        assert line.count(b"\n") == 1
        return cast(Msg, json.loads(line))


@asynccontextmanager
async def running(
    root: Path, *, workers: bool = False, fakes: Fakes | None = None, ports: Ports | None = None
) -> AsyncGenerator[tuple[Paths, Service]]:
    paths = Paths(home=root / "home", out_root=root / "out")
    paths.ensure_home()
    store = SQLiteStore(paths.db)
    service = Service(store, ports or (fakes or Fakes()).ports, paths)
    server = Server(service, paths)
    await server.start()
    stop = asyncio.Event()
    task = asyncio.create_task(service.run(stop)) if workers else None
    try:
        yield paths, service
    finally:
        await _close_conns()
        stop.set()
        if task:
            await task
        await server.stop()
        store.close()


_open_conns: list[Conn] = []


async def _close_conns() -> None:
    """Клиентские соединения теста закрываются при выходе из `running` (иначе ResourceWarning «unclosed»)."""
    while _open_conns:
        writer = _open_conns.pop().writer
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()


async def connect(paths: Paths) -> Conn:
    reader, writer = await asyncio.open_unix_connection(str(paths.socket))
    conn = Conn(reader, writer)
    _open_conns.append(conn)
    return conn


def test_hello_add_duplicate_subscribe(short_root: Path) -> None:
    async def go() -> None:
        async with running(short_root, workers=True) as (paths, _):
            mode = paths.socket.stat().st_mode
            assert stat.S_ISSOCK(mode)
            assert stat.S_IMODE(mode) == 0o600
            assert stat.S_IMODE(paths.home.stat().st_mode) == 0o700

            watcher = await connect(paths)
            hello = await watcher.request("hello", {"v": 1, "client": "bar"})
            caps = [
                "check",
                "decide",
                "again",
                "keep_media",
                "lang",
                "space_cached",
                "show",
                "engine",
                "hotwords",
                "update",
            ]
            want = {"v": 1, "min_v": 1, "caps": caps, "server": __version__}
            assert hello == {"id": 1, "ok": True, "result": want}
            assert (await watcher.request("subscribe"))["ok"]

            cli = await connect(paths)
            await cli.request("hello", {"v": 1, "client": "cli"})
            added = await cli.request("add", {"target": URL, "frames": "none"})
            assert added["ok"]
            job = added["result"]["job"]
            assert added["result"]["existing"] is False
            assert job["key"] == "youtube:AbCdEfGhI_-"
            assert set(job) >= {"id", "key", "title", "url", "state", "step_progress", "step_label", "frames"}
            again = await cli.request("add", {"target": "https://youtu.be/AbCdEfGhI_-"})
            assert again["result"]["existing"] is True
            assert again["result"]["job"]["id"] == job["id"]

            # Подписчик видит job.updated этого задания вплоть до done.
            seen: list[str] = []
            while "done" not in seen:
                ev = await watcher.read()
                assert set(ev) == {"event", "data"}
                if ev["event"] == "job.updated" and ev["data"]["id"] == job["id"]:
                    seen.append(ev["data"]["state"])
            assert seen[0] == "queued"

            status = await cli.request("status")
            assert status["result"]["jobs"][0]["state"] == "done"
            assert status["result"]["jobs"][0]["duration"] == 3.0
            assert status["result"]["queue"]["paused"] is False

            # forget: нет id — BAD_REQUEST, чужой — NOT_FOUND, готовое — убрано, подписчик получает job.removed.
            assert (await cli.request("forget", {}))["error"]["code"] == "BAD_REQUEST"
            assert (await cli.request("forget", {"job": 999}))["error"]["code"] == "NOT_FOUND"
            assert (await cli.request("forget", {"job": job["id"]}))["result"] == {}
            removed = None
            while removed is None:
                ev = await watcher.read()
                if ev["event"] == "job.removed":
                    removed = ev["data"]
            assert removed == {"id": job["id"]}
            assert (await cli.request("status"))["result"]["jobs"] == []

    asyncio.run(go())


def test_protocol_errors(short_root: Path) -> None:
    async def go() -> None:
        async with running(short_root) as (paths, _):
            c = await connect(paths)
            first = await c.request("status")
            assert first["error"]["code"] == "BAD_REQUEST"  # до hello — ошибка и закрытие
            assert await c.reader.readline() == b""

            c = await connect(paths)
            bad = await c.request("hello", {"v": 2})
            assert (bad["id"], bad["ok"], bad["error"]["code"]) == (1, False, "VERSION")
            assert await c.reader.readline() == b""

            c = await connect(paths)
            await c.request("hello", {"v": 1})
            await c.send(b"{not json\n")
            assert (await c.read())["error"]["code"] == "BAD_REQUEST"
            assert (await c.request("nope"))["error"]["code"] == "UNSUPPORTED"  # операции нет — не «плохой запрос»
            assert (await c.request("status"))["ok"]  # соединение живо после неизвестной операции
            assert (await c.request("krisp_space"))["error"]["code"] == "UNSUPPORTED"
            assert (await c.request("add", {"target": "https://example.org/x"}))["error"]["code"] == "NOT_ALLOWED"
            bad_lang = await c.request("add", {"target": "https://youtu.be/AbCdEfGhI_-", "lang": "english"})
            assert bad_lang["error"]["code"] == "BAD_REQUEST"
            assert (await c.request("add", {"target": "https://youtu.be/AbCdEfGhI_-", "lang": 5}))["error"][
                "code"
            ] == "BAD_REQUEST"
            de = await c.request("add", {"target": "https://youtu.be/AbCdEfGhI_-", "lang": "de-AT"})
            assert de["result"]["job"]["lang"] == "de"
            assert de["result"]["job"]["keep_media"] is False
            bad_keep = await c.request("add", {"target": "https://youtu.be/BbCdEfGhI_-", "keep_media": "yes"})
            assert bad_keep["error"]["code"] == "BAD_REQUEST"
            keep = await c.request("add", {"target": "https://youtu.be/BbCdEfGhI_-", "keep_media": True})
            assert keep["result"]["job"]["keep_media"] is True
            assert (await c.request("cancel", {"job": 999}))["error"]["code"] == "NOT_FOUND"
            assert (await c.request("cancel", {"job": "1"}))["error"]["code"] == "BAD_REQUEST"
            assert (await c.request("pause", {"reason": "nonsense"}))["error"]["code"] == "BAD_REQUEST"
            assert (await c.request("pause", {}))["ok"]
            assert (await c.request("status"))["result"]["queue"]["pause_reasons"] == ["user"]
            assert (await c.request("resume", {}))["ok"]

    asyncio.run(go())


@pytest.mark.parametrize(
    ("v", "hint"),
    [
        (2, "обновите службу"),  # клиент новее службы
        (0, "обновите клиент"),  # клиент старее `min_v`
        (1.9, "обновите клиент"),  # не целое: раньше `int(1.9)` проходило как 1
        (1.0, "обновите клиент"),
        (True, "обновите клиент"),  # bool — не версия
        ("1", "обновите клиент"),
        (None, "обновите клиент"),
    ],
)
def test_hello_version_window(short_root: Path, v: object, hint: str) -> None:
    async def go() -> None:
        async with running(short_root) as (paths, _):
            c = await connect(paths)
            bad = await c.request("hello", {"v": v})
            assert (bad["ok"], bad["error"]["code"]) == (False, "VERSION")
            assert hint in bad["error"]["message"]
            assert await c.reader.readline() == b""

    asyncio.run(go())


def test_internal_error_hides_exception_details(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Сбой обработчика: клиенту — короткое INTERNAL без repr исключения (пути, данные), подробности — в журнал."""

    async def go() -> None:
        async with running(short_root) as (paths, service):

            def boom() -> object:
                raise RuntimeError("/Users/someone/secret/path.db")

            monkeypatch.setattr(service, "status", boom)
            c = await connect(paths)
            await c.request("hello", {"v": 1})
            err = (await c.request("status"))["error"]
            assert err["code"] == "INTERNAL"
            assert "secret" not in err["message"] and "RuntimeError" not in err["message"]
            assert "status" in err["message"]

    asyncio.run(go())
    logged = capsys.readouterr()
    assert "сбой операции status" in logged.out
    assert "secret/path.db" in logged.err  # след исключения — в журнал службы (stderr под launchd — тот же файл)


class _Space:
    def probe(self, meeting_id: str) -> Msg:
        return {"ok": True}

    def space(self, limit_bytes: int | None) -> Msg:
        return {"used_bytes": 123, "meetings": 1, "limit_bytes": limit_bytes}


def test_krisp_space(short_root: Path) -> None:
    async def go() -> None:
        async with running(short_root, fakes=Fakes(krisp=_Space())) as (paths, _):
            c = await connect(paths)
            await c.request("hello", {"v": 1})
            res = await c.request("krisp_space")
            assert res["ok"]
            result = res["result"]
            assert isinstance(result.pop("checked"), str)
            assert result == {"used_bytes": 123, "meetings": 1, "limit_bytes": 10 * 1000**3}
            assert (await c.request("krisp_space", {"fresh": True}))["ok"]
            bad = await c.request("krisp_space", {"fresh": "да"})
            assert bad["error"]["code"] == "BAD_REQUEST"

    asyncio.run(go())


def test_second_server_refused_and_stale_socket_replaced(short_root: Path) -> None:
    async def go() -> None:
        async with running(short_root) as (paths, service):
            with pytest.raises(AlreadyRunning):
                await Server(service, paths).start()
        # Сокет от упавшей службы (файл есть, никто не слушает) заменяется.
        paths = Paths(home=short_root / "home", out_root=short_root / "out")
        paths.socket.touch()
        async with running(short_root) as (p, _):
            c = await connect(p)
            assert (await c.request("hello", {"v": 1}))["ok"]

    asyncio.run(go())


def test_socket_path_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MT_HOME", "/x/" + "a" * (SOCKET_PATH_MAX - len("/x//mt.sock")))
    ok = Paths.from_env()
    assert len(str(ok.socket)) == SOCKET_PATH_MAX
    ok.check_socket_path()
    monkeypatch.setenv("MT_HOME", "/x/" + "a" * (SOCKET_PATH_MAX - len("/x//mt.sock") + 1))
    with pytest.raises(ValueError, match="103"):
        Paths.from_env().check_socket_path()


def test_paths_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MT_HOME", raising=False)
    monkeypatch.delenv("MT_OUT", raising=False)
    p = Paths.from_env()
    assert p.socket.parts[-3:] == ("Application Support", "media-transcribe", "mt.sock")
    assert p.out_root.parts[-2:] == ("Documents", "media-transcribe")
    p = Paths.from_env({"MT_HOME": "/h", "MT_OUT": "/o"})
    assert (p.socket, p.db, p.out_root) == (Path("/h/mt.sock"), Path("/h/queue.sqlite3"), Path("/o"))
