"""Язык расшифровки задания (docs/architecture.md, «Задание: язык»).

Krisp расшифровывает на том языке, который ему назвали при загрузке (`POST /import`, поле `language`), и не
определяет его сам: английский ролик с `language: "ru"` 05.12.2026 вернулся русским переводом. Поэтому язык —
свойство задания, одно на все его куски:

- задан владельцем (`add --lang xx`, операция `add {lang}`) — он;
- иначе — язык записи из сведений yt-dlp (`language` в `-J`), обрезанный до двух букв (`en-US` → `en`);
- иначе (файл, Telegram, площадка языка не знает, код не из двух букв) — `ru`.

Код — двухбуквенный ISO 639-1 в нижнем регистре. Какие коды принимает Krisp Meeting API, в репозитории и
expert-corpus не записано (там только `ru` и `auto` — «определить»), поэтому служба шлёт ISO 639-1 и `auto`.
"""

import re
from typing import Final

from . import errors as E
from .errors import MTError

DEFAULT: Final = "ru"
AUTO: Final = "auto"  # Krisp определяет язык сам (docs/krisp-api.md, `POST /import`)
_CODE = re.compile(r"^[a-z]{2}$")
_SEP = re.compile(r"[-_.]")


def normalize(raw: object) -> str | None:
    """Код языка площадки → ISO 639-1: `en`, `en-US`, `EN_gb` → `en`; не двухбуквенный код — None."""
    if not isinstance(raw, str):
        return None
    head = _SEP.split(raw.strip().lower(), maxsplit=1)[0]
    return head if _CODE.fullmatch(head) else None


def check(raw: str) -> str:
    """Язык от владельца: `auto` или код ISO 639-1 (`en-US` тоже — обрежется до `en`); иначе `BAD_REQUEST`."""
    value = raw.strip().lower()
    if value == AUTO:
        return AUTO
    code = normalize(value)
    if code is None:
        raise MTError(E.BAD_REQUEST, f"lang — двухбуквенный код языка (ru, en, de…) или auto, а не {raw[:20]!r}")
    return code


def choose(explicit: str | None, probed: object) -> str:
    """Язык задания: заданный владельцем, иначе из сведений площадки, иначе `ru`."""
    return explicit or normalize(probed) or DEFAULT
