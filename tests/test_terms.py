"""Термины: сходство по звучанию, замены, отбор (core/terms.py). Только синтетические фразы."""

from typing import Any

import pytest

from media_transcribe.core import terms as T


def _words(text: str, **extra: Any) -> list[dict[str, Any]]:
    return [{"w": w, "s": float(i), "e": i + 0.5, "sp": "1", **extra} for i, w in enumerate(text.split())]


def _correct(text: str, *wanted: str, **extra: Any) -> str:
    words, _ = T.correct(_words(text, **extra), [T.Term(w) for w in wanted])
    return " ".join(w["w"] for w in words)


def test_replaces_by_sound_across_alphabets() -> None:
    assert _correct("Платформа Ziltokant и проект Мирокуп.", "Зельтоканд", "Мирокуб") == (
        "Платформа Зельтоканд и проект Мирокуб."
    )
    assert _correct("ставим кубернетис, потом докер", "Kubernetes", "Docker") == "ставим Kubernetes, потом Docker"


def test_keeps_ending_and_correct_forms() -> None:
    assert _correct("отчёт Шихудинова готов", "Шайхутдинова") == "отчёт Шайхутдинова готов"
    assert _correct("говорим о Мирокубе и Мирокубом", "Мирокуб") == "говорим о Мирокубе и Мирокубом"


def test_lowercase_term_is_not_grafted_with_endings() -> None:
    assert _correct("контекстное окно в модуле", "контекст", "модель") == "контекстное окно в модуле"


def test_no_false_replacements() -> None:
    assert _correct("идёт сессия, вот код лота", "цессия", "Клод", "лот") == "идёт сессия, вот код лота"


def test_low_confidence_lowers_threshold_and_is_logged() -> None:
    assert _correct("идёт сессия", "цессия", c=0.3) == "идёт сессия"  # обычное слово не меняется и при сомнении
    words, log = T.correct(_words("сервис квазаренг", c=0.4), [T.Term("Квазорин", "slides")])
    assert words[1]["w"] == "Квазорин"
    assert log == [{"was": "квазаренг", "became": "Квазорин", "at": 1.0, "term": "Квазорин", "source": "slides",
                    "score": log[0]["score"], "confidence": 0.4}]  # fmt: skip
    assert T.correct(_words("сервис квазаренг"), [T.Term("Квазорин", "slides")])[1] == []


def test_merged_and_split_words_keep_time() -> None:
    words, _ = T.correct(_words("берём клод код сегодня"), [T.Term("Claude Code")])
    assert [(w["w"], w["s"], w["e"]) for w in words[1:3]] == [("Claude", 1.0, 1.5), ("Code", 2.0, 2.5)]
    words, _ = T.correct(_words("наш зель токанд работает"), [T.Term("Зельтоканд")])
    assert [(w["w"], w["s"], w["e"]) for w in words] == [
        ("наш", 0.0, 0.5),
        ("Зельтоканд", 1.0, 2.5),
        ("работает", 3.0, 3.5),
    ]


def test_speaker_boundary_is_not_merged() -> None:
    words = _words("зель токанд")
    words[1]["sp"] = "2"
    assert T.correct(words, [T.Term("Зельтоканд")])[1] == []


def test_candidate_times() -> None:
    words = _words("берём клод кот сегодня и всё")
    assert T.candidate_times(words, ["Claude Code"]) == [(1.0, 2.5)]
    assert T.candidate_times(_words("берём Claude Code сегодня"), ["Claude Code"]) == []


def test_extract_names_abbreviations_latin() -> None:
    text = "Разбираем Claude Code. Гость — Андрей Куклин, ЕФРСБ и https://x.example/y. Просто слова."
    assert T.extract(text) == ["Claude", "Code", "Андрей", "Куклин", "ЕФРСБ"]
    assert T.extract("This is a plain English sentence about Docker and GitHub.") == ["GitHub"]


def test_glossary_takes_canonical_only() -> None:
    assert T.parse_glossary("# к\n- [куклин, кухлян]\n\nФедресурс\n- гис торги\n") == [
        "куклин",
        "Федресурс",
        "гис торги",
    ]


def test_collect_priority_and_limits() -> None:
    got = T.collect([("job", ["А-один"]), ("title", [f"T{i}" for i in range(60)]), ("glossary", ["а-один", "Гамма"])])
    assert got[0] == T.Term("А-один", "job")
    assert sum(t.source == "title" for t in got) == T.AUTO_MAX
    assert got[-1] == T.Term("Гамма", "glossary")


def test_redo_windows_and_splice() -> None:
    words = _words("берём это кодексом сегодня и всё", c=0.9)
    assert T.redo_windows(words, ["Codex"]) == [(0.0, 6.5, 1.0, 3.5)]
    assert T.redo_windows(words, ["Зельтоканд"]) == []
    # что исправится по тексту и так, повторно не расшифровывается
    assert T.redo_windows(_words("берём клод код сегодня", c=0.9), ["Claude Code"]) == []
    words = _words("берём клод кот сегодня и всё", c=0.9)
    again = _words("берём Claude Code сегодня утром")
    got = T.splice(words, again, 1.0, 2.5)
    assert [w["w"] for w in got] == ["берём", "Claude", "Code", "сегодня", "и", "всё"]
    assert T.splice(words, [], 1.0, 2.5) == words


def test_auto_latin_term_keeps_confident_russian_word() -> None:
    assert T.correct(_words("наш докер работает"), [T.Term("Docker", "slides")])[1] == []
    assert T.correct(_words("наш докер работает", c=0.3), [T.Term("Docker", "slides")])[1]


def test_extract_ignores_capital_headings() -> None:
    assert T.extract("КАК КУПИТЬ УЧАСТОК\nплощадка ЕФРСБ") == ["ЕФРСБ"]


@pytest.mark.parametrize(
    ("text", "term"),
    [
        ("пишем в постгрес сейчас", "Postgres"),
        ("переезд к кубернетес начался", "Kubernetes"),
        ("постгрес — отличная база", "Postgres"),
    ],
)
def test_auto_latin_term_never_replaces_confident_russian_window(text: str, term: str) -> None:
    words = _words(text, c=0.95)
    got, log = T.correct(words, [T.Term(term, "slides")])
    assert (got, log) == (words, [])


def test_replacement_keeps_service_words_and_dashes() -> None:
    assert _correct("пишем в постгрес сейчас", "Postgres") == "пишем в Postgres сейчас"
    assert _correct("переезд к кубернетес начался", "Kubernetes") == "переезд к Kubernetes начался"
    assert _correct("постгрес — отличная база", "Postgres") == "Postgres — отличная база"
    assert _correct("зель токанд работает", "Зельтоканд") == "Зельтоканд работает"


def test_title_case_line_gives_no_names() -> None:
    assert T.extract("ЕФРСБ и Обсидиан") == ["ЕФРСБ", "Обсидиан"]
    assert T.extract("How to Build Agents") == []
    assert T.extract("Как Настроить Свой Сервер\nЗдесь выступает Куклин.") == ["Куклин"]
    assert T.extract("How to Build Agents With LangGraph") == ["LangGraph"]


def test_long_transcript_scan_skips_hopeless_pairs() -> None:
    """Отсечение по длине и обрыв счёта не меняют итог."""
    assert T.similarity(("abc",), ("abcdefghij",), 0.85) == 0.0
    assert T.similarity(("pastgres",), ("pastgres",), 0.85) == 1.0
    assert T.similarity(("vpastgres",), ("pastgres",), 0.85) == T.similarity(("vpastgres",), ("pastgres",))
