"""Выбор движка и нарезка речи для модели (core/engine.py, core/local_asr.py) — чистые правила, синтетика."""

import ast
import itertools
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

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
    assert engine.memory_need("parakeet") == 4 * G
    assert engine.memory_need("gigaam") == 2 * G
    assert engine.memory_need("other") == 4 * G


VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               10000.
Pages active:                            300000.
Pages inactive:                           20000.
Pages speculative:                         5000.
Pages wired down:                        100000.
"""


@pytest.mark.parametrize(
    ("text", "want"),
    [
        (VM_STAT, 35000 * 16384),
        (VM_STAT + "Pages purgeable:                           700.\n", 35700 * 16384),  # тоже доступны
        (VM_STAT.replace("Pages speculative:                         5000.\n", ""), None),  # не все строки
        (VM_STAT.replace("page size of 16384 bytes", "page size unknown"), None),
        ("", None),
    ],
)
def test_parse_vm_stat(text: str, want: int | None) -> None:
    assert engine.parse_vm_stat(text) == want


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("17179869184\n1\n", (17179869184, 1)),
        ("8589934592\n4\n", (8589934592, 4)),
        ("17179869184\n", (17179869184, None)),
        ("", (None, None)),
        ("0\nx\n", (None, None)),
    ],
)
def test_parse_sysctl(text: str, want: tuple[int | None, int | None]) -> None:
    assert engine.parse_sysctl(text) == want


BOTH = ("parakeet", "gigaam")


@pytest.mark.parametrize(
    ("setting", "ready", "mem", "want"),
    [
        ("parakeet", (), engine.Memory(None), "parakeet"),  # ручной выбор — как есть
        ("gigaam", BOTH, engine.Memory(20 * G, 32 * G, 1), "gigaam"),
        ("auto", (), engine.Memory(20 * G, 32 * G, 1), None),
        ("auto", ("gigaam",), engine.Memory(20 * G, 32 * G, 1), "gigaam"),  # готова одна — она
        ("auto", ("parakeet",), engine.Memory(1 * G, 16 * G, 4), "parakeet"),
        ("auto", BOTH, engine.Memory(4 * G, 16 * G, 1), "parakeet"),  # ровно порог
        ("auto", BOTH, engine.Memory(4 * G - 1, 16 * G, 1), "gigaam"),
        ("auto", BOTH, engine.Memory(20 * G, 8 * G, 1), "gigaam"),  # Mac на 8 ГБ
        ("auto", BOTH, engine.Memory(20 * G, 8 * G + 1, 1), "parakeet"),
        ("auto", BOTH, engine.Memory(20 * G, None, 1), "parakeet"),  # объём не прочитан — по памяти
        ("auto", BOTH, engine.Memory(5 * G, 16 * G, 2), "parakeet"),  # предупреждение: порог + 1 ГБ
        ("auto", BOTH, engine.Memory(5 * G - 1, 16 * G, 2), "gigaam"),
        ("auto", BOTH, engine.Memory(20 * G, 16 * G, 4), "gigaam"),  # критично
        ("auto", BOTH, engine.Memory(20 * G, 16 * G, None), "gigaam"),  # давление неизвестно
        ("auto", BOTH, engine.Memory(20 * G, 16 * G, 3), "gigaam"),  # незнакомое значение
        ("auto", BOTH, engine.Memory(None, 16 * G, 1), "gigaam"),  # память неизвестна
    ],
)
def test_pick_model(setting: str, ready: tuple[str, ...], mem: engine.Memory, want: str | None) -> None:
    assert engine.pick_model(setting, ready, mem) == want


ALL = ("parakeet", "gigaam", "gigaam-multi")


@pytest.mark.parametrize(
    ("setting", "ready", "mem", "lang", "want"),
    [
        ("gigaam", ALL, engine.Memory(20 * G, 32 * G, 1), "en", "gigaam"),  # v4 знает и английский
        ("gigaam", ALL, engine.Memory(20 * G, 32 * G, 1), "de", "gigaam-multi"),  # ручной GigaAM — для языка
        ("gigaam", ALL, engine.Memory(20 * G, 32 * G, 1), "auto", "gigaam-multi"),
        ("parakeet", (), engine.Memory(None), "de", "parakeet"),
        ("auto", ALL, engine.Memory(20 * G, 32 * G, 1), "de", "parakeet"),
        ("auto", ALL, engine.Memory(1 * G, 16 * G, 1), "de", "gigaam-multi"),  # памяти мало — лёгкая для языка
        ("auto", ALL, engine.Memory(1 * G, 16 * G, 1), "en", "gigaam"),
        ("auto", ALL, engine.Memory(1 * G, 16 * G, 1), "ru", "gigaam"),
        ("auto", ALL, engine.Memory(20 * G, 8 * G, 1), "fr", "gigaam-multi"),  # Mac на 8 ГБ
        ("auto", ("gigaam",), engine.Memory(1 * G, 16 * G, 1), "de", None),  # v4 немецкого не знает
        ("auto", ("parakeet", "gigaam"), engine.Memory(1 * G, 16 * G, 1), "de", "parakeet"),
        ("auto", ("gigaam-multi",), engine.Memory(20 * G, 32 * G, 1), "ru", None),  # для русского — v4
    ],
)
def test_pick_model_by_language(
    setting: str, ready: tuple[str, ...], mem: engine.Memory, lang: str, want: str | None
) -> None:
    """Модели задание на языке, которого она не знает (GigaAM v4 — только русский и английский), не достаётся."""
    got = engine.pick_model(setting, ready, mem, lang)
    assert got == want
    assert got is None or L.speaks(got, lang)


TINY = ("parakeet", "tinyasr", "gigaam")


@pytest.mark.parametrize(
    ("setting", "ready", "mem", "lang", "want"),
    [
        ("auto", TINY, engine.Memory(20 * G, 32 * G, 1), "ru", "parakeet"),
        ("auto", TINY, engine.Memory(1 * G, 16 * G, 1), "ru", "tinyasr"),  # памяти мало — TinyASR, а не GigaAM
        ("auto", TINY, engine.Memory(20 * G, 8 * G, 1), "en", "tinyasr"),
        ("auto", TINY, engine.Memory(20 * G, 16 * G, 4), "de", "tinyasr"),
        ("auto", ("parakeet", "gigaam"), engine.Memory(1 * G, 16 * G, 1), "ru", "gigaam"),  # не готова — запас
        ("auto", ("tinyasr", "gigaam-multi"), engine.Memory(1 * G, 16 * G, 1), "auto", "gigaam-multi"),  # язык один
        ("tinyasr", (), engine.Memory(None), "ru", "tinyasr"),  # ручной выбор — как есть
        ("tinyasr", TINY, engine.Memory(20 * G, 32 * G, 1), "auto", "gigaam-multi"),
    ],
)
def test_pick_tinyasr(setting: str, ready: tuple[str, ...], mem: engine.Memory, lang: str, want: str) -> None:
    assert engine.pick_model(setting, ready, mem, lang) == want


@pytest.mark.parametrize(
    ("setting", "model", "lang", "ready", "oom", "want"),
    [
        ("auto", "parakeet", "ru", TINY, True, "tinyasr"),
        ("auto", "parakeet", "ru", ("parakeet", "gigaam"), True, "gigaam"),
        ("auto", "parakeet", "ru", TINY, False, None),  # не память — не подменяется
        ("auto", "tinyasr", "ru", TINY, False, "gigaam"),  # TinyASR упала по любой причине
        ("auto", "tinyasr", "de", ("tinyasr", "gigaam-multi"), True, "gigaam-multi"),
        ("auto", "tinyasr", "de", TINY, False, None),
        ("auto", "gigaam", "ru", TINY, True, None),
        ("tinyasr", "tinyasr", "ru", TINY, False, None),  # выбранная явно не подменяется
    ],
)
def test_fallback_model(  # noqa: PLR0913, PLR0917 — столбцы таблицы случаев
    setting: str, model: str, lang: str, ready: tuple[str, ...], oom: bool, want: str | None
) -> None:
    assert engine.fallback_model(setting, model, lang, ready, oom=oom) == want


def test_tinyasr_packs() -> None:
    assert L.TINYASR_PACK_OF["ru"] == "en-ru-uk" and L.TINYASR_PACK_OF["en"] == "en-es-it-pt"
    assert L.TINYASR_PACK_OF["bn"] == "bn" and L.TINYASR_PACK_OF["fa"] == "fa"
    assert set(L.TINYASR_PACK_OF.values()) <= set(L.TINYASR_PACKS)
    assert not L.speaks("tinyasr", "auto") and not L.speaks("tinyasr", None) and L.speaks("tinyasr", "de")


def test_candidates_and_model_meta() -> None:
    assert engine.candidates("auto") == TINY  # язык не известен — модели по умолчанию
    assert engine.candidates("auto", "ru") == TINY
    assert engine.candidates("auto", "en") == TINY
    assert engine.candidates("auto", "de") == ("parakeet", "tinyasr", "gigaam-multi")
    assert engine.candidates("auto", "auto") == ("parakeet", "gigaam-multi")
    assert engine.candidates("tinyasr") == engine.candidates("tinyasr", "ru") == ("tinyasr",)
    assert engine.candidates("tinyasr", "auto") == ("gigaam-multi",)
    assert engine.model_meta("tinyasr") == {"model": "tinyasr", "model_setting": "tinyasr"}
    assert engine.model_meta("tinyasr", "auto") == {"model": "gigaam-multi", "model_setting": "tinyasr"}
    assert engine.candidates("gigaam") == ("gigaam",)
    assert engine.candidates("gigaam", "es") == ("gigaam-multi",)
    assert engine.candidates("parakeet", "de") == ("parakeet",)
    assert engine.DEFAULT_MODELS == TINY
    assert engine.model_meta("auto") == {"model_setting": "auto"}
    assert engine.model_meta("gigaam") == {"model": "gigaam", "model_setting": "gigaam"}
    assert engine.model_meta("gigaam", "en") == {"model": "gigaam", "model_setting": "gigaam"}
    assert engine.model_meta("gigaam", "de") == {"model": "gigaam-multi", "model_setting": "gigaam"}
    assert engine.model_meta("parakeet", "de") == {"model": "parakeet", "model_setting": "parakeet"}
    assert engine.model_for_lang("gigaam", "de") == "gigaam-multi"  # язык задания поменялся после выбора
    assert engine.model_for_lang("gigaam", "en") == "gigaam"
    assert engine.model_for_lang("gigaam", "ru") == "gigaam"
    assert engine.model_for_lang("parakeet", "de") == "parakeet"
    assert engine.model_for_lang("gigaam-multi", "ru") == "gigaam-multi"
    assert ("auto", *TINY) == engine.MODEL_CHOICES  # у Multilingual своего значения настройки нет
    assert engine.DEFAULTS["local_model"] == "auto" and engine.Conf().model == "auto"
    assert engine.memory_need("tinyasr") == G // 2
    assert engine.memory_need("gigaam-multi") == 5 * G and engine.memory_need("gigaam") == 2 * G


def test_speaks() -> None:
    assert L.speaks("gigaam", "ru") and L.speaks("gigaam", "en")
    assert not L.speaks("gigaam", "de") and not L.speaks("gigaam", "auto") and not L.speaks("gigaam", None)
    assert L.speaks("gigaam-multi", "de") and L.speaks("parakeet", None)


@pytest.mark.parametrize(
    ("code", "stderr", "want"),
    [
        (3, "", "не хватило памяти"),
        (1, "Traceback\nMemoryError", "не хватило памяти"),
        (1, "libc++abi: terminating: [metal::malloc] Attempting to allocate 3 GB", "не хватило памяти"),
        (1, "std::bad_alloc", "не хватило памяти"),
        (-9, "", "процесс убит сигналом 9"),
        (1, "ValueError: плохой звук", None),
        (0, "", None),
    ],
)
def test_out_of_memory(code: int, stderr: str, want: str | None) -> None:
    assert engine.out_of_memory(code, stderr) == want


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


def test_speech_spans_silence_only() -> None:
    assert L.speech_spans(probs((10.0, 0.0)), 10 * L.RATE) == []


def test_speech_spans_keep_short_word_between_pauses() -> None:
    """Слово 0,2 с между паузами («да», «I») — короче MIN_SPEECH, но не выбрасывается: участок расширен до
    MIN_SPEECH вокруг середины и получил запас PAD."""
    p = probs((2.0, 0.0), (0.2, 0.9), (2.0, 0.0))
    [(s, e)] = L.speech_spans(p, len(p) * L.FRAME)
    mid = 2.1
    assert s == pytest.approx(mid - L.MIN_SPEECH / 2 - L.PAD, abs=0.04)
    assert e == pytest.approx(mid + L.MIN_SPEECH / 2 + L.PAD, abs=0.04)
    assert s <= 2.0 and e >= 2.2  # само слово целиком внутри
    assert L.pieces([(s, e)], L.CHUNK_SECONDS["gigaam"]) == [(round(s, 3), round(e, 3))]  # дойдёт до модели


def test_speech_spans_short_word_at_edge_and_next_to_speech() -> None:
    p = probs((0.1, 0.9), (2.0, 0.0))  # в самом начале звука: расширение не уходит за 0
    [(s, e)] = L.speech_spans(p, len(p) * L.FRAME)
    assert s == 0.0 and e == pytest.approx(L.MIN_SPEECH + L.PAD, abs=0.04)
    p = probs((1.0, 0.9), (0.3, 0.0), (0.15, 0.9), (2.0, 0.0))  # рядом с фразой — сливается с ней
    [(s, e)] = L.speech_spans(p, len(p) * L.FRAME)
    assert s == 0.0 and e == pytest.approx(1.45 + 0.05 + L.PAD, abs=0.06)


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
    assert set(L.CHUNK_SECONDS) == set(engine.MODELS) - {"tinyasr"}  # TinyASR режет сама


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


def test_long_span_whole_for_overlapping_model_and_windows() -> None:
    assert L.CHUNK_SECONDS["parakeet"] == 60.0 and L.OVERLAP_SECONDS == {
        "parakeet": 15.0,
        "gigaam": 0.0,
        "gigaam-multi": 0.0,
    }
    assert L.pieces([(0.0, 10.0), (12.0, 140.0)], 60.0, split=False) == [(0.0, 10.0), (12.0, 140.0)]
    assert L.windows(60, 60, 15) == [(0, 60)]
    assert L.windows(61, 60, 15) == [(0, 60), (45, 61)]
    assert L.windows(150, 60, 15) == [(0, 60), (45, 105), (90, 150)]
    assert L.windows(0, 60, 15) == []


def test_worker_parakeet_long_piece_goes_by_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Кусок длиннее предела — окна по 60 с с перекрытием 15 с, времена со сдвигом окна, склейка библиотеки (при
    RuntimeError — запасная); кэш MLX выключен. Модель и MLX — подделки."""
    limits: list[int] = []
    merged: list[str] = []
    sizes: list[int] = []

    def token(n: int) -> SimpleNamespace:
        return SimpleNamespace(text=f" w{n}", start=1.0, duration=0.5, end=1.5)

    def generate(mel: list[int], *, decoding_config: object) -> list[SimpleNamespace]:
        sizes.append(len(mel))
        return [SimpleNamespace(tokens=[token(len(sizes))])]

    def contiguous(a: list[object], b: list[object], *, overlap_duration: float) -> list[object]:
        assert overlap_duration == 15.0
        if not merged:
            merged.append("contiguous")
            return a + b
        raise RuntimeError("нет общего отрезка")

    def subsequence(a: list[object], b: list[object], *, overlap_duration: float) -> list[object]:
        merged.append("subsequence")
        return a + b

    def same(x: object, *_: object) -> object:
        return x

    def done() -> None:
        pass

    model = SimpleNamespace(generate=generate, preprocessor_config=None)

    def from_pretrained(_folder: str) -> SimpleNamespace:
        return model

    fakes: dict[str, object] = {
        "numpy": SimpleNamespace(),
        "mlx.core": SimpleNamespace(set_cache_limit=limits.append, clear_cache=done, array=same),
        "parakeet_mlx": SimpleNamespace(from_pretrained=from_pretrained, DecodingConfig=SimpleNamespace),
        "parakeet_mlx.audio": SimpleNamespace(get_logmel=same),
        "parakeet_mlx.alignment": SimpleNamespace(
            merge_longest_contiguous=contiguous, merge_longest_common_subsequence=subsequence
        ),
    }
    for name, fake in fakes.items():
        monkeypatch.setitem(sys.modules, name, fake)
    path = Path(engine.__file__).parent.parent / "adapters" / "asr_worker.py"
    worker = runpy.run_path(str(path))
    got = worker["Parakeet"](Path("x")).tokens(range(150), 1)  # 150 отсчётов при 1 Гц = 150 с
    assert limits == [0] and sizes == [60, 60, 60] and merged == ["contiguous", "subsequence"]
    assert got == [(" w1", 1.0, 1.5, 1.0), (" w2", 46.0, 46.5, 1.0), (" w3", 91.0, 91.5, 1.0)]


