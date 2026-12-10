"""Вход в YouTube через мост (ADR 0006): кэш `queue.youtube` {logged_in, reason, checked}, ход проверки для меню
(`queue.youtube.busy`), операция `youtube_login`. Часть фасада `Service`: очередь и события — через `Host`.

Мост спрашиваем не чаще раза в `YOUTUBE_EVERY`, а ещё после отказа «нет входа», после захода yt-dlp с cookies
и по явной операции `youtube_login`. Адаптера нет (`ports.youtube is None`) — проверка этого только здесь.
"""

import asyncio
from typing import cast

from ..core import errors as E
from ..core import retry
from ..core.errors import MTError
from ..core.jobs import JSON
from . import jobfiles as F
from .host import Host
from .profile_wake import ProfileLaunchError

YOUTUBE_KEY = "youtube"
YOUTUBE_EVERY = 2 * 60 * 60.0  # плановая проверка запускает профиль youtube — реже (владелец, 10.12)


class YoutubeOps:
    def __init__(self, host: Host) -> None:
        self._host = host
        self._attempt = 0.0  # когда в последний раз ходили в мост за входом (удачно или нет)
        self._checking = False  # идёт `youtube_login`
        self.busy: str | None = None  # `queue.youtube.busy`: "checking" | "launching" | None
        youtube = host.ports.youtube
        if youtube is not None:
            youtube.observe(self._seen)
            youtube.observe_launch(self._launching)

    @property
    def available(self) -> bool:
        return self._host.ports.youtube is not None

    def view(self) -> JSON:
        """`queue.youtube` для протокола: кэш входа и, пока идёт проверка, `busy`."""
        cache = self._host.store.queue_get(YOUTUBE_KEY)
        youtube: JSON = dict(cast(JSON, cache)) if isinstance(cache, dict) else {"logged_in": None, "reason": None}
        if self.busy is not None:
            youtube["busy"] = self.busy
        return youtube

    def _store(self, logged_in: bool | None, reason: str | None) -> JSON:
        """Кэш входа в базу и `queue.updated`; зовётся только в потоке цикла."""
        state: JSON = {"logged_in": logged_in, "reason": reason, "checked": self._host.iso()}
        self._attempt = self._host.now()
        self._host.store.queue_set(YOUTUBE_KEY, state)
        self._host.queue_changed()
        return state

    def _seen(self, logged_in: bool) -> None:
        """Ответ моста о входе при заходе yt-dlp с cookies (поток шага): кэш обновляется в цикле."""
        loop = self._host.event_loop()
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._store, logged_in, None if logged_in else retry.YOUTUBE_NO_LOGIN)

    def _set_busy(self, busy: str | None) -> None:
        """Ход проверки входа для меню (`queue.youtube.busy`) и `queue.updated`; только в потоке цикла."""
        if busy != self.busy:
            self.busy = busy
            self._host.queue_changed()

    def _launching(self, launching: bool) -> None:
        """Служба открывает профиль youtube (`profile_wake`, поток проверки или шага): «Открываю профиль…» в меню."""
        loop = self._host.event_loop()
        if loop is None or loop.is_closed():
            return

        def apply() -> None:
            self._set_busy("launching" if launching else ("checking" if self._checking else None))

        loop.call_soon_threadsafe(apply)

    async def login(self) -> JSON:
        """Операция `youtube_login`: `youtube.login` моста сразу, кэш входа обновляется. Ответ
        `{"logged_in": bool | null, "reason": str | null}`: сбой моста — `null` и понятная причина, не ошибка.
        Профиль youtube не запущен — адаптер сам открывает его (`profile_wake`); пока идёт проверка, в
        `queue.youtube.busy` — "checking", пока открывается профиль — "launching". Цикл службы фасад запоминает
        до вызова."""
        ops = self._host.ports.youtube
        if ops is None:
            raise MTError(E.UNSUPPORTED, "вход в YouTube: адаптер не подключён")
        self._checking = True
        self._set_busy("checking")
        try:
            res = await asyncio.to_thread(ops.login)
        except MTError as err:
            if err.code == E.UNSUPPORTED:
                self._checking = False
                self._set_busy(None)
                raise
            # своя причина запуска профиля (не открылся, недавно открывали) — как есть, остальное — по коду моста
            reason = err.message if isinstance(err, ProfileLaunchError) else retry.youtube_reason(err.code)
            logged_in: bool | None = None
        except Exception:  # сбой адаптера — тоже итог в строке меню, а не молчание
            reason = retry.youtube_reason(E.INTERNAL)
            logged_in = None
        else:
            logged_in = res.get("logged_in") is True
            reason = None if logged_in else retry.YOUTUBE_NO_LOGIN
        self._checking = False
        self.busy = None  # `queue.updated` уйдёт из `_store`
        state = self._store(logged_in, reason)
        return {"logged_in": state["logged_in"], "reason": state["reason"]}

    def due(self) -> float:
        """Сколько секунд до планового запроса к мосту (0 — пора): кэша нет или он старше `YOUTUBE_EVERY`."""
        cache = self._host.store.queue_get(YOUTUBE_KEY)
        raw = cast(JSON, cache).get("checked") if isinstance(cache, dict) else None
        last = max(self._attempt, F.ts(raw) if isinstance(raw, str) else 0.0)
        return max(0.0, last + YOUTUBE_EVERY - self._host.now())
