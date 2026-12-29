"""Какая версия вышла последней: список релизов GitHub (ADR 0012). Без ключа; `MT_UPDATE_URL` — другой адрес
того же формата (зеркало, проверка на копии)."""

import json
import os
import urllib.request

from ..core import releases
from .common import ssl_context

TIMEOUT = 20.0


def latest(url: str | None = None) -> releases.Release | None:
    """Последний релиз или None (релизов ещё нет). Сеть и неверный ответ — `OSError`/`ValueError`."""
    address = url or os.environ.get("MT_UPDATE_URL") or releases.RELEASES_URL
    headers = {"User-Agent": "media-transcribe", "Accept": "application/vnd.github+json"}
    req = urllib.request.Request(address, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=ssl_context()) as r:
        data = json.loads(r.read())
    if not isinstance(data, list):
        raise ValueError("ответ не список релизов")
    return releases.newest(data)  # pyright: ignore[reportUnknownArgumentType]
