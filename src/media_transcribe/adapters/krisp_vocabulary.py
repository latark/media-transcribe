"""Термины → словарь Krisp (порт `app.ports.Vocabulary`): мост `krisp.vocabulary`, `vocabularyAdd`,
`vocabularyRemove`. Выключено по умолчанию (настройка `krisp_vocabulary`): в пробе 29.12.2026 словарь на
загруженные файлы не подействовал (docs/krisp-api.md, «Словарь»).

- Свои слова — только те, что записаны в журнале `<MT_HOME>/krisp-vocabulary.jsonl` после добавления мостом.
  Чужие (набранные на сайте, из расшифровки, системные) не меняются и не убираются.
- Предел словаря (`limit` из ответа Krisp) соблюдается: место освобождают только свои слова, не встречавшиеся в
  заданиях `KEEP_DAYS` дней, начиная с самых давних. Нет таких — новые слова не добавляются.
- Слово, от которого отказались Krisp (обычное слово: `WORDS_ARE_NOT_ALLOWED`) или проверка моста, второй раз не
  предлагается; остальные слова добавляются дальше.
"""

import json
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Final, cast

from ..core import errors as E
from ..core.errors import MTError
from ..core.terms import vocabulary_words
from .bridge import Bridge

type JSON = dict[str, Any]

JOURNAL: Final = "krisp-vocabulary.jsonl"
KEEP_DAYS: Final = 30
ADD_MAX: Final = 100  # слов за один раз: каждое — отдельная запись через мост


class KrispVocabulary:
    def __init__(self, path: Path, bridge: Bridge, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self.bridge = bridge
        self.clock = clock
        self._lock = threading.Lock()

    def _note(self, **entry: Any) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": self.clock(), **entry}, ensure_ascii=False) + "\n")

    def _journal(self) -> tuple[dict[int, tuple[str, float]], set[str]]:
        """(свои слова: id → (слово, когда встречалось в последний раз), отвергнутые Krisp слова)."""
        own: dict[int, tuple[str, float]] = {}
        refused: set[str] = set()
        text = self.path.read_text(encoding="utf-8") if self.path.is_file() else ""
        for line in text.splitlines():
            try:
                entry = cast(JSON, json.loads(line))
                event, at = entry["event"], float(entry["at"])
                if event == "added":
                    own[int(entry["id"])] = (str(entry["value"]), at)
                elif event == "used" and int(entry["id"]) in own:
                    own[int(entry["id"])] = (own[int(entry["id"])][0], at)
                elif event == "removed":
                    own.pop(int(entry["id"]), None)
                elif event == "refused":
                    refused.add(str(entry["value"]).casefold())
            except ValueError, KeyError, TypeError:
                continue  # недописанная строка после падения
        return own, refused

    def _read(self) -> tuple[list[JSON], int]:
        res = self.bridge.call("krisp.vocabulary", {})
        data = cast(JSON, res) if isinstance(res, dict) else {}
        rows, limit = data.get("rows"), data.get("limit")
        if not isinstance(rows, list) or not isinstance(limit, int):
            raise MTError(E.SHAPE, "мост krisp.vocabulary: нет rows или limit")
        return cast(list[JSON], rows), limit

    def push(self, terms: Sequence[str], language: str | None) -> JSON:
        """Слова терминов, которых в словаре нет, — в словарь. Итог: `{"added": [...], "removed": [...]}`."""
        words = vocabulary_words(terms)
        added: list[str] = []
        removed: list[str] = []
        if not words:
            return {"added": added, "removed": removed}
        with self._lock:
            rows, limit = self._read()
            own, refused = self._journal()
            present = {str(r.get("value", "")).casefold(): r.get("id") for r in rows}
            wanted = {w.casefold() for w in words}
            for ident, (value, _) in own.items():
                if value.casefold() in wanted and present.get(value.casefold()) == ident:
                    self._note(event="used", id=ident, value=value)
            new = [w for w in words if w.casefold() not in present and w.casefold() not in refused][:ADD_MAX]
            stale = sorted(
                (at, ident, value)
                for ident, (value, at) in own.items()
                if value.casefold() not in wanted
                and present.get(value.casefold()) == ident
                and at <= self.clock() - KEEP_DAYS * 86400
            )
            free = limit - len(rows)
            for _, ident, value in stale[: max(0, len(new) - free)]:
                self.bridge.call("krisp.vocabularyRemove", {"id": ident, "value": value})
                self._note(event="removed", id=ident, value=value)
                removed.append(value)
                free += 1
            for word in new:
                if free <= 0:
                    break
                if self._add(word, language):
                    added.append(word)
                    free -= 1
        return {"added": added, "removed": removed}

    def _add(self, word: str, language: str | None) -> bool:
        args: JSON = {"value": word, **({"language": language} if language else {})}
        try:
            res = self.bridge.call("krisp.vocabularyAdd", args)
        except MTError as exc:
            # проверка аргументов моста приходит без кода ошибки (INTERNAL) и называет поле `value`
            invalid = exc.code == E.INTERNAL and "value —" in exc.message
            if exc.code != E.NOT_ALLOWED and not invalid:
                raise
            self._note(event="refused", value=word)
            return False
        got = cast(JSON, res) if isinstance(res, dict) else {}
        if not isinstance(got.get("added"), bool):
            raise MTError(E.SHAPE, "мост krisp.vocabularyAdd: в ответе нет added")
        if got["added"] is not True:  # уже было — не своё
            return False
        if not isinstance(got.get("id"), int):
            raise MTError(E.SHAPE, "мост krisp.vocabularyAdd: в ответе нет id")
        self._note(event="added", id=got["id"], value=word)
        return True
