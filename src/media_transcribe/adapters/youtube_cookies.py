"""Cookies YouTube из моста для yt-dlp (ADR 0006): `youtube.cookies` → временный `cookies.txt` → `--cookies <файл>`.

Служба под launchd папку Chrome не читает (macOS блокирует python и показывает уведомление), поэтому
`--cookies-from-browser` не используется. Cookies отдаёт расширение «Мост» из профиля, к которому привязан модуль
youtube; профиль служба не выбирает.

`YoutubeCookies.file()` — контекстный менеджер: файл создаётся в папке службы (не в `/tmp`) с правами 0600 ДО записи
значений и удаляется в `finally` — после успеха и при любой ошибке. Остатки после падения службы (старше
`STALE_AFTER`) подбираются при следующем вызове. Мост ответил `logged_in: false` или прислал пустой список —
`MTError(NOT_LOGGED_IN)` с текстом для уведомления; остальные ошибки моста идут со своими кодами.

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
from ..core import errors as E
from ..core import retry
from ..core.errors import MTError
from ..core.netscape import netscape
from .bridge import Bridge

STALE_AFTER = 12 * 3600.0
PREFIX = "yt-cookies-"


class YoutubeCookies:
    """Порт `YoutubeOps` и источник файла cookies для yt-dlp."""

    def __init__(self, bridge: Bridge, tmp_dir: Path) -> None:
        self._bridge = bridge
        self._dir = tmp_dir
        self._listeners: list[Callable[[bool], None]] = []

    def observe(self, listener: Callable[[bool], None]) -> None:
        self._listeners.append(listener)

    def _seen(self, logged_in: bool) -> None:
        for listener in list(self._listeners):
            listener(logged_in)

    def login(self) -> JSON:
        """`youtube.login` моста: `{logged_in, count}`. Ошибки моста — `MTError` с их кодами."""
        return self._bridge.youtube_login()

    def _sweep(self) -> None:
        cutoff = time.time() - STALE_AFTER
        for p in self._dir.glob(f"{PREFIX}*"):
            with contextlib.suppress(OSError):
                if p.stat().st_mtime < cutoff:
                    p.unlink()

    @contextmanager
    def file(self) -> Generator[Path]:
        """Путь к `cookies.txt` на время захода yt-dlp; после — файл удалён."""
        res = self._bridge.youtube_cookies()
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
