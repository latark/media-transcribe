"""Вход в YouTube через мост (ADR 0006): cookies.txt, временный файл, `youtube_login`, кэш входа, причины сбоев.
Cookies и почты — синтетические (example.com); значения в логи и сообщения об ошибках не попадают."""

import asyncio
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from fakes import Fakes, QuietCtx, wait_for
from test_fetchers import BOT, YT, Run, checked, fail, ok
from test_socket import connect, running

from media_transcribe.adapters import fetchers as fx
from media_transcribe.adapters import subtitles, youtube_cookies
from media_transcribe.adapters.bridge import Bridge
from media_transcribe.adapters.store import SQLiteStore
from media_transcribe.adapters.youtube_cookies import YoutubeCookies
from media_transcribe.app.paths import Paths
from media_transcribe.app.ports import JSON, StepContext
from media_transcribe.app.service import YOUTUBE_EVERY, Service
from media_transcribe.core import errors as E
from media_transcribe.core import retry
from media_transcribe.core.errors import MTError
from media_transcribe.core.netscape import HEADER, netscape

VALUE_A = "syn-secret-value-123"
VALUE_B = "syn-other-value-456"


@pytest.fixture
def short_root() -> Iterator[Path]:
    root = Path(tempfile.mkdtemp(prefix="mt-"))  # короткий путь: сокет на macOS не длиннее 103 байт
    yield root
    shutil.rmtree(root, ignore_errors=True)


NO_LOGIN = "YouTube: нет входа — войдите в Chrome в профиле youtube"


def cookie(**kw: object) -> JSON:
    base: JSON = {
        "domain": ".youtube.com",
        "hostOnly": False,
        "path": "/",
        "secure": True,
        "httpOnly": False,
        "expirationDate": 1_900_000_000.5,
        "name": "SID",
        "value": VALUE_A,
    }
    return base | kw


class FakeTransport:
    """Хост моста: ответы по операциям; ошибка моста — `MTError` с кодом (как после `socket_call`)."""

    def __init__(self, login: object = None, cookies: object = None) -> None:
        self.login: object = login if login is not None else {"logged_in": True, "count": 2}
        self.cookies: object = (
            cookies if cookies is not None else {"logged_in": True, "cookies": [cookie(), cookie(name="HSID")]}
        )
        self.calls: list[str] = []

    def __call__(self, op: str, args: JSON, timeout: float) -> object:
        self.calls.append(op)
        res = self.login if op == "youtube.login" else self.cookies
        if isinstance(res, MTError):
            raise res
        return res


# --- cookies.txt ---


def test_netscape_format() -> None:
    text = netscape(
        [
            cookie(),
            cookie(domain="www.youtube.com", name="HostOnly", expirationDate=None, secure=False, path="/watch"),
            cookie(name="Http", httpOnly=True, value="a b=c"),
            cookie(name="Empty", value=""),
        ]
    )
    lines = text.splitlines()
    assert lines[0] == HEADER == "# Netscape HTTP Cookie File"
    assert text.endswith("\n")
    assert lines[2:] == [
        f".youtube.com\tTRUE\t/\tTRUE\t1900000000\tSID\t{VALUE_A}",
        "www.youtube.com\tFALSE\t/watch\tFALSE\t0\tHostOnly\t" + VALUE_A,
        "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1900000000\tHttp\ta b=c",
        ".youtube.com\tTRUE\t/\tTRUE\t1900000000\tEmpty\t",
    ]
    assert all(len(line.split("\t")) == 7 for line in lines[2:])


@pytest.mark.parametrize(
    "bad",
    [
        "не объект",
        cookie(domain=""),
        cookie(name="a\tb"),
        cookie(value=f"{VALUE_A}\n"),
        cookie(expirationDate="завтра"),
        cookie(expirationDate=-1),
        cookie(domain=5),
    ],
)
def test_netscape_rejects_bad_rows_without_leaking_values(bad: object) -> None:
    with pytest.raises(MTError) as e:
        netscape([cookie(), bad])
    assert e.value.code == E.SHAPE
    assert VALUE_A not in e.value.message and "cookie №2" in e.value.message


