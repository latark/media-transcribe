"""Поиск по готовым расшифровкам (`media-transcribe search`, docs/usage.md, «Поиск по расшифровкам»).

Чистые правила без ввода-вывода; индекс SQLite FTS5 ведёт `adapters/search_index.py`.

- Единица поиска — абзац `transcript.md` (`**Имя | ЧЧ:ММ:СС**` и текст): он не длиннее ~30 с речи, метка времени
  встречается не реже раза в минуту (`core/transcript.py`), так что найденное место — с точностью до минуты, а
  сам абзац — окружающий текст. Папка без `transcript.md`, но со `words.json` — абзацы из `transcript.markdown`.
- Запрос — слова через пробел, все должны быть в абзаце (И); `слово*` — по началу слова (у русских слов окончания
  разные, а основ индекс не знает: токенизатор `unicode61` без стемминга). Знаки и операторы FTS5 (`OR`, `NEAR`,
  кавычки) в запросе — просто текст: каждое слово идёт в кавычках, запрос не может сломать синтаксис.
- Регистр и диакритика не важны: «é» найдётся по «e» (`remove_diacritics 2`), «ё» — по «е» (`fold`: токенизатор
  снимает диакритику только с латиницы, поэтому «ё» → «е» делаем сами — и в индексе, и в запросе).
"""

import re
import unicodedata
from dataclasses import dataclass
from typing import Final

from .transcript import hhmmss

# Токенизатор индекса: буквы и цифры Unicode, без диакритики. Смена — новая версия схемы (`SCHEMA`), индекс
# пересобирается сам.
TOKENIZE: Final = "unicode61 remove_diacritics 2"
SCHEMA: Final = 1  # версия таблиц индекса (`PRAGMA user_version`)
LIMIT: Final = 20  # результатов по умолчанию
_LABEL: Final = re.compile(r"^\*\*(?P<name>.*?) \| (?P<h>\d+):(?P<m>\d{2}):(?P<s>\d{2})\*\*\s*$")
_WORD: Final = re.compile(r"\w+\*?")


@dataclass(frozen=True, slots=True)
class Passage:
    """Абзац расшифровки: начало (с от начала записи), спикер, текст."""

    start: float
    speaker: str
    text: str


def passages(markdown: str) -> list[Passage]:
    """`transcript.md` → абзацы по меткам `**Имя | ЧЧ:ММ:СС**`. Текст до первой метки и пустые абзацы
    пропускаются."""
    out: list[Passage] = []
    head: tuple[float, str] | None = None
    lines: list[str] = []

    def close() -> None:
        text = " ".join(x.strip() for x in lines if x.strip())
        if head is not None and text:
            out.append(Passage(head[0], head[1], text))

    for line in markdown.splitlines():
        m = _LABEL.match(line.strip())
        if m is None:
            lines.append(line)
            continue
        close()
        head = (int(m["h"]) * 3600 + int(m["m"]) * 60 + int(m["s"]), m["name"])
        lines = []
    close()
    return out


def printable(text: object) -> str:
    """Текст для терминала: без управляющих знаков (категория Unicode `Cc` — C0, DEL, C1), кроме перевода строки.
    Название и расшифровка — чужой текст: escape-последовательность в них не должна дойти до терминала."""
    return "".join(ch for ch in str(text) if ch == "\n" or unicodedata.category(ch) != "Cc")


def fold(text: str) -> str:
    """Текст для индекса и запроса: «ё» → «е» (остальную диакритику снимает токенизатор)."""
    return text.replace("ё", "е").replace("Ё", "Е")


def fts_query(query: str) -> str | None:
    """Запрос пользователя → выражение FTS5: каждое слово в кавычках, `слово*` — по началу. Слов нет — None."""
    terms: list[str] = []
    for raw in _WORD.findall(fold(query)):
        word = raw.rstrip("*")
        if word:
            terms.append(f'"{word}"' + ("*" if raw.endswith("*") else ""))
    return " ".join(terms) or None


def place(start: float) -> dict[str, object]:
    """Поля места в записи: секунды, `ЧЧ:ММ:СС` и минута от начала."""
    return {"at": start, "time": hhmmss(start), "minute": int(start // 60)}
