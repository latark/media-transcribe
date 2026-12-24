"""Перевод ошибок адаптеров в коды протокола (docs/reference/protocol.md, «Коды ошибок»; классы — core/retry.py).

Механика (скачивание, ffprobe, Krisp) бросает `MediaError` и наследников без кода протокола (`KrispError`,
`ProbeError`). Служба понимает только `MTError`; любое другое исключение она считает `INTERNAL`
(временная, повтор). `to_mt` даёт код по классу и полям ошибки, `translated()` — обёртка для вызова в адаптере.
"""

import errno
from collections.abc import Generator
from contextlib import contextmanager

from ..core import errors as E
from ..core import retry
from ..core.errors import MediaError, MTError
from .common import NO_SPACE
from .ffmpeg import ProbeError
from .krisp_api import KrispError, NotConfigured

# yt-dlp: признаки в тексте ошибки (сообщения yt-dlp устойчивы годами; неизвестное — временная ошибка)
_YTDLP_GONE = ("Video unavailable", "Private video", "This video has been removed", "account associated", "404")
_YTDLP_LOGIN = ("Sign in to confirm", "confirm you’re not a bot", "confirm you're not a bot")


def to_mt(exc: BaseException, *, import_call: bool = False) -> MTError:  # noqa: PLR0911 — выход на каждый класс
    """Код протокола для ошибки адаптера. `import_call` — ошибка пришла на `POST /import` (403 = нет места)."""
    if isinstance(exc, MTError):
        return exc
    if isinstance(exc, NotConfigured):
        return MTError(E.KRISP_NOT_CONFIGURED, str(exc))
    if isinstance(exc, KrispError):
        if exc.status is None and not exc.network:
            # ответа HTTP не было и это не сеть: ключ в Связке не читается или там не ключ — нужен владелец
            return MTError(E.NOT_LOGGED_IN, str(exc))
        code = retry.http_code(exc.status, import_call=import_call)
        return MTError(code, str(exc))
    if isinstance(exc, ProbeError):
        return MTError(E.UNAVAILABLE, str(exc))  # файл не той формы, без звука или длиннее предела — не исправится
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return MTError(E.DISK_FULL, str(exc))
    if isinstance(exc, MediaError):
        text = str(exc)
        if NO_SPACE.search(text):  # yt-dlp и ffmpeg сообщают «нет места» текстом, а не ENOSPC
            return MTError(E.DISK_FULL, text)
        if any(m in text for m in _YTDLP_LOGIN):
            return MTError(E.NOT_LOGGED_IN, text)
        if any(m in text for m in _YTDLP_GONE):
            return MTError(E.UNAVAILABLE, text)
        return MTError(E.NETWORK, text)  # скачивание: обычно сеть или площадка — повтор
    return MTError(E.INTERNAL, repr(exc))


@contextmanager
def translated(*, import_call: bool = False) -> Generator[None]:
    """`with translated(): …` — ошибки адаптера выходят наружу как `MTError` с кодом протокола."""
    try:
        yield
    except MTError:
        raise
    except (MediaError, OSError) as exc:
        raise to_mt(exc, import_call=import_call) from exc
