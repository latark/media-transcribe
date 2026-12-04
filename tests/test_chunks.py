"""Куски записи для Krisp без ввода-вывода: где резать, конец речи, имена встреч, склейка слов, проверка качества
по концу речи и по кускам, нумерация спикеров (core/chunks.py, core/quality.py, core/transcript.py).

Все слова и времена — синтетика.
"""

import itertools
from typing import Any

import pytest

from media_transcribe.adapters import ffmpeg
from media_transcribe.core import chunks, krisp_tree, quality, transcript
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError

# --- где резать ---


def test_short_record_is_one_piece() -> None:
    assert chunks.plan(7200.0, [], 7200) == [(0.0, 7200.0)]
    assert chunks.plan(3.0, [(1.0, 2.0)], 7200) == [(0.0, 3.0)]


def test_cut_in_middle_of_longest_pause_in_window() -> None:
    """Окно — последние 5 мин перед пределом: рез посередине самой длинной паузы в нём; пауза до окна не в счёт."""
    silences = [(6000.0, 6100.0), (6950.0, 6952.0), (7000.0, 7010.0), (7100.0, 7104.0)]
    bounds = chunks.plan(10000.0, silences, 7200)
    assert bounds == [(0.0, 7005.0), (7005.0, 10000.0)]


def test_pause_crossing_window_edges_is_clipped() -> None:
    """Пауза через границу окна или предела — считается только её часть внутри окна, рез — посередине этой части."""
    assert chunks.plan(10000.0, [(7150.0, 7300.0)], 7200)[0] == (0.0, 7175.0)
    assert chunks.plan(10000.0, [(6800.0, 6920.0)], 7200)[0] == (0.0, 6910.0)


def test_no_pause_cuts_exactly_at_limit() -> None:
    assert chunks.plan(20000.0, [], 7200) == [(0.0, 7200.0), (7200.0, 14400.0), (14400.0, 20000.0)]
    assert chunks.plan(20000.0, [(100.0, 200.0)], 7200)[0] == (0.0, 7200.0)  # пауза вне окна


def test_every_piece_within_limit_and_covers_record() -> None:
    silences = [(float(t), t + 1.5) for t in range(50, 30000, 97)]
    bounds = chunks.plan(30000.0, silences, 7200)
    assert bounds[0][0] == 0.0 and bounds[-1][1] == 30000.0
    assert all(b[1] == c[0] for b, c in itertools.pairwise(bounds))
    assert all(0 < e - s <= 7200 for s, e in bounds)


def test_window_scales_with_small_limit() -> None:
    """В тестах предел — секунды: окно — четверть предела, а не 5 минут (иначе резы сползли бы к началу)."""
    assert chunks.window_for(7200) == 300.0
    assert chunks.window_for(4) == 1.0
    assert chunks.plan(10.0, [(1.0, 1.5), (3.2, 3.8)], 4)[0] == (0.0, 3.5)


def test_same_limit_as_expert_corpus_path() -> None:
    assert chunks.KRISP_CHUNK == ffmpeg.KRISP_CHUNK == 7200


# --- конец речи и тихие куски ---


def test_speech_end() -> None:
    sil = [(10.0, 12.0), (50.0, 60.0)]
    assert chunks.speech_end(sil, 0.0, 60.0) == 50.0  # тишина до самого конца
    assert chunks.speech_end(sil, 0.0, 60.3) == 50.0  # ffmpeg закрывает тишину чуть раньше конца файла
    assert chunks.speech_end(sil, 0.0, 70.0) == 70.0  # после тишины снова звук
    assert chunks.speech_end(sil, 0.0, 11.0) == 10.0  # кусок кончается посреди паузы
    assert chunks.speech_end(sil, 52.0, 60.0) == 52.0  # кусок целиком в тишине


def test_pieces_mark_silent() -> None:
    got = chunks.pieces(10.0, [(3.2, 3.8), (6.0, 10.0)], 4)
    assert [(p["n"], p["silent"]) for p in got] == [(1, False), (2, False), (3, True)]
    assert got[1]["speech_end"] == 6.0
    assert got[2]["speech_end"] == got[2]["start"]


def test_meeting_names() -> None:
    assert chunks.meeting_name("youtube:x", "2026-12-04", 1, 1) == "mt: youtube:x (2026-12-04)"  # как до кусков
    assert chunks.meeting_name("youtube:x", "2026-12-04", 2, 3) == "mt: youtube:x #2/3 (2026-12-04)"
    # с 05.12.2026 — с номером задания: то же видео заново в тот же день — другое имя, новая загрузка
    assert chunks.meeting_name("youtube:x", "2026-12-04", 1, 1, 7) == "mt: youtube:x (2026-12-04, job 7)"
    assert chunks.meeting_name("youtube:x", "2026-12-04", 2, 3, 7) == "mt: youtube:x #2/3 (2026-12-04, job 7)"
    assert chunks.meeting_name("youtube:x", "2026-12-04", 1, 1, 7) != chunks.meeting_name("youtube:x", "2026-12-04",
                                                                                            1, 1, 8)  # fmt: skip