# --- временный файл ---


def test_file_is_0600_before_values_and_removed_after_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[int, int]] = []
    real = os.fdopen

    def spy(fd: int, *a: object, **kw: object) -> object:
        st = os.fstat(fd)
        seen.append((stat.S_IMODE(st.st_mode), st.st_size))  # права и размер ДО записи значений
        return cast(object, real(fd, *a, **kw))  # pyright: ignore[reportCallIssue,reportArgumentType]

    monkeypatch.setattr(youtube_cookies.os, "fdopen", spy)
    folder = tmp_path / "cookies-tmp"
    yt = YoutubeCookies(Bridge(FakeTransport()), folder)
    with yt.file() as path:
        assert path.parent == folder  # папка службы, не /tmp
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        text = path.read_text(encoding="utf-8")
        assert text.startswith(HEADER) and VALUE_A in text
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert seen == [(0o600, 0)]
    assert not path.exists()
    assert list(folder.iterdir()) == []


def test_file_removed_after_exception(tmp_path: Path) -> None:
    yt = YoutubeCookies(Bridge(FakeTransport()), tmp_path / "t")
    with pytest.raises(RuntimeError), yt.file() as path:
        assert path.exists()
        raise RuntimeError("yt-dlp упал")
    assert not path.exists()
    assert list((tmp_path / "t").iterdir()) == []


def test_file_removed_when_write_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(cookies: list[object]) -> str:
        raise MTError(E.SHAPE, "формат")

    monkeypatch.setattr(youtube_cookies, "netscape", boom)
    yt = YoutubeCookies(Bridge(FakeTransport()), tmp_path / "t")
    with pytest.raises(MTError), yt.file():
        pass
    assert not (tmp_path / "t").exists() or list((tmp_path / "t").iterdir()) == []


def test_stale_leftovers_are_swept_but_fresh_files_stay(tmp_path: Path) -> None:
    folder = tmp_path / "t"
    folder.mkdir()
    old, fresh, other = (
        (folder / f"{youtube_cookies.PREFIX}old.txt"),
        folder / f"{youtube_cookies.PREFIX}new.txt",
        folder / "x",
    )
    for p in (old, fresh, other):
        p.write_text("x", encoding="utf-8")
    ancient = old.stat().st_mtime - youtube_cookies.STALE_AFTER - 10
    os.utime(old, (ancient, ancient))
    os.utime(other, (ancient, ancient))
    with YoutubeCookies(Bridge(FakeTransport()), folder).file():
        pass
    assert not old.exists() and fresh.exists() and other.exists()


@pytest.mark.parametrize(
    "reply",
    [
        {"logged_in": False, "cookies": [cookie()]},
        {"logged_in": True, "cookies": []},
        {"logged_in": False, "cookies": []},
    ],
)
def test_logged_out_or_empty_is_not_logged_in(tmp_path: Path, reply: JSON) -> None:
    transport = FakeTransport(cookies=reply)
    yt = YoutubeCookies(Bridge(transport), tmp_path / "t")
    seen: list[bool] = []
    yt.observe(seen.append)
    with pytest.raises(MTError) as e, yt.file():
        pass
    assert (e.value.code, e.value.message) == (E.NOT_LOGGED_IN, NO_LOGIN)
    assert seen == [False]
    assert not (tmp_path / "t").exists()  # файл не создавался


@pytest.mark.parametrize(
    "code", [E.NO_BRIDGE, E.AMBIGUOUS_PROFILE, E.PROFILE_NOT_RUNNING, E.WRONG_PROFILE, E.NOT_LOGGED_IN]
)
def test_bridge_errors_keep_their_codes(tmp_path: Path, code: str) -> None:
    yt = YoutubeCookies(Bridge(FakeTransport(cookies=MTError(code, "мост"))), tmp_path / "t")
    with pytest.raises(MTError) as e, yt.file():
        pass
    assert e.value.code == code


