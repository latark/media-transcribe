"""Что части службы (`krisp_ops`, `youtube_ops`, `registry_ops`) берут у фасада `Service`.

Части не держат своих копий часов, хранилища и портов: всё читается у фасада при каждом вызове (тесты подменяют
`service.ports` и `service._clock` на ходу), события и пауза очереди идут через него же. Так у службы одно
состояние очереди и один список подписчиков, а части не импортируют `service.py` (без циклов импорта).
"""

import asyncio
from typing import Protocol

from ..core.errors import MTError
from ..core.jobs import JSON, Job
from .paths import Paths
from .ports import Ports, Store


class Host(Protocol):
    store: Store
    ports: Ports
    paths: Paths

    def now(self) -> float:
        """Часы службы, с (time.time или подмена теста)."""
        ...

    def iso(self, t: float | None = None) -> str:
        """Время для базы и событий: ISO 8601 UTC с миллисекундами; без `t` — сейчас."""
        ...

    def emit(self, event: str, data: JSON) -> None: ...

    def alert(self, level: str, code: str, title: str, body: str, job: int | None = None) -> None: ...

    def queue_changed(self) -> None:
        """Событие `queue.updated` с текущим видом очереди."""
        ...

    def pause_reasons(self) -> set[str]: ...

    def set_pause(self, *, add: set[str] | None = None, remove: set[str] | None = None) -> None: ...

    def event_loop(self) -> asyncio.AbstractEventLoop | None:
        """Цикл службы, когда он уже известен (из потоков шагов пишем через него)."""
        ...

    def krisp_failed(self, err: MTError) -> bool:
        """Отказ Krisp системной ошибкой: True — режим `auto` расшифровывает на Mac, пауза очереди не нужна."""
        ...

    def krisp_ok(self) -> None:
        """Krisp снова отвечает (проба прошла)."""
        ...

    def duration(self, job: Job) -> float | None:
        """Длительность записи готового задания (кэш службы), иначе None."""
        ...