# --- склейка ---


def piece_words(*items: tuple[str, float, float, str]) -> dict[str, Any]:
    return {"engine": "krisp", "language": "ru", "speakers": {},
            "words": [{"w": w, "s": s, "e": e, "sp": sp} for w, s, e, sp in items]}  # fmt: skip


def test_merge_shifts_time_and_keeps_speakers_apart() -> None:
    a = piece_words(("раз", 0.0, 0.5, "1"), ("два", 1.0, 1.5, "2"))
    a["speakers"] = {"2": "Гость"}
    b = piece_words(("три", 0.2, 0.6, "1"))
    merged = chunks.merge([(1, 0.0, a), (3, 7.1, b)], 3)
    assert merged["words"] == [
        {"w": "раз", "s": 0.0, "e": 0.5, "sp": "1:1"},
        {"w": "два", "s": 1.0, "e": 1.5, "sp": "1:2"},
        {"w": "три", "s": 7.3, "e": 7.7, "sp": "3:1"},
    ]
    # «спикер 1» первого и третьего куска — разные ключи: молча в одного человека не слиты
    assert merged["speakers"] == {"1:1": "Спикер 1:1", "1:2": "Гость", "3:1": "Спикер 3:1"}
    assert merged["duration"] == 7.7
    assert merged["engine"] == "krisp"


def test_merge_one_piece_keeps_numbers() -> None:
    merged = chunks.merge([(1, 0.0, piece_words(("раз", 0.0, 0.5, "1"), ("два", 1.0, 1.5, "2")))], 1)
    assert [w["sp"] for w in merged["words"]] == ["1", "2"]
    assert merged["speakers"] == {"1": "Спикер 1", "2": "Спикер 2"}


def test_merge_sorts_overlap_at_boundary() -> None:
    """Последнее слово куска может уйти за рез: после склейки слова всё равно по порядку начала."""
    a = piece_words(("долгое", 3.4, 3.9, "1"))
    b = piece_words(("ранний", 0.0, 0.1, "1"))
    merged = chunks.merge([(1, 0.0, a), (2, 3.3, b)], 2)
    assert [w["w"] for w in merged["words"]] == ["ранний", "долгое"]


# --- нумерация спикеров: words.json = transcript.md ---


def test_speaker_number_same_in_words_and_transcript() -> None:
    """Вживую: transcript.md писал «Спикер 2», а у тех же слов в words.json было sp "1" и speakers {}.
    Теперь номер с единицы везде, и у каждого спикера есть имя в speakers — то же, что в подписи."""
    tree = {
        "id": "0123456789abcdef0123456789abcdef",
        "transcripts": [{"id": "t", "status": "uploaded", "language": "ru", "updated_at": "x", "speech_data": [
            {"speakerIndex": 0, "speech": {"start": 0, "end": 1, "text": "раз", "wordStartTime": [0]}},
            {"speakerIndex": 1, "speech": {"start": 2, "end": 3, "text": "два", "wordStartTime": [2]}},
        ]}],
        "speakers": None,
    }  # fmt: skip
    raw = krisp_tree.words_json(tree)
    words = chunks.merge([(1, 0.0, raw)], 1)
    assert [w["sp"] for w in words["words"]] == ["1", "2"]
    assert words["speakers"] == {"1": "Спикер 1", "2": "Спикер 2"}
    md = transcript.markdown(words)
    assert md == "**Спикер 1 | 00:00:00**\nраз\n\n**Спикер 2 | 00:00:02**\nдва\n"
    assert transcript.markdown(raw) == md  # и без имён в speakers подпись = ключ


# --- качество: конец речи, слова дальше звука, куски ---


def lecture(minutes: float, wpm: float = 100.0, start: float = 0.0) -> list[dict[str, Any]]:
    n = int(minutes * wpm)
    step = minutes * 60 / n
    return [{"w": f"слово{i}", "s": start + i * step, "e": start + i * step + step / 2, "sp": "1"} for i in range(n)]


def test_silence_at_end_does_not_fail_quality() -> None:
    """Час речи и 10 минут тишины в конце: по концу звука — пропуск 10 мин (dead), по концу речи — ок."""
    w = {"engine": "krisp", "words": lecture(60)}
    with pytest.raises(MTError):
        quality.check(w, 4200.0)  # без конца речи — как раньше
    q = quality.check(w, 4200.0, speech_end=3600.0)
    assert q["ok"] is True
    assert q["speech_end_seconds"] == 3600.0


