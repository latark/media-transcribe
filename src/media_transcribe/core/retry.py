"""Повторы и классы ошибок (docs/architecture.md, «Задание»; исследование 29.11, п. 2.1.7).

- временная (сеть, 429, 5xx, неизвестный сбой) — повтор того же шага через `delay`, после `MAX_ATTEMPTS` — `dead`;
- системная (`SHAPE`, `NOT_LOGGED_IN`, `KRISP_NO_SPACE`, `DISK_FULL`, `NO_BRIDGE`, профиль моста) — без повтора, пауза
  очереди и `alert`;
- постоянная (запись недоступна, не прошла проверку качества, плохой запрос, Krisp не подключён) — сразу `dead`;
  очередь идёт дальше: задания с субтитрами Krisp не нужен.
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


BRIDGE_PROFILE_CODES: frozenset[str] = frozenset({e.AMBIGUOUS_PROFILE, e.PROFILE_NOT_RUNNING, e.WRONG_PROFILE})
SYSTEM_CODES: frozenset[str] = frozenset(
    {e.SHAPE, e.NOT_LOGGED_IN, e.KRISP_NO_SPACE, e.DISK_FULL, e.NO_BRIDGE, *BRIDGE_PROFILE_CODES}
)
PERMANENT_CODES: frozenset[str] = frozenset(
    {
        e.UNAVAILABLE,
        e.QUALITY,
        e.BAD_REQUEST,
        e.NOT_ALLOWED,
        e.NOT_FOUND,
        e.UNSUPPORTED,
        e.KRISP_NOT_CONFIGURED,
        e.LOCAL_NOT_READY,
    }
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


# --- ожидание Krisp и перевод ответов адаптеров в коды протокола ---

POLL_FIRST: Final = 30.0
POLL_CAP: Final = 5 * 60.0


def poll_delay(n: int, *, first: float = POLL_FIRST, cap: float = POLL_CAP) -> float:
    """Пауза перед опросом номер `n + 1` статуса Krisp: 30 с, 60, 120, 240, дальше 5 мин (без частого опроса)."""
    n = max(n, 0)
    return min(cap, first * 2.0**n) if n < 64 else cap


def http_code(status: int | None, *, import_call: bool = False) -> str:
    """Код протокола по ответу HTTP официального API Krisp. `status` None — ответа не было (сеть, TLS)."""
    if status is None or status in (408, 425, 429) or status >= 500:
        return e.NETWORK
    if status == 401:
        return e.NOT_LOGGED_IN  # ключ отозван или истёк: нужен владелец
    if status == 403:
        # 403 на POST /import — кончилось место тарифа (docs/krisp-api.md); на чтении — у ключа нет права
        return e.KRISP_NO_SPACE if import_call else e.NOT_LOGGED_IN
    if status in (404, 410):
        return e.UNAVAILABLE
    if 400 <= status < 500:
        return e.BAD_REQUEST
    return e.INTERNAL


BRIDGE_CODES: dict[str, str] = {
    "NO_BRIDGE": e.NO_BRIDGE,  # расширение не загружено или Chrome закрыт
    "AMBIGUOUS_PROFILE": e.AMBIGUOUS_PROFILE,  # мост в нескольких профилях: нужна привязка
    "PROFILE_NOT_RUNNING": e.PROFILE_NOT_RUNNING,  # нужный профиль не запущен
    "WRONG_PROFILE": e.WRONG_PROFILE,  # открыт не тот профиль
    "NOT_LOGGED_IN": e.NOT_LOGGED_IN,  # нет входа в app.krisp.ai
    "SHAPE": e.SHAPE,  # сайт поменял API
    "NOT_FOUND": e.UNAVAILABLE,  # встречи нет
    "REFUSED": e.NOT_ALLOWED,  # мост отказался трогать встречу: не ручная загрузка, не наша, имя не то
    "HTTP": e.NETWORK,
    "TIMEOUT": e.NETWORK,
    "IO": e.NETWORK,
}


def bridge_code(code: str | None) -> str:
    """Код протокола по коду ошибки моста (browser-bridge); неизвестный — INTERNAL (повтор с потолком)."""
    return BRIDGE_CODES.get(code or "", e.INTERNAL)


# --- вход в YouTube через мост ---

YOUTUBE_NO_LOGIN = "YouTube: нет входа — войдите в Chrome в профиле youtube"
YOUTUBE_REASONS: dict[str, str] = {
    e.PROFILE_NOT_RUNNING: "Откройте Chrome в профиле youtube",
    e.AMBIGUOUS_PROFILE: "Мост: модуль youtube не привязан к профилю",
    e.WRONG_PROFILE: "Мост: модуль youtube не привязан к профилю",
    e.NO_BRIDGE: "Chrome не запущен или мост не установлен",
}


# Служба сама открывает профиль youtube (app/profile_wake.py); не вышло — причина для меню.
YOUTUBE_LAUNCH_THROTTLED = "Профиль youtube не открылся, следующая попытка через {minutes} мин"
YOUTUBE_LAUNCH_NOT_SEEN = "Профиль youtube открыт, но мост не увидел его за {seconds} с"
YOUTUBE_LAUNCH_FAILED = "Не удалось открыть Chrome в профиле youtube: {why}"
YOUTUBE_LAUNCH_NO_EMAIL = "Мост: youtube привязан не к почте — нужна привязка bridge bind youtube <почта>"


def youtube_reason(code: str) -> str:
    """Понятная причина, почему вход в YouTube не проверен (приложение показывает её в меню)."""
    return YOUTUBE_REASONS.get(code, "Не удалось проверить вход: ошибка моста")