def test_hotwords_value_cleans_and_limits() -> None:
    assert engine.hotwords_value(None) == []
    assert engine.hotwords_value([" Claude \t Code ", "claude code", "", "  ", "Ёж"]) == ["Claude Code", "Ёж"]
    assert engine.hotwords_value(("a",)) == ["a"]
    assert engine.hotwords_value(["x" * engine.HOTWORD_MAX_LEN]) == ["x" * engine.HOTWORD_MAX_LEN]
    assert len(engine.hotwords_value([f"t{n}" for n in range(engine.HOTWORDS_MAX)])) == engine.HOTWORDS_MAX
    for bad in ("Kubernetes", {"a": 1}, [1], ["x" * (engine.HOTWORD_MAX_LEN + 1)], [f"t{n}" for n in range(101)]):
        with pytest.raises(MTError) as err:
            engine.hotwords_value(bad)
        assert err.value.code == E.BAD_REQUEST


def test_worker_parakeet_hotwords_beam_with_booster(monkeypatch: pytest.MonkeyPatch) -> None:
    """С терминами Parakeet идёт лучом с бустером слов: нижний регистр, вес `HOTWORD_BOOST`, словарь модели; без
    терминов — жадный поиск. Итог процесса называет, сколько терминов применено."""
    configs: list[SimpleNamespace] = []
    built: dict[str, object] = {}

    def generate(mel: list[int], *, decoding_config: SimpleNamespace) -> list[SimpleNamespace]:
        configs.append(decoding_config)
        return [SimpleNamespace(tokens=[])]

    model = SimpleNamespace(generate=generate, preprocessor_config=None, vocabulary=["▁a", "b"])

    def from_pretrained(_folder: str) -> SimpleNamespace:
        return model

    def words(weights: dict[str, float], *, boundary: bool) -> str:
        built.update(weights=weights, boundary=boundary)
        return "words"

    def prebind(f: object, machine: str) -> str:
        built["prebind"] = f
        return f"prebind({machine})"

    def lift(machine: str, vocabulary: list[str]) -> str:
        built["vocabulary"] = vocabulary
        return f"lift({machine})"

    def same(x: object, *_: object) -> object:
        return x

    def done() -> None:
        pass

    def config(decoding: object = "greedy") -> SimpleNamespace:
        return SimpleNamespace(decoding=decoding)

    def beam(*, beam_size: int, booster: object) -> SimpleNamespace:
        return SimpleNamespace(beam_size=beam_size, booster=booster)

    fakes: dict[str, object] = {
        "numpy": SimpleNamespace(),
        "mlx.core": SimpleNamespace(set_cache_limit=same, clear_cache=done, array=same),
        "parakeet_mlx": SimpleNamespace(from_pretrained=from_pretrained, DecodingConfig=config, Beam=beam),
        "parakeet_mlx.audio": SimpleNamespace(get_logmel=same),
        "parakeet_mlx.alignment": SimpleNamespace(),
        "parakeet_mlx.boost": SimpleNamespace(words=words, prebind=prebind, lift=lift),
    }
    for name, fake in fakes.items():
        monkeypatch.setitem(sys.modules, name, fake)
    path = Path(engine.__file__).parent.parent / "adapters" / "asr_worker.py"
    worker = runpy.run_path(str(path))
    hot = worker["Parakeet"](Path("x"), ["Claude Code", "MCP"])
    hot.tokens(range(10), 1)
    plain = worker["Parakeet"](Path("x"))
    plain.tokens(range(10), 1)
    assert (hot.hotwords, plain.hotwords) == (2, 0)
    assert built == {
        "weights": {"claude code": L.HOTWORD_BOOST, "mcp": L.HOTWORD_BOOST},
        "boundary": True,
        "prebind": str.lower,
        "vocabulary": ["▁a", "b"],
    }
    beam_conf, greedy_conf = configs
    assert beam_conf.decoding.beam_size == L.BEAM_SIZE
    assert beam_conf.decoding.booster == "lift(prebind(words))"
    assert greedy_conf.decoding == "greedy"


