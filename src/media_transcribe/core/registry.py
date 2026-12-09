"""Реестр «уже расшифровывали»: правила сверки (docs/architecture.md, «Реестр и дубли», ADR 0008).

Сверка по названию и длительности — как `find_existing` в expert-corpus (`render.norm_title`, `same_length`):
название сводится к строчным буквам и цифрам (ё → е, остальное — пробел), короче `MIN_TITLE` знаков не
сравнивается; длительности совпадают, если расходятся не больше чем на 3 % большей из них или на 20 с.
Ядро без ввода-вывода: что лежит на диске и в базе, проверяет служба.
"""

import re

# Короче — не сравниваем: «Лекция 1», «Вебинар», «IMG_1234» совпадают у разных записей.
MIN_TITLE = 12
TOLERANCE = 0.03  # ±3 % длительности
TOLERANCE_SECONDS = 20.0  # и не меньше ±20 с
_NOT_WORD = re.compile(r"[^a-zа-я0-9]+")


def norm_title(title: str | None) -> str:
    """Название для сверки: строчные, ё → е, всё, кроме латиницы, кириллицы и цифр, — один пробел."""
    return _NOT_WORD.sub(" ", (title or "").lower().replace("ё", "е")).strip()


def comparable(norm: str) -> bool:
    """Нормализованное название достаточно длинное, чтобы по нему сверять."""
    return len(norm) >= MIN_TITLE


def same_length(a: float | None, b: float | None) -> bool:
    """Длительности одной записи: обе известны и расходятся не больше чем на max(20 с, 3 % большей)."""
    if not a or not b or a <= 0 or b <= 0:
        return False
    return abs(a - b) <= max(TOLERANCE_SECONDS, TOLERANCE * max(a, b))


def legacy_key(folder: str) -> str:
    """Ключ записи из папки результата без блока `source` (до 09.12.2026): по нему сверяется только название."""
    return f"legacy:{folder}"


def is_legacy(key: str) -> bool:
    return key.startswith("legacy:")
