"""Общее для адаптеров: строка журнала со временем, TLS-контекст, причина сетевой ошибки.

Только стандартная библиотека: модуль загружают и `tools/krisp_*.py`, которые запускают `python3 -I`
без окружения проекта.
"""

import os
import re
import ssl
import urllib.error
from collections.abc import Callable
from datetime import datetime

type Log = Callable[[str], object]

CAFILE = "/etc/ssl/cert.pem"
REASON_MAX = 200
_LINK = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.I)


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
