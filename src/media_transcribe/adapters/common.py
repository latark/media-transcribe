"""Общее для адаптеров: строка журнала со временем, TLS-контекст, причина сетевой ошибки, запуск yt-dlp,
признак «нет места» в выводе программы.

Только стандартная библиотека: модуль загружают и `tools/krisp_*.py`, которые запускают `python3 -I`
без окружения проекта.
"""

import os
import re
import ssl
import sys
import urllib.error
from collections.abc import Callable
from datetime import datetime

type Log = Callable[[str], object]

CAFILE = "/etc/ssl/cert.pem"
REASON_MAX = 200
_LINK = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.I)

# yt-dlp — модулем из окружения службы, а не первым `yt-dlp` в PATH: под launchd PATH другой, а версия из
# `uv.lock` (её обновляет `uv lock --upgrade-package yt-dlp`) — та, с которой служба проверена. Без `-P` Python:
# у yt-dlp свой `-P <папка>`, и один флаг дважды в команде путал бы её разбор (подделки в тестах ищут `-P`).
YTDLP: tuple[str, ...] = (sys.executable, "-m", "yt_dlp")
# Диск полон: «No space left on device», «[Errno 28]» в выводе программы (yt-dlp, ffmpeg) — `DISK_FULL`, пауза очереди.
NO_SPACE = re.compile(r"no space left|errno 28", re.I)


def log(msg: str) -> None:
    """Строка журнала `[ЧЧ:ММ:СС] текст` — как `log()` в expert-corpus/add.py."""
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def ssl_context() -> ssl.SSLContext:
    """python.org-сборка Python не видит системные сертификаты: берём /etc/ssl/cert.pem, если он есть
    (на Linux его нет — тогда сертификаты по умолчанию)."""
    return ssl.create_default_context(cafile=CAFILE if os.path.exists(CAFILE) else None)


def net_reason(exc: BaseException) -> str:
    """Причина сетевой ошибки для сообщения и журнала, коротко: у `URLError` — его `reason` (`gaierror: [Errno 8]
    …`, `SSLError: …`), у прочих — класс и текст. Ссылки вырезаются: у ссылки загрузки S3 подпись и токен в
    параметрах, в журнал её писать нельзя."""
    raw: object = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    name = type(raw).__name__ if isinstance(raw, BaseException) else type(exc).__name__
    text = _LINK.sub("<ссылка>", str(raw)).strip()
    out = f"{name}: {text}" if text and text != name else name
    return out if len(out) <= REASON_MAX else out[: REASON_MAX - 1] + "…"
