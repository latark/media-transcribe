"""Krisp: разметка расшифровки, чистка сбоев распознавания, свои встречи по журналу импорта, кто куда пишет.

Перенесено из expert-corpus (tests/test_corpus.py, tests/test_krisp_trash.py). Встречи и журналы — синтетика,
API Krisp и загрузка на S3 подменены: в сеть тест не ходит.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from media_transcribe.adapters import krisp_api as krisp
from media_transcribe.lib import MediaError

OURS = "01aaaaaaaaaaaaaaaaaaaaaaaaaaaa01"
JOB = [
    {"event": "import", "file": "a.mp3", "size": 1, "title": "corpus: Урок (2026-10-12)", "import_id": "i1"},
    {"event": "ready", "import_id": "i1", "meeting_id": OURS, "title": "corpus: Урок (2026-10-12)"},
    {"event": "ready", "import_id": "i2", "meeting_id": "01cccccccccccccccccccccccccccc03", "title": "Созвон с банком"},
]
ACTIONS = [
    {"event": "transcribed", "meeting_id": OURS, "segments": 3},
    {"event": "fetched", "meeting_id": "01bbbbbbbbbbbbbbbbbbbbbbbbbbbb02", "segments": 40},
    {"event": "trashed", "meeting_id": "01dddddddddddddddddddddddddddd04", "title": "corpus: что-то"},
]


def lines(events: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events) + "\n"


def test_krisp_segments_to_corpus_format() -> None:
    """Фрагменты Krisp склеиваются по спикеру до ~30 с, у каждого абзаца — настоящая минута."""
    meeting: dict[str, Any] = {
        "transcript": {
            "speakers": {"1": {"first_name": "Лектор", "last_name": None}},
            "segments": [
                {"speaker": 1, "text": "Первая фраза.", "start": 0.2, "end": 4.0},
                {"speaker": 1, "text": "Вторая фраза.", "start": 4.5, "end": 9.0},
                {"speaker": 1, "text": "Через минуту.", "start": 61.0, "end": 64.0},
                {"speaker": 2, "text": "Вопрос из зала.", "start": 7501.0, "end": 7505.0},
            ],
        }
    }
    assert krisp.transcript_markdown(meeting).split("\n\n") == [
        "Лектор | 00:00\nПервая фраза. Вторая фраза.",
        "Лектор | 01:01\nЧерез минуту.",
        "Speaker 2 | 125:01\nВопрос из зала.\n",
    ]


def test_krisp_words_paragraphs() -> None:
    """По словам: абзац закрывается на конце предложения после ~30 с и принудительно через 60 с."""
    meeting: dict[str, Any] = {
        "transcript": {"speakers": {}, "segments": [{"speaker": 1, "text": "…", "start": 0.1, "end": 200}]}
    }
    words: list[tuple[float, str]] = [
        (0.1, "Начало."),
        (10, "Ещё"),
        (31, "фраза."),
        (32, "Новый"),
        (40, "абзац"),
        (93, "долгий"),
        (95, "конец."),
    ]
    assert krisp.words_markdown(words, meeting).split("\n\n") == [
        "Speaker 1 | 00:00\nНачало. Ещё фраза.",
        "Speaker 1 | 00:32\nНовый абзац",
        "Speaker 1 | 01:33\nдолгий конец.\n",
    ]


def test_krisp_words_triples_take_speaker_from_third_field() -> None:
    """tools/krisp_words.py пишет тройки [секунда, слово, спикер]: раньше распаковка пар падала ValueError.
    Спикер — из третьего поля (а не из фрагмента API), `null` — из фрагмента."""
    meeting: dict[str, Any] = {
        "transcript": {
            "speakers": {"1": {"first_name": "Лектор"}, "2": {"first_name": "Гость"}},
            "segments": [{"speaker": 1, "text": "…", "start": 0.0, "end": 100}],
        }
    }
    words: list[tuple[float, str, int | None]] = [
        (0.5, "Добрый", 1),
        (1.0, "день.", 1),
        (2.0, "Вопрос", 2),
        (3.0, "можно?", 2),
        (4.0, "Да.", None),
    ]
    assert krisp.words_markdown(words, meeting).split("\n\n") == [
        "Лектор | 00:00\nДобрый день.",
        "Гость | 00:02\nВопрос можно?",
        "Лектор | 00:04\nДа.\n",
    ]


def test_clean_text_drops_asr_filler_keeps_punctuation() -> None:
    """Сбой распознавания «Продолжение следует…» убирается, точки и вопросы настоящей речи — на месте."""
    assert (
        krisp.clean_text("Продолжение следует... Суд выселит. Продолжение следует. А дети?") == "Суд выселит. А дети?"
    )
    assert krisp.clean_text("Продолжение следует... Продолжение следует...") == ""


def test_own_meetings_only_ready_with_corpus_title(tmp_path: Path) -> None:
    job = tmp_path / "krisp-imports.jsonl"
    job.write_text(lines(JOB), encoding="utf-8")
    assert krisp.own_meetings(job) == {OURS}


def test_own_meetings_without_journal(tmp_path: Path) -> None:
    assert krisp.own_meetings(tmp_path / "нет.jsonl") == set()


def test_own_meetings_needs_explicit_journal() -> None:
    """По умолчанию ничего не читается: журнал импорта задания передаётся явно."""
    with pytest.raises(TypeError):
        krisp.own_meetings()  # pyright: ignore[reportCallIssue] — проверяем отказ без аргумента


def test_actions_journal_never_makes_meeting_own(tmp_path: Path) -> None:
    """Перепутали журнал действий с журналом импорта — fetched, transcribed и trashed не в счёт."""
    actions = tmp_path / "journal.jsonl"
    actions.write_text(lines(ACTIONS), encoding="utf-8")
    assert krisp.own_meetings(actions) == set()


class _Put:
    def read(self) -> bytes:
        return b""


def test_import_writes_job_and_imports_fetch_writes_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Импорт — в журнал импорта и журнал задания, fetch — только в журнал действий."""
    state = tmp_path / "state"
    monkeypatch.setattr(krisp, "JOURNAL", state / "journal.jsonl")
    monkeypatch.setattr(krisp, "IMPORTS", state / "imports.jsonl")
    job = tmp_path / "work" / "krisp-imports.jsonl"
    answers: dict[str, dict[str, Any]] = {
        "POST /import": {"import_id": "i1", "url": "https://s3.test/put"},
        "GET /import/i1/status": {"status": "ready", "meeting_id": OURS},
        f"GET /meetings/{OURS}?fields=transcript": {"transcript": {"segments": [{"text": "а"}]}},
        f"GET /meetings/{OURS}?fields=title,duration,language,transcript": {"transcript": {"segments": []}},
    }

    def api(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        return answers[f"{method} {path}"]

    def put(*_a: object, **_k: object) -> _Put:
        return _Put()

    def quiet(*_a: object) -> None:
        return None

    monkeypatch.setattr(krisp, "_call", api)
    monkeypatch.setattr(krisp.urllib.request, "urlopen", put)
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    assert krisp.import_file(audio, "corpus: Урок", log=quiet, job_imports=job) == OURS
    krisp.fetch(OURS)
    assert krisp.own_meetings(job) == {OURS}
    assert krisp.own_meetings(state / "imports.jsonl") == {OURS}
    actions = [json.loads(x)["event"] for x in (state / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
    assert actions == ["transcribed", "fetched"]
    assert "fetched" not in job.read_text(encoding="utf-8")


def test_krisp_errors_are_media_errors() -> None:
    """Вызывающий ловит все ошибки пакета одним `except MediaError`."""
    assert issubclass(krisp.KrispError, MediaError)
    assert issubclass(krisp.Processing, krisp.KrispError)
    assert krisp.KEYCHAIN_SERVICE == "expert-corpus-krisp"