@pytest.mark.parametrize("reply", ["строка", {"logged_in": True}, {"cookies": []}, {"logged_in": "да", "cookies": []}])
def test_bad_bridge_shape(tmp_path: Path, reply: object) -> None:
    yt = YoutubeCookies(Bridge(FakeTransport(cookies=reply)), tmp_path / "t")
    with pytest.raises(MTError) as e, yt.file():
        pass
    assert e.value.code == E.SHAPE


def test_logged_in_notifies_observers_true(tmp_path: Path) -> None:
    yt = YoutubeCookies(Bridge(FakeTransport()), tmp_path / "t")
    seen: list[bool] = []
    yt.observe(seen.append)
    with yt.file():
        pass
    assert seen == [True]


# --- yt-dlp: гость, потом cookies из моста ---


def test_guest_does_not_call_bridge(tmp_path: Path) -> None:
    transport = FakeTransport()
    yt = YoutubeCookies(Bridge(transport), tmp_path / "t")
    run = Run(ok('{"title": "Т"}'))
    assert fx.YtDlpMedia(run, checked, yt.file).probe(YT, QuietCtx()).title == "Т"
    assert transport.calls == []
    assert not (tmp_path / "t").exists()


def test_login_required_goes_to_bridge_then_cookies_flag(tmp_path: Path) -> None:
    transport = FakeTransport()
    folder = tmp_path / "t"
    yt = YoutubeCookies(Bridge(transport), folder)
    inside: list[tuple[bool, str]] = []

    class Spy(Run):
        def __call__(self, cmd: list[str], ctx: StepContext, timeout: float) -> subprocess.CompletedProcess[str]:
            if "--cookies" in cmd:
                path = Path(cmd[cmd.index("--cookies") + 1])
                inside.append((path.is_file(), path.read_text(encoding="utf-8")))
                assert VALUE_A not in " ".join(cmd)  # в командной строке — только путь
            return super().__call__(cmd, ctx, timeout)

    run = Spy(fail(BOT), fail(BOT), ok('{"title": "Т"}'))
    p = fx.YtDlpMedia(run, checked, yt.file).probe(YT, QuietCtx())
    assert p.title == "Т"
    assert transport.calls == ["youtube.cookies"]
    assert len(inside) == 1 and inside[0][0] and VALUE_A in inside[0][1]
    assert list(folder.iterdir()) == []  # после захода файла нет


def test_subtitles_login_flow_and_file_cleanup_on_ytdlp_crash(tmp_path: Path) -> None:
    transport = FakeTransport()
    folder = tmp_path / "t"
    yt = YoutubeCookies(Bridge(transport), folder)
    calls: list[list[str]] = []

    def crashing(cmd: list[str]) -> object:
        calls.append(cmd)
        if "--cookies" in cmd:
            raise RuntimeError("yt-dlp упал")
        return fail(BOT)

    with pytest.raises(RuntimeError):
        subtitles.YtDlpSubtitles(crashing, yt.file).subtitles(YT, False, QuietCtx())  # pyright: ignore[reportArgumentType]
    assert len(calls) == 3 and transport.calls == ["youtube.cookies"]
    assert list(folder.iterdir()) == []


