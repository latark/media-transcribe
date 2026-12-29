"""Контракт протокола: примеры в `tests/fixtures/protocol/*.json` — единственный источник формы запросов и ответов.

Этот тест гонит настоящий `socket_server` с фейковой службой по запросам из фикстуры и сверяет форму ответов и
событий; приложение на Swift декодирует те же файлы (`app/Tests/.../ProtocolFixturesTests.swift`). Меняется
протокол — меняется фикстура, и красным становится тот, кто разошёлся.

Форма: у ответа есть все ключи примера, типы значений те же (`null` в примере — значение любого типа, у списка
сверяется каждый элемент с первым элементом примера, `int` годится за `float`). Лишние ключи в ответе не ошибка:
клиенты их пропускают.
"""

import asyncio
import json
import shutil
import tempfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from fakes import Fakes, FakeUpdates
from test_socket import Conn, Msg, connect, running

from media_transcribe import __version__
from media_transcribe.adapters import socket_server
from media_transcribe.core import errors as E
from media_transcribe.core import protocol
from media_transcribe.core.errors import MTError

FIXTURES = Path(__file__).parent / "fixtures" / "protocol"
URL = "https://www.youtube.com/watch?v=AbCdEfGhI_-"
OTHER_URL = "https://www.youtube.com/watch?v=BbCdEfGhI_-"
THIRD_URL = "https://www.youtube.com/watch?v=CbCdEfGhI_-"
MEETING = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def short_root() -> Iterator[Path]:
    root = Path(tempfile.mkdtemp(prefix="mt-"))  # путь сокета на macOS не длиннее 103 байт
    yield root
    shutil.rmtree(root, ignore_errors=True)


