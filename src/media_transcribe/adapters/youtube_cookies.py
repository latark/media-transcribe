"""Cookies YouTube из моста для yt-dlp (ADR 0006): `youtube.cookies` → временный `cookies.txt` → `--cookies <файл>`.

Служба под launchd папку Chrome не читает (macOS блокирует python и показывает уведомление), поэтому
`--cookies-from-browser` не используется. Cookies отдаёт расширение «Мост» из профиля, к которому привязан модуль
youtube; профиль служба не выбирает.

`YoutubeCookies.file()` — контекстный менеджер: файл создаётся в папке службы (не в `/tmp`) с правами 0600 ДО записи
значений и удаляется в `finally` — после успеха и при любой ошибке. Остатки после падения службы (старше
`STALE_AFTER`) подбираются при следующем вызове. Мост ответил `logged_in: false` или прислал пустой список —
`MTError(NOT_LOGGED_IN)` с текстом для уведомления; остальные ошибки моста идут со своими кодами.

Мост на этой машине не ставили (нет его папки сокетов, `bridge.installed`) — `MTError(UNAVAILABLE)`: YouTube просит
вход только для этой записи, и ошибка постоянная — `dead` только у задания, очередь не встаёт на паузу (у кого моста
нет, входом через него не исправить; ADR 0009).

Профиль youtube не запущен (`PROFILE_NOT_RUNNING`) — с `wake` (`app/profile_wake.py`) служба сама открывает его без
окна и повторяет запрос: и при проверке входа, и при скачивании с cookies. Без `wake` ошибка идёт как есть.

`login()` — операция `youtube_login` службы (кэш она обновляет сама). Подписчики (`observe`) получают ответ моста о
входе (да/нет) при каждом `file()`: так кэш входа в службе обновляется после захода с cookies и после отказа.
Значения cookies не логируются никогда.
"""

import contextlib
import os
import tempfile
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from ..app.ports import JSON
from ..app.profile_wake import ProfileWake
from ..core import errors as E
from ..core import retry
from ..core.errors import MTError
from ..core.netscape import netscape
from . import bridge as bridge_mod
from .bridge import Bridge

STALE_AFTER = 12 * 3600.0
PREFIX = "yt-cookies-"
NO_BRIDGE_LOGIN = (
    "YouTube просит войти в аккаунт для этой записи, а мост браузера не подключён — запись не скачать "
    "(мост необязателен, docs/install.md)"
)


class YoutubeCookies:
    """Порт `YoutubeOps` и источник файла cookies для yt-dlp."""

    def __init__(
        self,
        bridge: Bridge,
        tmp_dir: Path,
        wake: ProfileWake | None = None,
        installed: Callable[[], bool] | None = None,
    ) -> None:
        self._bridge = bridge
        self._installed = installed or (lambda: bridge_mod.installed(bridge_mod.socket_dir()))
        self._dir = tmp_dir
        self._wake = wake
        self._listeners: list[Callable[[bool], None]] = []

    def observe_launch(self, listener: Callable[[bool], None]) -> None:
        if self._wake is not None:
            self._wake.observe(listener)

    def _ask[T](self, fn: Callable[[], T]) -> T:
        return fn() if self._wake is None else self._wake.call(fn)

    def observe(self, listener: Callable[[bool], None]) -> None:
        self._listeners.append(listener)

    def _seen(self, logged_in: bool) -> None:
        for listener in list(self._listeners):
            listener(logged_in)

    def login(self) -> JSON:
        """`youtube.login` моста: `{logged_in, count}`. Ошибки моста — `MTError` с их кодами."""
        return self._ask(self._bridge.youtube_login)

    def _sweep(self) -> None:
        cutoff = time.time() - STALE_AFTER
        for p in self._dir.glob(f"{PREFIX}*"):
            with contextlib.suppress(OSError):
                if p.stat().st_mtime < cutoff:
                    p.unlink()

    @contextmanager
    def file(self) -> Generator[Path]:
        """Путь к `cookies.txt` на время захода yt-dlp; после — файл удалён."""
        if not self._installed():
            raise MTError(E.UNAVAILABLE, NO_BRIDGE_LOGIN)
        res = self._ask(self._bridge.youtube_cookies)
        cookies = cast(list[object], res["cookies"])
        if res["logged_in"] is not True or not cookies:
            self._seen(False)
            raise MTError(E.NOT_LOGGED_IN, retry.YOUTUBE_NO_LOGIN)
        text = netscape(cookies)
        self._seen(True)
        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._sweep()
        fd, name = tempfile.mkstemp(prefix=PREFIX, suffix=".txt", dir=self._dir)  # mkstemp: права 0600 с создания
        path = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            yield path
        finally:
            path.unlink(missing_ok=True)
