"""Общее для адаптеров: строка журнала со временем, TLS-контекст, причина сетевой ошибки, запуск yt-dlp,
признак «нет места» в выводе программы.

Только стандартная библиотека: модуль загружают и `tools/krisp_*.py`, которые запускают `python3 -I`
без окружения проекта.
"""

import logging
import re
import ssl
import sys
import urllib.error
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

type Log = Callable[[str], object]

CAFILE = "/etc/ssl/cert.pem"
REASON_MAX = 200
_LINK = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)

# yt-dlp — модулем из окружения службы, а не первым `yt-dlp` в PATH: под launchd PATH другой, а версия из
# `uv.lock` (её обновляет `uv lock --upgrade-package yt-dlp`) — та, с которой служба проверена. Без `-P` Python:
# у yt-dlp свой `-P <папка>`, и один флаг дважды в команде путал бы её разбор (подделки в тестах ищут `-P`).
YTDLP: tuple[str, ...] = (sys.executable, "-m", "yt_dlp")
# Начало каждой команды yt-dlp (сведения, скачивание, субтитры; служба и `lib`): без чужих настроек и кэша, один ролик.
YTDLP_FLAGS: tuple[str, ...] = ("--ignore-config", "--no-cache-dir", "--no-playlist")


def ytdlp_command(*args: str) -> list[str]:
    """Команда yt-dlp: `YTDLP`, общие флаги `YTDLP_FLAGS`, затем `args`."""
    return [*YTDLP, *YTDLP_FLAGS, *args]


def cookies_args(cookies: Path) -> list[str]:
    """Флаг файла cookies для yt-dlp (временный файл из моста, ADR 0006)."""
    return ["--cookies", str(cookies)]


# Диск полон: «No space left on device», «[Errno 28]» в выводе программы (yt-dlp, ffmpeg) — `DISK_FULL`, пауза очереди.
NO_SPACE = re.compile(r"no space left|errno 28", re.IGNORECASE)


class _StdoutHandler(logging.Handler):
    """Пишет в `sys.stdout` на момент записи (а не на момент создания): под тестами и перенаправлением поток
    подменяют, как у `logging.lastResort`. Каждая строка сбрасывается сразу (служба под launchd пишет в файл)."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            print(self.format(record), file=sys.stdout, flush=True)
        except Exception:  # журнал не должен ронять службу; ошибку разбирает `logging`
            self.handleError(record)


class _Format(logging.Formatter):
    """`[ЧЧ:ММ:СС] текст`, время — местное с поясом (`astimezone`), как строка журнала expert-corpus/add.py."""

    def format(self, record: logging.LogRecord) -> str:
        stamp = datetime.fromtimestamp(record.created).astimezone()
        return f"[{stamp:%H:%M:%S}] {record.getMessage()}"


_logger = logging.getLogger(__name__)
_logger.setLevel(logging.INFO)
_logger.propagate = False
if not _logger.handlers:
    _handler = _StdoutHandler()
    _handler.setFormatter(_Format())
    _logger.addHandler(_handler)


def log(msg: str, level: int = logging.INFO) -> None:
    """Строка журнала `[ЧЧ:ММ:СС] текст` в stdout; `level` — уровень `logging` (по умолчанию INFO)."""
    _logger.log(level, "%s", msg)


def ssl_context() -> ssl.SSLContext:
    """python.org-сборка Python не видит системные сертификаты: берём /etc/ssl/cert.pem, если он есть
    (на Linux его нет — тогда сертификаты по умолчанию)."""
    return ssl.create_default_context(cafile=CAFILE if Path(CAFILE).exists() else None)


def net_reason(exc: BaseException) -> str:
    """Причина сетевой ошибки для сообщения и журнала, коротко: у `URLError` — его `reason` (`gaierror: [Errno 8]
    …`, `SSLError: …`), у прочих — класс и текст. Ссылки вырезаются: у ссылки загрузки S3 подпись и токен в
    параметрах, в журнал её писать нельзя."""
    raw: object = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    name = type(raw).__name__ if isinstance(raw, BaseException) else type(exc).__name__
    text = _LINK.sub("<ссылка>", str(raw)).strip()
    out = f"{name}: {text}" if text and text != name else name
    return out if len(out) <= REASON_MAX else out[: REASON_MAX - 1] + "…"
