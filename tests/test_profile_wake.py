"""Служба сама открывает профиль Chrome для YouTube (ADR 0006, «Запуск профиля»): `ProfileWake`, запуск через
`open` (подменён — настоящий Chrome тесты не запускают), причины для меню, ход проверки в `queue.youtube.busy`.
Почты — синтетические (example.com)."""

import asyncio
import json
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import Fakes, wait_for
from test_youtube_bridge import Clock, FakeTransport

from media_transcribe.adapters import chrome_profile
from media_transcribe.adapters.bridge import Bridge
from media_transcribe.adapters.chrome_profile import ChromeProfileLauncher, launch_command
from media_transcribe.adapters.store import SQLiteStore
from media_transcribe.adapters.youtube_cookies import YoutubeCookies
from media_transcribe.app.paths import Paths
from media_transcribe.app.profile_wake import LAUNCH_EVERY, WAIT, ProfileLaunchError, ProfileWake
from media_transcribe.app.service import Service
from media_transcribe.core import errors as E
from media_transcribe.core import retry
from media_transcribe.core.errors import MTError

EMAIL = "yt-profile@example.com"
NOT_RUNNING = MTError(E.PROFILE_NOT_RUNNING, "мост youtube.login: профиль не запущен")


class FakeLauncher:
    """Порт `ProfileLauncher`: считает запуски; после запуска мост «видит» профиль через `appears_after` запросов."""

    def __init__(self, error: ProfileLaunchError | None = None) -> None:
        self.launches = 0
        self.error = error

    def launch(self) -> None:
        self.launches += 1
        if self.error is not None:
            raise self.error


class Bridgeish:
    """Ответы моста по очереди: профиль не запущен, пока не открыт; после запуска — через `lag` запросов."""

    def __init__(self, launcher: FakeLauncher, lag: int = 1, other: MTError | None = None) -> None:
        self.launcher = launcher
        self.lag = lag
        self.other = other
        self.calls = 0
        self._seen_after_launch = 0

    def __call__(self) -> str:
        self.calls += 1
        if self.other is not None:
            raise self.other
        if self.launcher.launches == 0:
            raise NOT_RUNNING
        self._seen_after_launch += 1
        if self._seen_after_launch < self.lag:
            raise NOT_RUNNING
        return "ответ"


