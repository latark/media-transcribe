"""Место в хранилище Krisp (docs/architecture.md, «Krisp»: место; протокол — операция `krisp_space`).

Официальный Meeting API размера встреч не отдаёт (в `GET /meetings` только `duration`, сверено с документацией
04.12.2026). Размер есть в строках внутреннего списка сайта `POST /v2/meetings/list` — поле `storage_size`
(байты; разведка 29.11.2026, HANDOFF steno-transcribe), его читает мост. Здесь — сумма по строкам и проверка
их формы: строка без `id` или с `storage_size` не числом — `SHAPE` (сайт поменял API).

Тариф Core — 10 ГБ (docs/krisp-api.md); настройка `krisp_limit_bytes` меняет предел. Свободно меньше
`LOW_FREE` (15 %) — служба шлёт предупреждение.
"""

from collections.abc import Iterable, Mapping
from typing import Any, Final, cast

from . import errors as E
from .errors import MTError

CORE_LIMIT_BYTES: Final = 10 * 1000**3
LOW_FREE: Final = 0.15


def summarize(rows: Iterable[object], limit_bytes: int | None = CORE_LIMIT_BYTES) -> dict[str, Any]:
    """`{"used_bytes", "limit_bytes"?, "meetings"}` — результат `krisp_space` по протоколу."""
    used = 0
    seen: set[str] = set()
    for i, raw in enumerate(rows):
        if not isinstance(raw, Mapping):
            raise MTError(E.SHAPE, f"список встреч Krisp: строка {i} — не объект")
        row = cast(Mapping[str, Any], raw)
        mid = row.get("id")
        size = row.get("storage_size")
        if not isinstance(mid, str) or not mid:
            raise MTError(E.SHAPE, f"список встреч Krisp: у строки {i} нет id")
        if size is None:
            size = 0  # встреча без записи (заметки, календарь)
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise MTError(E.SHAPE, f"список встреч Krisp: storage_size строки {i} — не число байт")
        if mid in seen:
            continue  # страницы сдвинулись во время чтения — встречу не считаем дважды
        seen.add(mid)
        used += size
    out: dict[str, Any] = {"used_bytes": used, "meetings": len(seen)}
    if limit_bytes:
        out["limit_bytes"] = limit_bytes
    return out


def low_free(space: Mapping[str, Any]) -> bool:
    """Свободно меньше 15 % предела (предел неизвестен — не судим)."""
    limit, used = space.get("limit_bytes"), space.get("used_bytes")
    if not isinstance(limit, int) or not isinstance(used, int) or limit <= 0:
        return False
    return (limit - used) / limit < LOW_FREE
