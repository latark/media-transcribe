"""Общее для адаптеров: строка журнала со временем и TLS-контекст.

Только стандартная библиотека: модуль загружают и `tools/krisp_*.py`, которые запускают `python3 -I`
без окружения проекта.
"""

import os
import ssl
from collections.abc import Callable
from datetime import datetime

type Log = Callable[[str], object]

CAFILE = "/etc/ssl/cert.pem"


def log(msg: str) -> None:
    """Строка журнала `[ЧЧ:ММ:СС] текст` — как `log()` в expert-corpus/add.py."""
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def ssl_context() -> ssl.SSLContext:
    """python.org-сборка Python не видит системные сертификаты: берём /etc/ssl/cert.pem, если он есть
    (на Linux его нет — тогда сертификаты по умолчанию)."""
    return ssl.create_default_context(cafile=CAFILE if os.path.exists(CAFILE) else None)