def test_wpm_counts_speech_not_trailing_silence() -> None:
    """15 минут речи и 3 часа тишины после неё: по всей длине звука — около 8 слов в минуту (dead), по речи — 100."""
    w = {"engine": "krisp", "words": lecture(15)}
    audio = 15 * 60 + 3 * 3600.0
    q = quality.check(w, audio, speech_end=900.0)
    assert q["ok"] is True
    assert q["wpm"] == pytest.approx(100.0, abs=1)
    assert q["wpm_seconds"] == 900.0 and q["audio_seconds"] == audio


def test_wpm_speech_end_bounds() -> None:
    """Длина речи — не меньше конца слов и не больше звука; конца речи нет — вся длина звука."""
    assert quality.speaking(600.0, None, 500.0) == 600.0
    assert quality.speaking(600.0, 0.0, 500.0) == 600.0
    assert quality.speaking(600.0, float("nan"), 500.0) == 600.0
    assert quality.speaking(600.0, 300.0, 500.0) == 500.0  # слова дальше конца речи — по словам
    assert quality.speaking(600.0, 900.0, 500.0) == 600.0  # не длиннее звука
    assert quality.speaking(600.0, 550.0, 500.0) == 550.0


def test_wpm_too_dense_speech_still_fails() -> None:
    """Плотность — по речи: 400 слов за 60 с речи — вне 15–300, даже если звук длиной 10 минут."""
    w = {"engine": "krisp", "words": lecture(1, wpm=400)}
    with pytest.raises(MTError) as e:
        quality.check(w, 600.0, speech_end=60.0)
    assert e.value.code == E.QUALITY and "слов в минуту" in e.value.message


def test_words_end_before_speech_end_fail() -> None:
    w = {"engine": "krisp", "words": lecture(40)}  # слова до 40 мин, речь до 60
    with pytest.raises(MTError) as e:
        quality.check(w, 4200.0, speech_end=3600.0)
    assert e.value.code == E.QUALITY
    assert "раньше конца речи" in e.value.message


def test_words_beyond_audio_fail() -> None:
    """Слова дальше конца звука — не от этой записи, и конец речи раньше этого не прощает."""
    w = {"engine": "krisp", "words": lecture(60)}
    with pytest.raises(MTError) as e:
        quality.check(w, 3300.0, speech_end=3000.0)
    assert e.value.code == E.QUALITY
    assert "дольше записи" in e.value.message
    assert quality.check(w, 3600.0, speech_end=3590.0)["ok"] is True


def test_speech_end_later_than_audio_is_clamped() -> None:
    w = {"engine": "krisp", "words": lecture(10)}
    assert quality.check(w, 600.0, speech_end=10_000.0)["speech_end_seconds"] == 600.0


def three_pieces() -> list[quality.Piece]:
    return [quality.Piece(0, 3500, 3500), quality.Piece(3500, 7000, 7000), quality.Piece(7000, 10000, 10000)]


def test_each_piece_checked() -> None:
    """Средний кусок Krisp расшифровал наполовину: общий конец слов в порядке, а кусок — нет."""
    words = [*lecture(3500 / 60), *lecture(1000 / 60, start=3500), *lecture(3000 / 60, start=7000)]
    w = {"engine": "krisp", "words": words}
    assert quality.check(w, 10000.0, 10000.0)["ok"] is True  # без кусков дыру не видно
    with pytest.raises(MTError) as e:
        quality.check(w, 10000.0, 10000.0, three_pieces())
    assert "кусок 2" in e.value.message


def test_piece_without_words_but_with_speech_fails() -> None:
    words = [*lecture(3500 / 60), *lecture(3000 / 60, start=7000)]
    with pytest.raises(MTError) as e:
        quality.check({"engine": "krisp", "words": words}, 10000.0, 10000.0, three_pieces())
    assert "кусок 2: слов нет" in e.value.message


def test_piece_words_beyond_piece_end_fail() -> None:
    words = [*lecture(3500 / 60), *lecture(3500 / 60, start=3500), *lecture(3000 / 60, start=7000)]
    words[len(lecture(3500 / 60)) - 1]["e"] = 3700.0  # слово первого куска на 200 с за его концом
    with pytest.raises(MTError) as e:
        quality.check({"engine": "krisp", "words": words}, 10000.0, 10000.0, three_pieces())
    assert "кусок 1" in e.value.message and "дольше записи" in e.value.message


def test_silent_piece_without_words_ok() -> None:
    pieces = [quality.Piece(0, 3500, 3500), quality.Piece(3500, 4000, 3500)]
    q = quality.check({"engine": "krisp", "words": lecture(3500 / 60)}, 4000.0, 3500.0, pieces)
    assert q["pieces"][1] == {"n": 2, "words": 0}
