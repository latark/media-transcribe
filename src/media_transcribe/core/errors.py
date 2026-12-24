"""Исключения пакета и коды ошибок протокола (docs/reference/protocol.md, «Коды ошибок»).

От `MediaError` наследуют все ошибки адаптеров (скачивание, ffprobe, Krisp); `MTError` — ошибка с кодом
протокола, её понимает служба.
"""

from typing import Final


class MediaError(RuntimeError):
    """Базовая ошибка media-transcribe."""


VERSION: Final = "VERSION"
BAD_REQUEST: Final = "BAD_REQUEST"
NOT_FOUND: Final = "NOT_FOUND"
DUPLICATE: Final = "DUPLICATE"
NOT_ALLOWED: Final = "NOT_ALLOWED"
UNSUPPORTED: Final = "UNSUPPORTED"
SHAPE: Final = "SHAPE"
NOT_LOGGED_IN: Final = "NOT_LOGGED_IN"
KRISP_NO_SPACE: Final = "KRISP_NO_SPACE"
KRISP_NOT_CONFIGURED: Final = "KRISP_NOT_CONFIGURED"  # ключа Krisp нет: не сбой, а не подключён
LOCAL_NOT_READY: Final = "LOCAL_NOT_READY"  # локальная модель не поставлена: нужна `media-transcribe setup`
DISK_FULL: Final = "DISK_FULL"
NO_BRIDGE: Final = "NO_BRIDGE"
AMBIGUOUS_PROFILE: Final = "AMBIGUOUS_PROFILE"  # мост стоит в нескольких профилях Chrome — нужна привязка
PROFILE_NOT_RUNNING: Final = "PROFILE_NOT_RUNNING"  # нужный профиль Chrome не запущен
WRONG_PROFILE: Final = "WRONG_PROFILE"  # открыт не тот профиль Chrome
NETWORK: Final = "NETWORK"
UNAVAILABLE: Final = "UNAVAILABLE"
QUALITY: Final = "QUALITY"
INTERNAL: Final = "INTERNAL"


class MTError(MediaError):
    """Ошибка с кодом из протокола. Её бросают адаптеры, служба и разбор запросов."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class OutOfMemory(MTError):
    """Процесс расшифровки на Mac упал от нехватки памяти (`engine.out_of_memory`). Код — `INTERNAL`; шаг по типу
    повторяет задание на GigaAM, если Parakeet выбрала настройка `auto` (`model_fallback` в `meta.json`)."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(INTERNAL, message)
        self.reason = reason


class RateLimited(MTError):
    """Площадка отказала из-за частоты запросов (HTTP 429). Код — `NETWORK` (протокол тот же), а служба по типу
    ставит перерыв в обращениях к площадке (`core/cooldown.py`) вместо скорого повтора и не подставляет cookies."""

    def __init__(self, message: str) -> None:
        super().__init__(NETWORK, message)


class StepInterrupted(Exception):
    """Шаг прерван паузой или отменой задания (`ctx.cancelled()`). Не ошибка и не `MTError`: служба не пишет
    попытку и не считает её в повторы — задание уже не в этом шаге, после `resume` шаг пойдёт заново."""
