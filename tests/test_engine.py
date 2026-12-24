"""Выбор движка и нарезка речи для модели (core/engine.py, core/local_asr.py) — чистые правила, синтетика."""

import ast
import itertools
from pathlib import Path

import pytest

from media_transcribe.core import engine, quality
from media_transcribe.core import errors as E
from media_transcribe.core import local_asr as L
from media_transcribe.core.errors import MTError

G = engine.GB


@pytest.mark.parametrize(
    ("mode", "krisp", "local", "want"),
    [
        ("auto", True, True, "krisp"),
        ("auto", False, True, "local"),
        ("auto", False, False, "krisp"),  # на Mac расшифровать нечем — Krisp (и его понятная ошибка)
        ("local", True, True, "local"),
        ("local", True, False, "local"),
        ("krisp", False, True, "krisp"),
    ],
)
def test_resolve(mode: str, krisp: bool, local: bool, want: str) -> None:
    assert engine.resolve(mode, krisp_ready=krisp, local_ready=local) == want


def test_falls_back_only_auto_local_and_system_codes() -> None:
    for code in (E.NOT_LOGGED_IN, E.KRISP_NO_SPACE, E.SHAPE, E.NO_BRIDGE, E.KRISP_NOT_CONFIGURED, E.WRONG_PROFILE):
        assert engine.falls_back("auto", "local", code), code
    assert not engine.falls_back("auto", "pause", E.NOT_LOGGED_IN)
    assert not engine.falls_back("krisp", "local", E.NOT_LOGGED_IN)  # явно выбранный Krisp молча не подменяется
    assert not engine.falls_back("local", "local", E.NOT_LOGGED_IN)
    assert not engine.falls_back("auto", "local", E.NETWORK)  # сеть — обычный повтор шага Krisp
    assert not engine.falls_back("auto", "local", E.INTERNAL)


def test_value_and_check() -> None:
    assert engine.value("engine", None) == "auto"
    assert engine.value("engine", "nonsense") == "auto"
    assert engine.value("engine", "local") == "local"
    assert engine.value("krisp_failure", "pause") == "pause"
    assert engine.value("local_model", "gigaam") == "gigaam"
    assert engine.check("engine", "krisp") == "krisp"
    assert engine.check("engine", "") is None
    assert engine.check("engine", None) is None
    for key, bad in (("engine", "whisper"), ("krisp_failure", "skip"), ("local_model", 3)):
        with pytest.raises(MTError) as err:
            engine.check(key, bad)
        assert err.value.code == E.BAD_REQUEST
        assert key in err.value.message


def test_conf_krisp_down() -> None:
    assert not engine.Conf().krisp_down(100.0)
    assert engine.Conf(krisp_down_until=200.0).krisp_down(100.0)
    assert not engine.Conf(krisp_down_until=200.0).krisp_down(200.0)


def test_job_engine_and_memory_need() -> None:
    assert engine.job_engine({}) == "krisp"  # задания до ADR 0009
    assert engine.job_engine({"engine": "local"}) == "local"
    assert engine.job_engine({"engine": "krisp"}) == "krisp"
    assert engine.memory_need("parakeet") == 6 * G
    assert engine.memory_need("gigaam") == 2 * G
    assert engine.memory_need("other") == 6 * G


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("31\n17179869184\n", 17179869184 * 31 // 100),
        ("100 1000", 1000),
        ("140 1000", 1000),  # доля больше 100 % — не больше объёма
        ("31", None),
        ("", None),
        ("a b", None),
        ("50 0", None),
    ],
)
def test_memory_available(text: str, want: int | None) -> None:
    assert engine.memory_available(text) == want


def test_local_words_schema_like_krisp() -> None:
    got = engine.local_words([{"w": "привет", "s": 0.5, "e": 0.9}, {"w": "мир", "s": 1.0, "e": 1.4}], "parakeet",
                             "ru", 1.2)  # fmt: skip
    assert got == {
        "engine": "parakeet",
        "language": "ru",
        "duration": 1.4,  # не меньше конца последнего слова
        "speakers": {"1": "Спикер 1"},
        "words": [{"w": "привет", "s": 0.5, "e": 0.9, "sp": "1"}, {"w": "мир", "s": 1.0, "e": 1.4, "sp": "1"}],
    }
    assert engine.local_words([], "gigaam", "en", 3.0)["speakers"] == {"1": "Speaker 1"}


def test_quality_covers_local_engines() -> None:
    """Проверка качества смотрит покрытие и у слов модели, а не только у Krisp: слова кончились на 2-й минуте
    10-минутной речи — модель расшифровала не всё; у субтитров покрытие не проверяется."""
    items = [{"w": f"с{i}", "s": i * 0.5, "e": i * 0.5 + 0.4} for i in range(240)]
    words = engine.local_words(items, "parakeet", "ru", 600.0)
    with pytest.raises(MTError) as err:
        quality.check(words, 600.0, 600.0, [])
    assert err.value.code == E.QUALITY
    assert quality.check({**words, "engine": "subtitles"}, 600.0, 600.0, [])["ok"] is True


