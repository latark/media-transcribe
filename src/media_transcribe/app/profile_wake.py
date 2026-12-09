"""Сам открыть профиль Chrome для YouTube, когда мост отвечает «профиль не запущен» (ADR 0006, «Запуск профиля»).

Мост отдаёт вход и cookies YouTube только из профиля Chrome, к которому привязан модуль youtube. Профиль не
запущен — мост отвечает `PROFILE_NOT_RUNNING`. Тогда `ProfileWake.call`:

1. запускает профиль через порт `ProfileLauncher` (настоящий — `adapters/chrome_profile.py`: `open -g -na
   "Google Chrome" --args --profile-email=<почта> --no-startup-window`, профиль без окна);
2. ждёт, пока профиль появится в мосте: до `WAIT` секунд повторяет запрос раз в `POLL` секунд, пока мост
   отвечает `PROFILE_NOT_RUNNING` (этот ответ мгновенный: профиль выбирается до обращения к расширению);
3. отдаёт первый ответ не `PROFILE_NOT_RUNNING` — удачный или с другой ошибкой.

Защита от цикла: профиль запускается не чаще раза в `LAUNCH_EVERY`. Запуск в пределах интервала уже был — запрос
повторяется один раз без запуска, а при том же ответе идёт `ProfileLaunchError` с понятной причиной. Не удался
запуск или профиль не появился за `WAIT` — тоже `ProfileLaunchError`. Её код — `PROFILE_NOT_RUNNING`, а `message`
— текст для меню. Другие ошибки моста (`NO_BRIDGE`, `AMBIGUOUS_PROFILE` и прочие) Chrome не запускают.

Вызовы идут из потоков: проверка входа службы (`asyncio.to_thread`) и шаг скачивания. Запуск и ожидание — под
замком, второй поток ждёт первого. Подписчики (`observe`) узнают о начале запуска (`True`) и конце ожидания
(`False`): служба показывает в меню «Открываю профиль youtube…».
"""

import math
import threading
import time
from collections.abc import Callable

from ..core import errors as E
from ..core import retry
from ..core.errors import MTError
from .ports import ProfileLauncher

LAUNCH_EVERY = 10 * 60.0  # не запускать Chrome чаще, с
WAIT = 20.0  # сколько ждать, пока профиль появится в мосте, с
POLL = 1.0  # как часто повторять запрос, пока ждём, с


class ProfileLaunchError(MTError):
    """Профиль не открыть: запуск не удался, не появился в мосте или запуск был недавно. `message` — для меню."""

    def __init__(self, message: str) -> None:
        super().__init__(E.PROFILE_NOT_RUNNING, message)


class ProfileWake:
    """Обёртка запросов к мосту по модулю youtube: `PROFILE_NOT_RUNNING` → запуск профиля и повтор."""

    def __init__(  # noqa: PLR0913 — часы и сроки для тестов, все именованные после *
        self,
        launcher: ProfileLauncher,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        every: float = LAUNCH_EVERY,
        wait: float = WAIT,
        poll: float = POLL,
    ) -> None:
        self._launcher = launcher
        self._clock = clock
        self._sleep = sleep
        self._every = every
        self._wait = wait
        self._poll = poll
        self._launched: float | None = None
        self._lock = threading.Lock()
        self._listeners: list[Callable[[bool], None]] = []

    def observe(self, listener: Callable[[bool], None]) -> None:
        """`listener(True)` — начали открывать профиль, `listener(False)` — ожидание кончилось (удачно или нет)."""
        self._listeners.append(listener)

    def _emit(self, launching: bool) -> None:
        for listener in list(self._listeners):
            listener(launching)

    def call[T](self, fn: Callable[[], T]) -> T:
        try:
            return fn()
        except MTError as err:
            if not _not_running(err):
                raise
        with self._lock:
            now = self._clock()
            if self._launched is not None and now - self._launched < self._every:
                try:  # другой поток мог только что открыть профиль
                    return fn()
                except MTError as err:
                    if not _not_running(err):
                        raise
                left = math.ceil((self._launched + self._every - now) / 60)
                raise ProfileLaunchError(retry.YOUTUBE_LAUNCH_THROTTLED.format(minutes=max(left, 1))) from None
            self._launched = now  # и при неудачном запуске: защита от цикла
            self._emit(True)
            try:
                self._launcher.launch()
                return self._until_running(fn, now + self._wait)
            finally:
                self._emit(False)

    def _until_running[T](self, fn: Callable[[], T], deadline: float) -> T:
        while True:
            self._sleep(self._poll)
            try:
                return fn()
            except MTError as err:
                if not _not_running(err):
                    raise
            if self._clock() >= deadline:
                raise ProfileLaunchError(retry.YOUTUBE_LAUNCH_NOT_SEEN.format(seconds=round(self._wait)))


def _not_running(err: MTError) -> bool:
    """Ответ моста «профиль не запущен» (а не наша `ProfileLaunchError` с тем же кодом)."""
    return err.code == E.PROFILE_NOT_RUNNING and not isinstance(err, ProfileLaunchError)
