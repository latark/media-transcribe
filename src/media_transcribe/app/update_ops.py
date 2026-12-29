"""Новые версии (ADR 0012): суточная проверка, кэш `queue.update`, одно уведомление на версию, операции
`update_check` и `update`, ход идущего обновления. Часть фасада `Service`: очередь и события — через `Host`.
"""

import asyncio
from typing import cast

from .. import __version__
from ..core import errors as E
from ..core import releases
from ..core.errors import MTError
from ..core.jobs import JSON
from . import jobfiles as F
from .host import Host
from .ports import Updates

UPDATE_KEY = "update"  # queue_state: {latest, url, checked, error, notified}
UPDATE_CHECK_SETTING = "update_check"  # настройка: спрашивать ли о новой версии раз в сутки (по умолчанию да)
UPDATE_PAUSE = "update"  # причина паузы очереди на время обновления
RUNNING_POLL = 2.0  # как часто смотреть на идущее обновление, с
IDLE_POLL = 10.0


class UpdateOps:
    def __init__(self, host: Host) -> None:
        self._host = host
        self._attempt: float | None = None  # когда в последний раз спрашивали (удачно или нет)
        self._seen: JSON | None = None

    def _ops(self) -> Updates:
        ops = self._host.ports.updates
        if ops is None:
            raise MTError(E.UNSUPPORTED, "обновления: адаптер не подключён")
        return ops

    @property
    def available(self) -> bool:
        return self._host.ports.updates is not None

    def enabled(self) -> bool:
        return self._host.store.setting(UPDATE_CHECK_SETTING) is not False

    def _cache(self) -> JSON:
        raw = self._host.store.queue_get(UPDATE_KEY)
        return cast(JSON, raw) if isinstance(raw, dict) else {}

    def view(self) -> JSON:
        """`queue.update`: стоящая версия, последняя известная и ход идущего обновления."""
        cache, ops = self._cache(), self._host.ports.updates
        latest = cache.get("latest")
        run: JSON = ops.state() if ops is not None else {"state": "idle", "message": None}
        return {
            "current": __version__,
            "latest": latest,
            "available": isinstance(latest, str) and releases.newer(latest, __version__),
            "url": cache.get("url"),
            "checked": cache.get("checked"),
            "error": cache.get("error"),
            "state": run.get("state"),
            "message": run.get("message"),
        }

    def due(self) -> float | None:
        """Сколько секунд до плановой проверки; None — она выключена."""
        ops = self._host.ports.updates
        if ops is None or not ops.auto or not self.enabled():
            return None
        cache = self._cache()
        raw = cache.get("checked")
        last = F.ts(raw) if isinstance(raw, str) else 0.0
        every = releases.CHECK_EVERY
        if cache.get("error"):
            every = releases.CHECK_RETRY
        if self._attempt is not None:
            last = max(last, self._attempt)
        return max(0.0, last + every - self._host.now())

    async def check(self) -> JSON:
        """Спросить о новой версии сейчас. Сбой сети — не ошибка операции: `error` в ответе, прежняя версия цела."""
        ops = self._ops()
        self._attempt = self._host.now()
        cache = dict(self._cache())
        try:
            found = await asyncio.to_thread(ops.latest)
        except (OSError, ValueError) as exc:
            cache["error"] = str(exc)[:300]
        else:
            cache["error"] = None
            cache["latest"], cache["url"] = (found.version, found.url) if found else (None, None)
        cache["checked"] = self._host.iso()
        latest = cache.get("latest")
        if isinstance(latest, str) and releases.newer(latest, __version__) and cache.get("notified") != latest:
            cache["notified"] = latest
            body = "Обновить: кнопка в приложении или команда media-transcribe update"
            self._host.alert("info", "UPDATE", f"Вышла версия {latest}", body)
        self._host.store.queue_set(UPDATE_KEY, cache)
        self._host.queue_changed()
        return self.view()

    async def start(self) -> JSON:
        ops = self._ops()
        await asyncio.to_thread(ops.start)
        self._host.queue_changed()
        return {}

    def watch_once(self) -> float:
        """Ход обновления идёт мимо службы (файл состояния): разослать перемены и снять паузу прерванного.
        Вернёт, через сколько секунд смотреть снова."""
        run = self._ops().state()
        if run.get("state") != "running" and UPDATE_PAUSE in self._host.pause_reasons():
            self._host.set_pause(remove={UPDATE_PAUSE})
        if self._seen is not None and run != self._seen:
            self._host.queue_changed()
        self._seen = run
        return RUNNING_POLL if run.get("state") == "running" else IDLE_POLL
