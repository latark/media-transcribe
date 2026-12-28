"""Термины в словарь Krisp (adapters/krisp_vocabulary.py): журнал своих слов, предел, чужие не трогаются."""

from pathlib import Path
from typing import Any

import pytest

from media_transcribe.adapters.bridge import Bridge
from media_transcribe.adapters.krisp_vocabulary import KEEP_DAYS, KrispVocabulary
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError


class FakeKrisp:
    def __init__(self, limit: int = 750) -> None:
        self.rows: list[dict[str, Any]] = [{"id": 1, "value": "чужое", "language": "ru"}]
        self.limit = limit
        self.next = 1
        self.sent: list[dict[str, Any]] = []

    def __call__(self, op: str, args: dict[str, Any], _timeout: float) -> object:
        if op == "krisp.vocabulary":
            return {"rows": [dict(r) for r in self.rows], "limit": self.limit, "count": len(self.rows)}
        if op == "krisp.vocabularyRemove":
            self.rows = [r for r in self.rows if r["id"] != args["id"]]
            return {"removed": True}
        self.sent.append(args)
        if args["value"] == "Обычное":
            raise MTError(E.NOT_ALLOWED, "слово не принято")
        if args["value"] == "Кривое":
            raise MTError(E.INTERNAL, "мост krisp.vocabularyAdd: krisp.vocabularyAdd: value — одно слово из букв")
        self.next += 1
        self.rows.append({"id": self.next, "value": args["value"]})
        return {"added": True, "id": self.next}


def _empty(_op: str, _args: dict[str, Any], _timeout: float) -> object:
    return {}


def _store(tmp_path: Path, krisp: FakeKrisp, now: list[float]) -> KrispVocabulary:
    return KrispVocabulary(tmp_path / "v.jsonl", Bridge(krisp), lambda: now[0])


def test_push_adds_words_once_and_remembers_refusals(tmp_path: Path) -> None:
    krisp = FakeKrisp()
    store = _store(tmp_path, krisp, [0.0])
    got = store.push(["Claude Code", "Чужое", "GPT-4o", "Обычное", "ИИ"], "ru")
    assert got == {"added": ["Claude", "Code", "GPT"], "removed": []}
    assert krisp.sent[0] == {"value": "Claude", "language": "ru"}
    krisp.sent.clear()
    assert store.push(["Claude", "Обычное"], None)["added"] == []
    assert krisp.sent == []


def test_full_vocabulary_evicts_only_own_stale_words(tmp_path: Path) -> None:
    krisp = FakeKrisp(limit=3)
    now = [0.0]
    store = _store(tmp_path, krisp, now)
    assert store.push(["Альфа", "Бета"], "ru")["added"] == ["Альфа", "Бета"]
    assert store.push(["Гамма"], "ru") == {"added": [], "removed": []}  # свои ещё свежие
    now[0] = (KEEP_DAYS + 1) * 86400.0
    assert store.push(["Бета", "Гамма", "Дельта"], "ru") == {"added": ["Гамма"], "removed": ["Альфа"]}
    assert [r["value"] for r in krisp.rows] == ["чужое", "Бета", "Гамма"]


def test_broken_answers_and_journal_lines(tmp_path: Path) -> None:
    (tmp_path / "v.jsonl").write_text('{"event": "added"\n', encoding="utf-8")
    with pytest.raises(MTError) as err:
        KrispVocabulary(tmp_path / "v.jsonl", Bridge(_empty)).push(["Альфа"], "ru")
    assert err.value.code == E.SHAPE
    assert KrispVocabulary(tmp_path / "v.jsonl", Bridge(_empty)).push([], "ru")["added"] == []


def test_apostrophe_is_plain_and_invalid_word_does_not_stop_the_rest(tmp_path: Path) -> None:
    krisp = FakeKrisp()
    store = _store(tmp_path, krisp, [0.0])
    got = store.push(["O’Reilly", "Кривое", "Альфа"], "ru")
    assert got["added"] == ["O'Reilly", "Альфа"]
    krisp.sent.clear()
    assert store.push(["O’Reilly", "Кривое"], "ru")["added"] == []
    assert krisp.sent == []
