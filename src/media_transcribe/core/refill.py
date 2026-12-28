"""Дорасшифровка пропуска: что вырезать и как вклеить слова (docs/architecture.md, «Дорасшифровка пропусков»,
ADR 0011). Чистые функции; звук режет и модель зовёт шаг `verifying`.

Пропуск — промежуток между словами расшифровки. Вырезается он с полями `MARGIN` (модели нужен разбег, а слово на
краю не должно оказаться разрезанным), а вклеиваются только слова, середина которых внутри самого пропуска: слова
из полей уже есть в расшифровке. Повтор соседнего слова со сдвинутым временем отсекается по тексту.

Спикер вклеенного слова — спикер ближайшего по времени слова расшифровки: локальная модель спикеров не различает,
а отдельный «неизвестный» спикер разрывал бы абзацы и путал список имён. Откуда слово взялось, видно по полю
`refill` (модель) у слова и по `refilled` в `quality.json`.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Final

MARGIN: Final = 2.5  # с: поле вокруг пропуска
SAME_WORD_SECONDS: Final = 1.0  # одинаковое слово ближе этого — то же самое слово


def window(gap: tuple[float, float], duration: float) -> tuple[float, float]:
    """Кусок звука для пропуска `gap`: с полями, в пределах записи."""
    return max(0.0, gap[0] - MARGIN), min(duration, gap[1] + MARGIN)


def _mid(w: Mapping[str, Any]) -> float:
    return (float(w["s"]) + float(w["e"])) / 2


def _plain(w: Mapping[str, Any]) -> str:
    return "".join(c for c in str(w["w"]).casefold() if c.isalnum())


def splice(
    words: Sequence[Mapping[str, Any]],
    found: Sequence[Mapping[str, Any]],
    gap: tuple[float, float],
    offset: float,
    model: str,
) -> tuple[list[dict[str, Any]], int]:
    """Слова расшифровки со словами `found` (время от начала куска, `offset` — его начало в записи), попавшими в
    пропуск `gap`, по порядку начала; второе — сколько вклеено. Повторный вызов с тем же пропуском заменяет
    вклеенное в прошлый раз, а не добавляет ещё."""
    kept = [dict(w) for w in words if not (w.get("refill") and gap[0] <= _mid(w) <= gap[1])]
    added: list[dict[str, Any]] = []
    for raw in found:
        w: dict[str, Any] = {
            "w": str(raw["w"]),
            "s": round(float(raw["s"]) + offset, 3),
            "e": round(float(raw["e"]) + offset, 3),
        }
        mid = _mid(w)
        if not gap[0] <= mid <= gap[1] or not w["w"].strip():
            continue
        if any(_plain(o) == _plain(w) and abs(_mid(o) - mid) < SAME_WORD_SECONDS for o in kept):
            continue
        near = min(kept, key=lambda o: max(float(o["s"]) - mid, mid - float(o["e"]), 0.0), default=None)
        w["sp"] = str(near.get("sp") or "1") if near else "1"
        if "c" in raw:
            w["c"] = raw["c"]
        w["refill"] = model
        added.append(w)
    return sorted([*kept, *added], key=lambda w: float(w["s"])), len(added)