# --- нарезка речи (core/local_asr.py) ---


def probs(*parts: tuple[float, float]) -> list[float]:
    """Вероятности по окнам: части `(секунд, вероятность)` подряд."""
    out: list[float] = []
    for seconds, p in parts:
        out += [p] * round(seconds * L.RATE / L.FRAME)
    return out


def test_speech_spans_skip_silence_and_pad() -> None:
    p = probs((2.0, 0.0), (3.0, 0.9), (2.0, 0.0), (1.0, 0.9), (2.0, 0.0))
    spans = L.speech_spans(p, len(p) * L.FRAME)
    assert len(spans) == 2
    (s1, e1), (s2, e2) = spans
    assert s1 == pytest.approx(2.0 - L.PAD, abs=0.05)
    assert e1 == pytest.approx(5.0 + L.PAD, abs=0.05)
    assert s2 == pytest.approx(7.0 - L.PAD, abs=0.05)
    assert e2 == pytest.approx(8.0 + L.PAD, abs=0.05)


def test_speech_spans_silence_only_and_short_blips() -> None:
    assert L.speech_spans(probs((10.0, 0.0)), 10 * L.RATE) == []
    assert L.speech_spans(probs((1.0, 0.0), (0.1, 0.9), (1.0, 0.0)), round(2.1 * L.RATE)) == []  # короче MIN_SPEECH


def test_speech_spans_short_pause_joins_and_tail_runs_to_end() -> None:
    p = probs((1.0, 0.9), (0.05, 0.0), (1.0, 0.9))  # пауза короче MIN_SILENCE — один участок до конца звука
    samples = len(p) * L.FRAME
    [(s, e)] = L.speech_spans(p, samples)
    assert s == 0.0
    assert e == pytest.approx(samples / L.RATE)


def test_speech_spans_hysteresis() -> None:
    """Между THRESHOLD - NEG_GAP и THRESHOLD речь не кончается."""
    p = probs((1.0, 0.9), (1.0, 0.3), (1.0, 0.9))
    assert len(L.speech_spans(p, len(p) * L.FRAME)) == 1


def test_pieces_merge_until_chunk_and_split_long() -> None:
    spans = [(0.0, 50.0), (55.0, 100.0), (110.0, 130.0)]
    assert L.pieces(spans, 120.0) == [(0.0, 100.0), (110.0, 130.0)]  # третий не влез: рез в паузе
    long = L.pieces([(10.0, 310.0)], 120.0)
    assert len(long) == 3
    assert long[0][0] == 10.0 and long[-1][1] == 310.0
    assert all(e - s <= 120.0 for s, e in long)
    assert all(a[1] == b[0] for a, b in itertools.pairwise(long))
    assert L.pieces([], 20.0) == []


def test_words_join_tokens_and_offset() -> None:
    tokens = [("▁при", 0.0, 0.2), ("вет", 0.2, 0.4), (" мир", 0.5, 0.8), ("<unk>", 0.8, 0.9), ("▁", 0.9, 0.9),
              ("▁да", 1.0, 1.2)]  # fmt: skip
    assert L.words(tokens, 10.0) == [
        {"w": "привет", "s": 10.0, "e": 10.4},
        {"w": "мир", "s": 10.5, "e": 10.8},
        {"w": "да", "s": 11.0, "e": 11.2},
    ]


def test_ends_from_starts_and_ordered() -> None:
    assert L.ends_from_starts([0.0, 0.4, 1.0], 2.0) == [0.4, 1.0, 2.0]
    assert L.ends_from_starts([0.0, 3.0], 2.0) == [3.0, 3.0]
    assert L.ends_from_starts([], 1.0) == []
    got = L.ordered([{"w": "b", "s": 2.0, "e": 2.5}, {"w": "a", "s": 1.0, "e": 1.5}])
    assert [w["w"] for w in got] == ["a", "b"]


def test_chunk_seconds_one_place() -> None:
    assert set(L.CHUNK_SECONDS) == set(engine.MODELS)


def test_rules_parse_on_python_312() -> None:
    """Процесс модели грузит этот файл в окружении Python 3.12: синтаксис новее — процесс упадёт до работы."""
    path = Path(L.__file__)
    ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 12))
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported = {
        (n.module or "") if isinstance(n, ast.ImportFrom) else a.name
        for n in ast.walk(tree)
        if isinstance(n, ast.Import | ast.ImportFrom)
        for a in n.names
    }
    assert imported <= {"collections.abc", "typing"}, imported  # только стандартная библиотека


def test_worker_parses_on_python_312() -> None:
    """Сам процесс модели тоже идёт на Python 3.12 (окружение `setup`)."""
    path = Path(engine.__file__).parent.parent / "adapters" / "asr_worker.py"
    ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 12))