class Ticks:
    """Часы и сон для `ProfileWake`: сон двигает часы, настоящего ожидания нет."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s


def wake(launcher: FakeLauncher, ticks: Ticks) -> ProfileWake:
    return ProfileWake(launcher, clock=ticks.clock, sleep=ticks.sleep)


# --- ProfileWake ---


def test_launches_once_and_repeats_request() -> None:
    launcher, ticks = FakeLauncher(), Ticks()
    w = wake(launcher, ticks)
    events: list[bool] = []
    w.observe(events.append)
    bridge = Bridgeish(launcher, lag=1)
    assert w.call(bridge) == "ответ"
    assert launcher.launches == 1
    assert bridge.calls == 2  # первый — «не запущен», после запуска — повтор
    assert events == [True, False]


def test_waits_for_registration_then_succeeds() -> None:
    launcher, ticks = FakeLauncher(), Ticks()
    bridge = Bridgeish(launcher, lag=4)  # профиль появился в мосте на 4-м запросе после запуска
    assert wake(launcher, ticks).call(bridge) == "ответ"
    assert launcher.launches == 1 and bridge.calls == 5
    assert sum(ticks.slept) < WAIT


def test_not_seen_within_wait_gives_reason() -> None:
    launcher, ticks = FakeLauncher(), Ticks()
    bridge = Bridgeish(launcher, lag=10_000)
    w = wake(launcher, ticks)
    events: list[bool] = []
    w.observe(events.append)
    with pytest.raises(ProfileLaunchError) as e:
        w.call(bridge)
    assert e.value.code == E.PROFILE_NOT_RUNNING
    assert e.value.message == retry.YOUTUBE_LAUNCH_NOT_SEEN.format(seconds=20)
    assert WAIT <= sum(ticks.slept) <= WAIT + 1.0  # ждём около 20 с, не бесконечно
    assert launcher.launches == 1
    assert events == [True, False]


def test_no_second_launch_within_interval() -> None:
    launcher, ticks = FakeLauncher(), Ticks()
    w = wake(launcher, ticks)
    with pytest.raises(ProfileLaunchError):
        w.call(Bridgeish(launcher, lag=10_000))
    ticks.now += 60
    again = Bridgeish(launcher, lag=10_000)
    with pytest.raises(ProfileLaunchError) as e:
        w.call(again)
    assert launcher.launches == 1  # Chrome второй раз не запускали
    assert again.calls == 2  # запрос и один повтор без запуска
    assert e.value.message == retry.YOUTUBE_LAUNCH_THROTTLED.format(minutes=9)
    ticks.now += LAUNCH_EVERY
    with pytest.raises(ProfileLaunchError):
        w.call(Bridgeish(launcher, lag=10_000))
    assert launcher.launches == 2  # интервал прошёл — можно снова


def test_within_interval_profile_already_up_answers() -> None:
    launcher, ticks = FakeLauncher(), Ticks()
    w = wake(launcher, ticks)
    assert w.call(Bridgeish(launcher)) == "ответ"
    ticks.now += 30
    racer = Bridgeish(launcher, lag=2)  # первый ответ — «не запущен», повтор — уже есть
    assert w.call(racer) == "ответ"
    assert launcher.launches == 1


def test_launch_failure_gives_reason_and_counts_for_interval() -> None:
    launcher, ticks = FakeLauncher(ProfileLaunchError(retry.YOUTUBE_LAUNCH_FAILED.format(why="open вернул 1"))), Ticks()
    w = wake(launcher, ticks)
    with pytest.raises(ProfileLaunchError) as e:
        w.call(Bridgeish(launcher, lag=10_000))
    assert e.value.message == "Не удалось открыть Chrome в профиле youtube: open вернул 1"
    ticks.now += 5
    with pytest.raises(ProfileLaunchError) as e:
        w.call(Bridgeish(launcher, lag=10_000))
    assert e.value.message == retry.YOUTUBE_LAUNCH_THROTTLED.format(minutes=10)
    assert launcher.launches == 1  # неудачный запуск тоже держит интервал: нет цикла запусков


@pytest.mark.parametrize(
    "code", [E.NO_BRIDGE, E.AMBIGUOUS_PROFILE, E.WRONG_PROFILE, E.NOT_LOGGED_IN, E.NETWORK, E.SHAPE]
)
def test_other_bridge_errors_do_not_launch(code: str) -> None:
    launcher, ticks = FakeLauncher(), Ticks()
    bridge = Bridgeish(launcher, other=MTError(code, "мост"))
    with pytest.raises(MTError) as e:
        wake(launcher, ticks).call(bridge)
    assert e.value.code == code and not isinstance(e.value, ProfileLaunchError)
    assert launcher.launches == 0 and bridge.calls == 1 and ticks.slept == []


def test_success_first_time_does_not_launch() -> None:
    launcher, ticks = FakeLauncher(), Ticks()
    assert wake(launcher, ticks).call(lambda: 1) == 1
    assert launcher.launches == 0


def test_concurrent_callers_launch_once() -> None:
    launcher = FakeLauncher()
    gate = threading.Event()

    class Slow(FakeLauncher):
        def launch(self) -> None:
            launcher.launches += 1
            gate.wait(2)

    w = ProfileWake(Slow(), poll=0.01, wait=2.0)
    results: list[str] = []
    threads = [threading.Thread(target=lambda: results.append(w.call(Bridgeish(launcher)))) for _ in range(3)]
    for t in threads:
        t.start()
    gate.set()
    for t in threads:
        t.join(5)
    assert results == ["ответ"] * 3
    assert launcher.launches == 1


# --- адаптер: какой профиль и какая команда ---


def write_config(path: Path, bind: object) -> Path:
    path.write_text(json.dumps({"bind": {"krisp": "main@example.com", "youtube": bind}, "default": None}), "utf-8")
    return path


class Runs:
    def __init__(self, rc: int = 0, stderr: str = "", exc: BaseException | None = None) -> None:
        self.cmds: list[list[str]] = []
        self.rc, self.stderr, self.exc = rc, stderr, exc

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.cmds.append(cmd)
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(cmd, self.rc, "", self.stderr)


def test_launch_command_by_profile_email(tmp_path: Path) -> None:
    runs = Runs()
    ChromeProfileLauncher(runs, write_config(tmp_path / "p.json", EMAIL)).launch()
    assert runs.cmds == [
        ["open", "-g", "-na", "Google Chrome", "--args", f"--profile-email={EMAIL}", "--no-startup-window"]
    ]
    assert launch_command("Google Chrome", EMAIL) == runs.cmds[0]
    assert "osascript" not in " ".join(runs.cmds[0])


def test_config_path_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = write_config(tmp_path / "env.json", EMAIL)
    monkeypatch.setenv("BRIDGE_CONFIG", str(cfg))
    assert chrome_profile.config_path() == cfg
    assert ChromeProfileLauncher(Runs()).email() == EMAIL


@pytest.mark.parametrize(
    ("bind", "reason"),
    [
        ("youtube", retry.YOUTUBE_LAUNCH_NO_EMAIL),  # метка
        ("9d8baeb0cab12242", retry.YOUTUBE_LAUNCH_NO_EMAIL),  # install_id
        ("-x@example.com", retry.YOUTUBE_LAUNCH_NO_EMAIL),  # не похоже на почту и не флаг
        ("", "Мост: модуль youtube не привязан к профилю"),
        (None, "Мост: модуль youtube не привязан к профилю"),
    ],
)
def test_bind_without_email_gives_reason_without_launch(tmp_path: Path, bind: object, reason: str) -> None:
    runs = Runs()
    with pytest.raises(ProfileLaunchError) as e:
        ChromeProfileLauncher(runs, write_config(tmp_path / "p.json", bind)).launch()
    assert e.value.message == reason
    assert runs.cmds == []


def test_missing_or_broken_config(tmp_path: Path) -> None:
    runs = Runs()
    with pytest.raises(ProfileLaunchError):
        ChromeProfileLauncher(runs, tmp_path / "нет.json").launch()
    broken = tmp_path / "b.json"
    broken.write_text("{", "utf-8")
    with pytest.raises(ProfileLaunchError):
        ChromeProfileLauncher(runs, broken).launch()
    assert runs.cmds == []


@pytest.mark.parametrize(
    ("runs", "why"),
    [
        (
            Runs(rc=1, stderr="LSOpenURLsWithRole() failed with error -10810"),
            "open вернул 1: LSOpenURLsWithRole() failed",
        ),
        (Runs(exc=FileNotFoundError(2, "No such file or directory")), "open не запустился (No such file or directory)"),
        (Runs(exc=subprocess.TimeoutExpired(["open"], 30)), "open не ответил за 30 с"),
    ],
)
def test_open_failure_gives_reason(tmp_path: Path, runs: Runs, why: str) -> None:
    with pytest.raises(ProfileLaunchError) as e:
        ChromeProfileLauncher(runs, write_config(tmp_path / "p.json", EMAIL)).launch()
    assert e.value.message.startswith("Не удалось открыть Chrome в профиле youtube: " + why)
    assert EMAIL not in e.value.message


def test_other_browser_is_not_launched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_BROWSER", "edge")
    runs = Runs()
    with pytest.raises(ProfileLaunchError):
        ChromeProfileLauncher(runs, write_config(tmp_path / "p.json", EMAIL)).launch()
    assert runs.cmds == []


def test_default_runner_is_guarded_in_tests(tmp_path: Path) -> None:
    """Страховка conftest: без своего `run` адаптер не дойдёт до настоящего `open`."""
    with pytest.raises(AssertionError):
        ChromeProfileLauncher(config=write_config(tmp_path / "p.json", EMAIL)).launch()


# --- cookies при скачивании и служба ---


class ProfileBridge(FakeTransport):
    """Мост: `PROFILE_NOT_RUNNING`, пока launcher не запускал профиль."""

    def __init__(self, launcher: FakeLauncher) -> None:
        super().__init__()
        self.launcher = launcher

    def __call__(self, op: str, args: dict[str, object], timeout: float) -> object:
        if self.launcher.launches == 0:
            self.calls.append(op)
            raise NOT_RUNNING
        return super().__call__(op, args, timeout)


def test_cookies_for_download_launch_profile(tmp_path: Path) -> None:
    launcher, ticks = FakeLauncher(), Ticks()
    transport = ProfileBridge(launcher)
    yt = YoutubeCookies(Bridge(transport), tmp_path / "t", wake(launcher, ticks))
    with yt.file() as path:
        assert path.is_file()
    assert launcher.launches == 1
    assert transport.calls == ["youtube.cookies", "youtube.cookies"]


def test_without_wake_error_goes_as_is(tmp_path: Path) -> None:
    launcher = FakeLauncher()
    yt = YoutubeCookies(Bridge(ProfileBridge(launcher)), tmp_path / "t")
    with pytest.raises(MTError) as e:
        yt.login()
    assert e.value.code == E.PROFILE_NOT_RUNNING and launcher.launches == 0
    yt.observe_launch(lambda _: None)  # без wake подписка ничего не делает


def make_service(tmp_path: Path, yt: YoutubeCookies) -> Service:
    paths = Paths(home=tmp_path / "home", out_root=tmp_path / "out")
    paths.ensure_home()
    return Service(SQLiteStore(paths.db), replace(Fakes().ports, youtube=yt), paths, clock=Clock())


def busy_trail(service: Service) -> list[str | None]:
    trail: list[str | None] = []

    def on(event: str, data: dict[str, object]) -> None:
        if event == "queue.updated":
            yt = data["youtube"]
            assert isinstance(yt, dict)
            b = yt.get("busy")  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
            if not trail or trail[-1] != b:
                trail.append(b)  # pyright: ignore[reportUnknownArgumentType]

    service.subscribe(on)
    return trail


def test_service_login_launches_profile_and_shows_progress(tmp_path: Path) -> None:
    launcher = FakeLauncher()
    w = ProfileWake(launcher, poll=0.01)
    service = make_service(tmp_path, YoutubeCookies(Bridge(ProfileBridge(launcher)), tmp_path / "t", w))
    trail = busy_trail(service)
    res = asyncio.run(service.youtube_login())
    assert res == {"logged_in": True, "reason": None}
    assert launcher.launches == 1
    assert trail == ["checking", "launching", "checking", None]  # «Проверяю…» → «Открываю профиль…» → итог
    view = service.queue_view()["youtube"]
    assert "busy" not in view and isinstance(view["checked"], str)


def test_service_login_launch_failure_reason_in_menu(tmp_path: Path) -> None:
    launcher = FakeLauncher(ProfileLaunchError(retry.YOUTUBE_LAUNCH_NO_EMAIL))
    w = ProfileWake(launcher, poll=0.01)
    service = make_service(tmp_path, YoutubeCookies(Bridge(ProfileBridge(launcher)), tmp_path / "t", w))
    res = asyncio.run(service.youtube_login())
    assert res == {"logged_in": None, "reason": retry.YOUTUBE_LAUNCH_NO_EMAIL}
    assert service.queue_view()["youtube"]["reason"] == retry.YOUTUBE_LAUNCH_NO_EMAIL


def test_service_login_no_bridge_does_not_launch(tmp_path: Path) -> None:
    launcher = FakeLauncher()
    transport = FakeTransport(login=MTError(E.NO_BRIDGE, "мост"))
    service = make_service(tmp_path, YoutubeCookies(Bridge(transport), tmp_path / "t", ProfileWake(launcher)))
    trail = busy_trail(service)
    res = asyncio.run(service.youtube_login())
    assert res == {"logged_in": None, "reason": "Chrome не запущен или мост не установлен"}
    assert launcher.launches == 0
    assert trail == ["checking", None]


def test_service_login_adapter_crash_still_gives_result(tmp_path: Path) -> None:
    class Boom(FakeTransport):
        def __call__(self, op: str, args: dict[str, object], timeout: float) -> object:
            raise RuntimeError("сбой")

    service = make_service(tmp_path, YoutubeCookies(Bridge(Boom()), tmp_path / "t"))
    res = asyncio.run(service.youtube_login())
    assert res == {"logged_in": None, "reason": "Не удалось проверить вход: ошибка моста"}
    assert "busy" not in service.queue_view()["youtube"]


def test_service_shows_launch_from_download_thread(tmp_path: Path) -> None:
    """Профиль открывается из шага скачивания (поток шага) — меню тоже видит «launching», потом сброс."""
    launcher = FakeLauncher()
    w = ProfileWake(launcher, poll=0.01)
    yt = YoutubeCookies(Bridge(ProfileBridge(launcher)), tmp_path / "t", w)
    service = make_service(tmp_path, yt)
    trail = busy_trail(service)
    seen: list[str | None] = []

    async def go() -> None:
        service._loop = asyncio.get_running_loop()  # pyright: ignore[reportPrivateUsage]  # как после старта run()

        def step() -> None:
            with yt.file():
                pass

        await asyncio.to_thread(step)
        await wait_for(lambda: trail == ["launching", None])  # сброс «launching» дошёл до меню из потока шага
        seen.append(service.queue_view()["youtube"].get("busy"))

    asyncio.run(go())
    assert launcher.launches == 1
    assert trail == ["launching", None]
    assert seen == [None]
