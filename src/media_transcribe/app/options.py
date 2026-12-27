"""Проверка того, что приходит от клиентов: настройки задания `add` и значения `settings_set`
(docs/reference/protocol.md). Ошибка — `MTError(BAD_REQUEST)` с понятным текстом.
"""

import re
from dataclasses import replace
from pathlib import Path
from typing import cast

from ..core import engine, language
from ..core import errors as E
from ..core.errors import MTError
from ..core.jobs import Options

FRAME_MODES = frozenset({"slides", "screen", "interval", "describe", "none"})
SUBS_MODES = frozenset({"manual", "auto", "off"})
DEFAULT_EVERY = 10
_HOST = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")


def check_options(o: Options) -> Options:
    if o.frames not in FRAME_MODES:
        raise MTError(E.BAD_REQUEST, f"frames — одно из {sorted(FRAME_MODES)}")
    if o.subs not in SUBS_MODES:
        raise MTError(E.BAD_REQUEST, f"subs — одно из {sorted(SUBS_MODES)}")
    if o.every is not None and o.every <= 0:
        raise MTError(E.BAD_REQUEST, "every — целое число секунд больше нуля")
    if o.every is not None and o.frames != "interval":
        raise MTError(E.BAD_REQUEST, "every — только для frames=interval")
    if o.out is not None and not Path(o.out).is_absolute():
        raise MTError(E.BAD_REQUEST, "out — полный путь")
    if o.lang is not None:
        o = replace(o, lang=language.check(o.lang))
    if o.engine is not None:
        o = replace(o, engine=engine.check(engine.ENGINE_SETTING, o.engine))
    if o.hotwords:
        o = replace(o, hotwords=tuple(engine.hotwords_value(list(o.hotwords))))
    if o.frames == "interval" and o.every is None:
        return replace(o, every=DEFAULT_EVERY)
    return o


def hosts_value(value: object) -> list[str]:
    """Домены владельца для `extra_hosts`: список строк вида `example.org` (без схемы, пути и пробелов)."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise MTError(E.BAD_REQUEST, 'extra_hosts — список доменов, например ["example.org"]')
    out: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str):
            raise MTError(E.BAD_REQUEST, "extra_hosts — список строк")
        host = item.strip().lower().strip(".")
        if not host:
            continue
        if not _HOST.fullmatch(host):
            raise MTError(E.BAD_REQUEST, f"«{item}» — не домен. Нужно имя сайта без http:// и без пути: example.org")
        if host not in out:
            out.append(host)
    return out


def limit_value(value: object) -> int | None:
    """Предел места Krisp в байтах: целое больше нуля; `null` — вернуть умолчание (тариф Core)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise MTError(E.BAD_REQUEST, "krisp_limit_bytes — целое число байт больше нуля или null")
    return value