def load(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def shape_problems(want: Any, got: Any, path: str = "$") -> list[str]:  # noqa: PLR0911 — по ветке на тип примера
    """Чем форма ответа расходится с примером (пусто — совпала)."""
    if want is None:
        return []
    if isinstance(want, bool):
        return [] if isinstance(got, bool) else [f"{path}: нужен bool, пришло {got!r}"]
    if isinstance(want, int | float):
        ok = isinstance(got, int | float) and not isinstance(got, bool)
        return [] if ok else [f"{path}: нужно число, пришло {got!r}"]
    if isinstance(want, str):
        return [] if isinstance(got, str) else [f"{path}: нужна строка, пришло {got!r}"]
    if isinstance(want, list):
        if not isinstance(got, list):
            return [f"{path}: нужен список, пришло {got!r}"]
        items = cast(list[Any], got)
        sample = cast(list[Any], want)
        if not sample:
            return []
        return [p for i, item in enumerate(items) for p in shape_problems(sample[0], item, f"{path}[{i}]")]
    if not isinstance(got, dict):
        return [f"{path}: нужен объект, пришло {got!r}"]
    problems: list[str] = []
    have = cast(dict[str, Any], got)
    for key, value in cast(dict[str, Any], want).items():
        if key not in have:
            problems.append(f"{path}.{key}: ключа нет в ответе")
        else:
            problems += shape_problems(value, have[key], f"{path}.{key}")
    return problems


def check_response(example: Msg, got: Msg) -> None:
    assert set(got) == {"id", "ok", *(k for k in ("result", "error") if k in got)}
    assert got["ok"] is example["response"]["ok"], got
    if got["ok"]:
        assert shape_problems(example["response"]["result"], got["result"], "result") == []
    else:
        assert got["error"]["code"] == example["response"]["error"]["code"], got
        assert shape_problems(example["response"]["error"], got["error"], "error") == []


def with_job(args: Msg, job_id: int) -> Msg:
    return {**args, "job": job_id} if "job" in args else args


class _Krisp:
    def probe(self, meeting_id: str) -> Msg:
        return {"ok": True}

    def space(self, limit_bytes: int | None) -> Msg:
        return {"used_bytes": 123, "meetings": 1, "limit_bytes": limit_bytes}


class _Youtube:
    def login(self) -> Msg:
        return {"logged_in": True, "count": 1}

    def observe(self, listener: Any) -> None:
        pass

    def observe_launch(self, listener: Any) -> None:
        pass


async def _state(c: Conn, job_id: int, want: str, *, reason: str | None = None) -> Msg:
    """Ждёт, пока задание не станет `want` (с `pause_reason`, если задан)."""
    for _ in range(1000):
        jobs = {j["id"]: j for j in (await c.request("status"))["result"]["jobs"]}
        job = jobs.get(job_id)
        if job and job["state"] == want and (reason is None or job["pause_reason"] == reason):
            return cast(Msg, job)
        await asyncio.sleep(0.01)
    raise AssertionError(f"задание {job_id} не стало {want}")


def test_fixtures_cover_every_operation() -> None:
    """У каждой операции службы есть пример, и каждый пример — об операции службы."""
    ops = {load(p.stem)["request"]["op"] for p in FIXTURES.glob("*.json") if "request" in load(p.stem)}
    handled = set(socket_server._HANDLERS) | {"hello"}  # pyright: ignore[reportPrivateUsage]
    assert handled <= ops, f"нет примеров: {sorted(handled - ops)}"
    assert ops <= handled | {"nope"}, f"пример про несуществующую операцию: {sorted(ops - handled - {'nope'})}"


def test_hello_example_matches_protocol_constants() -> None:
    result = load("hello")["response"]["result"]
    assert (result["v"], result["min_v"], result["caps"]) == (
        protocol.VERSION,
        protocol.MIN_VERSION,
        list(protocol.CAPS),
    )


def test_shape_matcher_notices_drift() -> None:
    """Сам сверщик не молчит: нет ключа, не тот тип, не тот элемент списка."""
    assert shape_problems({"a": 1, "b": [{"c": "x"}], "d": None}, {"a": 2.5, "b": [{"c": "y"}], "d": 5}) == []
    assert shape_problems({"a": 1}, {}) == ["$.a: ключа нет в ответе"]
    assert shape_problems({"a": 1}, {"a": "1"})
    assert shape_problems({"a": True}, {"a": 1})
    assert shape_problems({"b": [{"c": "x"}]}, {"b": [{"c": 5}]})
    assert shape_problems({"a": 1}, {"a": True})


def test_service_answers_in_fixture_shape(short_root: Path) -> None:  # noqa: PLR0915 — один сценарий по всем операциям
    fakes = Fakes(krisp=_Krisp())
    fakes.fail["probe"] = [MTError(E.UNAVAILABLE, "недоступно")]  # первое задание — dead: нужен пример retry
    ports = replace(fakes.ports, youtube=_Youtube(), updates=FakeUpdates())

    async def call(c: Conn, name: str, job_id: int = 0, args: Msg | None = None) -> Msg:
        example = load(name)
        reply = await c.request(example["request"]["op"], args or with_job(example["request"]["args"], job_id))
        check_response(example, reply)
        return reply

    async def go() -> None:
        async with running(short_root, workers=True, ports=ports) as (paths, _):
            watcher = await connect(paths)
            await call_hello(watcher)
            await call(watcher, "subscribe")

            c = await connect(paths)
            await call_hello(c)
            first = (await call(c, "add"))["result"]["job"]["id"]
            await _state(c, first, "dead")
            await call(c, "retry", first)
            await _state(c, first, "done")
            await call(c, "status")
            # Заново с `check`: запись уже есть в реестре.
            already = await call(c, "add_already")
            assert already["result"]["already"]["match"] == "key"

            # Другая запись с тем же названием и длительностью: служба ждёт решения.
            other = (await c.request("add", {"target": OTHER_URL, "frames": "none", "check": True}))["result"]["job"]
            await _state(c, other["id"], "paused", reason="duplicate")
            await call(c, "decide", other["id"])
            await _state(c, other["id"], "done")

            # Очередь на паузе: третья запись остаётся в очереди, её отменяем.
            await call(c, "pause")
            third = (await c.request("add", {"target": THIRD_URL, "frames": "none"}))["result"]["job"]["id"]
            await call(c, "cancel", third)
            await call(c, "resume")

            await call(c, "speakers", first)
            await call(c, "show", first)
            await call(c, "open", first)
            await call(c, "forget", first)

            await call(c, "krisp_space")
            await call(c, "krisp_probe")
            await call(c, "youtube_login")
            await call(c, "update_check")
            await call(c, "update")
            await call(c, "settings_set")
            await call(c, "settings_get")

            await check_events(watcher)
            await check_errors(paths)

    async def call_hello(c: Conn) -> None:
        example = load("hello")
        reply = await c.request("hello", example["request"]["args"])
        check_response(example, reply)
        assert reply["result"]["server"] == __version__

    async def check_events(watcher: Conn) -> None:
        wanted = {e["event"]["event"]: e["event"] for e in load("events")["events"]}
        seen: set[str] = set()
        while not {"job.updated", "queue.updated", "job.removed"} <= seen:
            ev = await watcher.read()
            name = ev["event"]
            if name in wanted and name not in seen:
                assert set(ev) == {"event", "data"}
                want = wanted[name]["data"]
                if name == "alert" and "job" not in ev["data"]:  # `job` у alert необязателен
                    want = {k: v for k, v in want.items() if k != "job"}
                assert shape_problems(want, ev["data"], name) == []
                seen.add(name)

    async def check_errors(paths: Any) -> None:
        for example in load("errors")["errors"]:
            c = await connect(paths)
            req = example["request"]
            if req["op"] != "hello":
                await call_hello(c)
            reply = await c.request(req["op"], req["args"])
            check_response(example, reply)

    asyncio.run(go())
