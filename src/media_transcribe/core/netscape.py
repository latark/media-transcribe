"""Cookies моста → файл формата Netscape (`cookies.txt`) для `yt-dlp --cookies` (ADR 0006). Без ввода-вывода.

Строка: `домен ⇥ TRUE|FALSE (поддомены) ⇥ путь ⇥ TRUE|FALSE (secure) ⇥ срок ⇥ имя ⇥ значение`. Поддомены — TRUE, если
домен начинается с точки; срок `null` (сессионная) — 0; httpOnly — приставка `#HttpOnly_` у домена (её понимает yt-dlp).
Значения в сообщения об ошибках не попадают: только номер записи и имя поля.
"""

from typing import Any, cast

from . import errors as E
from .errors import MTError

HEADER = "# Netscape HTTP Cookie File"
_FORBIDDEN = ("\t", "\n", "\r", "\x00")


def _text(row: dict[str, Any], field: str, index: int, *, allow_empty: bool = False) -> str:
    value = row.get(field)
    if not isinstance(value, str) or (not value and not allow_empty) or any(c in value for c in _FORBIDDEN):
        raise MTError(E.SHAPE, f"мост youtube.cookies: cookie №{index} — поле {field} неверное")
    return value


def _expires(value: object, index: int) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise MTError(E.SHAPE, f"мост youtube.cookies: cookie №{index} — поле expirationDate неверное")
    return int(value)


def _flag(value: bool) -> str:
    return "TRUE" if value else "FALSE"


def netscape(cookies: list[object]) -> str:
    """Текст `cookies.txt`. Не объект или поле не той формы — `MTError(SHAPE)` без значений."""
    lines = [HEADER, ""]
    for i, raw in enumerate(cookies, 1):
        if not isinstance(raw, dict):
            raise MTError(E.SHAPE, f"мост youtube.cookies: cookie №{i} — не объект")
        row = cast(dict[str, Any], raw)
        domain = _text(row, "domain", i)
        name = _text(row, "name", i)
        value = _text(row, "value", i, allow_empty=True)
        path = _text(row, "path", i) if row.get("path") else "/"
        shown = ("#HttpOnly_" if row.get("httpOnly") is True else "") + domain
        fields = (
            shown,
            _flag(domain.startswith(".")),
            path,
            _flag(row.get("secure") is True),
            str(_expires(row.get("expirationDate"), i)),
            name,
            value,
        )
        lines.append("\t".join(fields))
    return "\n".join(lines) + "\n"