def test_worker_gigaam_names_and_language(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """GigaAM v4 и Multilingual грузятся по своим именам onnx-asr; Multilingual получает язык задания (кода нет в
    `language_slots` — `auto`); v4 (русский и английский) задание на другом языке процесс не возьмёт сам."""
    loaded: list[str] = []
    calls: list[dict[str, object]] = []

    class Model:
        def with_timestamps(self) -> Model:
            return self

        def recognize(self, samples: object, **kw: object) -> SimpleNamespace:
            calls.append(kw)
            return SimpleNamespace(tokens=[], timestamps=[])

    def load_model(name: str, folder: str, providers: list[str]) -> Model:
        loaded.append(name)
        return Model()

    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "onnx_asr", SimpleNamespace(load_model=load_model))
    worker = runpy.run_path(str(Path(engine.__file__).parent.parent / "adapters" / "asr_worker.py"))
    (tmp_path / "config.json").write_text('{"language_slots": {"ru": 1, "en": 2, "auto": 0}}', encoding="utf-8")
    worker["load"]("gigaam", tmp_path, None, "ru").tokens([0.0] * 16, 16)
    worker["load"]("gigaam", tmp_path, None, "en").tokens([0.0] * 16, 16)
    worker["load"]("gigaam-multi", tmp_path, None, "en").tokens([0.0] * 16, 16)
    worker["load"]("gigaam-multi", tmp_path, None, "ja").tokens([0.0] * 16, 16)
    assert loaded == ["gigaam-v4-e2e-rnnt"] * 2 + ["gigaam-multilingual-v2-e2e-rnnt"] * 2
    assert calls == [
        {"sample_rate": 16},
        {"sample_rate": 16},
        {"sample_rate": 16, "language": "en"},
        {"sample_rate": 16, "language": "auto"},
    ]
    with pytest.raises(RuntimeError, match="знает только en, ru"):
        worker["load"]("gigaam", tmp_path, None, "de")