def test_no_cookie_values_in_logs_output_or_messages(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    folder = tmp_path / "t"
    transport = FakeTransport(
        cookies={"logged_in": True, "cookies": [cookie(value=VALUE_A), cookie(name="B", value=VALUE_B)]}
    )
    yt = YoutubeCookies(Bridge(transport), folder)
    cmds: list[list[str]] = []

    class Spy(Run):
        def __call__(self, cmd: list[str], ctx: StepContext, timeout: float) -> subprocess.CompletedProcess[str]:
            cmds.append(cmd)
            return super().__call__(cmd, ctx, timeout)

    run = Spy(fail(BOT), fail(BOT), fail(BOT))  # и с cookies вход не принят — ошибка с текстом yt-dlp
    with pytest.raises(MTError) as e:
        fx.YtDlpMedia(run, checked, yt.file).probe(YT, QuietCtx())
    out = capsys.readouterr()
    everything = " ".join([caplog.text, out.out, out.err, e.value.message, *(" ".join(c) for c in cmds)])
    assert VALUE_A not in everything and VALUE_B not in everything
    assert e.value.code == E.NOT_LOGGED_IN


# --- служба: youtube_login и кэш ---


class FakeYoutube:
    """Порт `YoutubeOps`: ответ или ошибка моста, счётчик вызовов, подписчик."""

    def __init__(self, reply: JSON | MTError | None = None) -> None:
        self.reply: JSON | MTError = reply or {"logged_in": True, "count": 1}
        self.calls = 0
        self.listener: Callable[[bool], None] | None = None

    def login(self) -> JSON:
        self.calls += 1
        if isinstance(self.reply, MTError):
            raise self.reply
        return self.reply

    def observe(self, listener: Callable[[bool], None]) -> None:
        self.listener = listener

    def observe_launch(self, listener: Callable[[bool], None]) -> None:
        pass


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def make(tmp_path: Path, yt: FakeYoutube, clock: Clock | None = None) -> Service:
    paths = Paths(home=tmp_path / "home", out_root=tmp_path / "out")
    paths.ensure_home()
    ports = replace(Fakes().ports, youtube=yt)
    return Service(SQLiteStore(paths.db), ports, paths, clock=clock or Clock())


def test_queue_view_before_any_check(tmp_path: Path) -> None:
    assert make(tmp_path, FakeYoutube()).queue_view()["youtube"] == {"logged_in": None, "reason": None}


@pytest.mark.parametrize(
    ("reply", "logged_in", "reason"),
    [
        ({"logged_in": True, "count": 3}, True, None),
        ({"logged_in": False, "count": 0}, False, NO_LOGIN),
    ],
)
def test_youtube_login_result_and_cache(tmp_path: Path, reply: JSON, logged_in: bool, reason: str | None) -> None:
    service = make(tmp_path, FakeYoutube(reply))
    res = asyncio.run(service.youtube_login())
    assert res == {"logged_in": logged_in, "reason": reason}
    view = service.queue_view()["youtube"]
    assert (view["logged_in"], view["reason"]) == (logged_in, reason)
    assert isinstance(view["checked"], str)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (E.PROFILE_NOT_RUNNING, "Откройте Chrome в профиле youtube"),
        (E.AMBIGUOUS_PROFILE, "Мост: модуль youtube не привязан к профилю"),
        (E.WRONG_PROFILE, "Мост: модуль youtube не привязан к профилю"),
        (E.NO_BRIDGE, "Chrome не запущен или мост не установлен"),
        (E.NETWORK, "Не удалось проверить вход: ошибка моста"),
    ],
)
def test_bridge_error_gives_null_and_reason(tmp_path: Path, code: str, reason: str) -> None:
    service = make(tmp_path, FakeYoutube(MTError(code, "мост")))
    res = asyncio.run(service.youtube_login())
    assert res == {"logged_in": None, "reason": reason}
    assert service.queue_view()["youtube"]["logged_in"] is None
    assert service.queue_view()["youtube"]["reason"] == reason
    assert retry.youtube_reason(code) == reason


def test_youtube_login_without_adapter_is_unsupported(tmp_path: Path) -> None:
    paths = Paths(home=tmp_path / "home", out_root=tmp_path / "out")
    paths.ensure_home()
    service = Service(SQLiteStore(paths.db), Fakes().ports, paths)
    with pytest.raises(MTError) as e:
        asyncio.run(service.youtube_login())
    assert e.value.code == E.UNSUPPORTED


