"""Повторы и классы ошибок (docs/architecture.md, «Задание»; исследование 29.11, п. 2.1.7).

- временная (сеть, 429, 5xx, неизвестный сбой) — повтор того же шага через `delay`, после `MAX_ATTEMPTS` — `dead`;
- системная (`SHAPE`, `NOT_LOGGED_IN`, `KRISP_NO_SPACE`, `DISK_FULL`, `NO_BRIDGE`) — без повтора, пауза всей
  очереди и `alert`;
- постоянная (запись недоступна, не прошла проверку качества, плохой запрос) — сразу `dead`.
"""

from collections.abc import Callable
from enum import StrEnum
from typing import Final

from . import errors as e

MAX_ATTEMPTS: Final = 5
BASE_SECONDS: Final = 30.0
CAP_SECONDS: Final = 30 * 60.0


class Kind(StrEnum):
    TRANSIENT = "transient"
    SYSTEM = "system"
    PERMANENT = "permanent"


SYSTEM_CODES: frozenset[str] = frozenset({e.SHAPE, e.NOT_LOGGED_IN, e.KRISP_NO_SPACE, e.DISK_FULL, e.NO_BRIDGE})
PERMANENT_CODES: frozenset[str] = frozenset(
    {e.UNAVAILABLE, e.QUALITY, e.BAD_REQUEST, e.NOT_ALLOWED, e.NOT_FOUND, e.UNSUPPORTED}
)


def classify(code: str) -> Kind:
    """Класс ошибки по коду; неизвестный код — временная (повтор с потолком лучше вечной паузы)."""
    if code in SYSTEM_CODES:
        return Kind.SYSTEM
    if code in PERMANENT_CODES:
        return Kind.PERMANENT
    return Kind.TRANSIENT


def delay(
    attempt: int,
    rand: Callable[[], float],
    *,
    base: float = BASE_SECONDS,
    cap: float = CAP_SECONDS,
) -> float:
    """Задержка перед попыткой номер `attempt + 1`: `min(cap, base·2^n)`, n = attempt − 1, с разбросом.

    Разброс — «равный»: половина задержки постоянна, половина случайна (`rand()` в [0, 1)). Так повторы
    разных заданий расходятся во времени, но задержка не падает до нуля.
    """
    n = max(attempt - 1, 0)
    full = min(cap, base * 2.0**n) if n < 64 else cap
    r = min(max(rand(), 0.0), 1.0)
    return full / 2 + full / 2 * r


def exhausted(attempt: int, max_attempts: int = MAX_ATTEMPTS) -> bool:
    """Потолок: после `max_attempts` неудачных попыток шаг больше не повторяется."""
    return attempt >= max_attempts