def test_cache_not_more_often_than_30_minutes_and_explicit_call_refreshes(tmp_path: Path) -> None:
    clock = Clock()
    yt = FakeYoutube()
    service = make(tmp_path, yt, clock)
    assert YOUTUBE_EVERY == 2 * 60 * 60
    assert service._youtube_due() == 0  # pyright: ignore[reportPrivateUsage]  # кэша нет — пора
    asyncio.run(service.youtube_login())
    assert yt.calls == 1
    clock.now += YOUTUBE_EVERY - 1
    assert service._youtube_due() > 0  # pyright: ignore[reportPrivateUsage]  # ещё рано: мост не трогаем
    clock.now += 1
    assert service._youtube_due() == 0  # pyright: ignore[reportPrivateUsage]
    asyncio.run(service.youtube_login())  # явный вызов — сразу, без ожидания срока
    assert yt.calls == 2
    clock.now += 5
    asyncio.run(service.youtube_login())
    assert yt.calls == 3


def test_prober_asks_bridge_once_per_30_minutes(tmp_path: Path) -> None:
    clock = Clock()
    yt = FakeYoutube()
    service = make(tmp_path, yt, clock)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(service.run(stop))
        await wait_for(lambda: yt.calls >= 1)
        first = yt.calls
        await asyncio.sleep(0.3)  # «второй проверки нет» — отрицательное условие: даём циклу несколько оборотов
        assert yt.calls == first == 1  # сразу после первой проверки второй нет
        stop.set()
        await task

    asyncio.run(go())


def test_not_logged_in_from_cookies_resets_cache_and_success_sets_it(tmp_path: Path) -> None:
    """Ответ моста о входе при заходе yt-dlp (поток шага) обновляет кэш: нет входа — False и причина, вход — True."""
    yt = FakeYoutube()
    service = make(tmp_path, yt)

    async def go() -> None:
        await service.youtube_login()  # цикл известен службе
        assert service.queue_view()["youtube"]["logged_in"] is True
        assert yt.listener is not None
        t = threading.Thread(target=yt.listener, args=(False,))
        t.start()
        t.join()
        await wait_for(lambda: service.queue_view()["youtube"]["logged_in"] is False)
        view = service.queue_view()["youtube"]
        assert (view["logged_in"], view["reason"]) == (False, NO_LOGIN)
        t = threading.Thread(target=yt.listener, args=(True,))
        t.start()
        t.join()
        await wait_for(lambda: service.queue_view()["youtube"]["logged_in"] is True)
        assert service.queue_view()["youtube"]["logged_in"] is True
        assert service.queue_view()["youtube"]["reason"] is None

    asyncio.run(go())


# --- сокет ---


def test_socket_youtube_login_and_removed_ops(short_root: Path) -> None:
    async def go() -> None:
        ports = replace(Fakes().ports, youtube=FakeYoutube({"logged_in": False, "count": 0}))
        async with running(short_root, ports=ports) as (paths, _):
            c = await connect(paths)
            await c.request("hello", {"v": 1})
            res = await c.request("youtube_login")
            assert res["result"] == {"logged_in": False, "reason": NO_LOGIN}
            status = (await c.request("status"))["result"]["queue"]["youtube"]
            assert status["logged_in"] is False
            gone = await c.request("chrome_profiles")  # операция убрана
            assert gone["error"]["code"] == E.UNSUPPORTED  # неизвестная операция — UNSUPPORTED (протокол, п. 1)
            got = (await c.request("settings_get"))["result"]
            assert "youtube_chrome_profile" not in got
            rejected = await c.request("settings_set", {"key": "youtube_chrome_profile", "value": "Default"})
            assert rejected["error"]["code"] == E.BAD_REQUEST

    asyncio.run(go())


def test_socket_youtube_login_unsupported_without_adapter(short_root: Path) -> None:
    async def go() -> None:
        async with running(short_root) as (paths, _):
            c = await connect(paths)
            await c.request("hello", {"v": 1})
            assert (await c.request("youtube_login"))["error"]["code"] == E.UNSUPPORTED

    asyncio.run(go())


# --- мост: формы ответов ---


def test_bridge_login_shape() -> None:
    assert Bridge(FakeTransport(login={"logged_in": False, "count": 0})).youtube_login()["logged_in"] is False
    for bad in ("x", {"count": 1}, {"logged_in": 1}):
        with pytest.raises(MTError) as e:
            Bridge(FakeTransport(login=bad)).youtube_login()
        assert e.value.code == E.SHAPE
