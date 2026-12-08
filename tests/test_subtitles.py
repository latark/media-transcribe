"""Субтитры: разбор VTT и json3, склейка повторов авто-субтитров YouTube, выбор дорожки. Только синтетика."""

from media_transcribe.core import subtitles as sub

MANUAL_VTT = """WEBVTT

NOTE синтетический файл

1
00:00:01.000 --> 00:00:03.000
Привет, <i>всем</i>

00:00:03.500 --> 00:00:05.500
Сегодня &amp; завтра
вторая строка
"""

# Авто-субтитры YouTube: строки «нарастают», между репликами — короткие повторы по 10 мс
AUTO_VTT = """WEBVTT
Kind: captions
Language: ru

00:00:00.000 --> 00:00:02.000 align:start position:0%

привет<00:00:00.500><c> всем</c>

00:00:02.000 --> 00:00:02.010 align:start position:0%
привет всем


00:00:02.010 --> 00:00:04.000 align:start position:0%
привет всем
сегодня<00:00:03.000><c> разберём</c>

00:00:04.000 --> 00:00:04.010 align:start position:0%
сегодня разберём


00:00:04.010 --> 00:00:06.000 align:start position:0%
сегодня разберём
тему
"""


def test_vtt_cues_strip_tags_and_notes() -> None:
    cues = sub.parse_vtt(MANUAL_VTT)
    assert [(c.start, c.end) for c in cues] == [(1.0, 3.0), (3.5, 5.5)]
    assert cues[0].text == "Привет, всем"
    assert cues[1].text == "Сегодня & завтра\nвторая строка"


def test_vtt_short_timestamps_and_crlf() -> None:
    cues = sub.parse_vtt("WEBVTT\r\n\r\n01:02.500 --> 01:04.000\r\nтекст\r\n")
    assert [(c.start, c.end, c.text) for c in cues] == [(62.5, 64.0, "текст")]


def test_auto_vtt_dedupe_rolling_lines() -> None:
    cues = sub.dedupe_rolling(sub.parse_vtt(AUTO_VTT))
    assert [c.text for c in cues] == ["привет всем", "сегодня разберём", "тему"]
    words = [w["w"] for w in sub.cues_to_words(cues)]
    assert words == ["привет", "всем", "сегодня", "разберём", "тему"]


def test_dedupe_growing_line_keeps_only_new_tail() -> None:
    cues = [sub.Cue(0, 1, "раз два"), sub.Cue(1, 2, "раз два три"), sub.Cue(2, 3, "раз два три")]
    assert [c.text for c in sub.dedupe_rolling(cues)] == ["раз два", "три"]


def test_dedupe_keeps_genuine_repeat_after_other_text() -> None:
    cues = [sub.Cue(0, 1, "да"), sub.Cue(1, 2, "нет"), sub.Cue(2, 3, "да")]
    assert [c.text for c in sub.dedupe_rolling(cues)] == ["да", "нет", "да"]


def test_words_format_monotonic_and_clipped() -> None:
    # реплики перекрываются: конец первой обрезается началом второй, слова не идут назад
    cues = [sub.Cue(0, 10, "один два"), sub.Cue(4, 6, "три")]
    words = sub.cues_to_words(cues)
    assert [set(w) for w in words] == [{"w", "s", "e", "sp"}] * 3
    assert words[1]["e"] == 4.0
    assert words[2]["s"] == 4.0
    starts = [w["s"] for w in words]
    assert starts == sorted(starts)
    assert all(w["e"] >= w["s"] for w in words)


def test_build_words_header() -> None:
    data = sub.build_words([sub.Cue(0, 2, "раз два")], "ru", duration=30.0)
    assert data["engine"] == "subtitles"
    assert data["language"] == "ru"
    assert data["duration"] == 30.0
    assert data["speakers"] == {"1": "Спикер 1"}
    assert {w["sp"] for w in data["words"]} == {"1"}  # номер спикера с единицы, как у Krisp (до 08.12 — "0")
    assert sub.build_words([sub.Cue(0, 2, "one two")], "en")["speakers"] == {"1": "Speaker 1"}
    assert [w["w"] for w in data["words"]] == ["раз", "два"]


def test_json3_words_use_segment_offsets() -> None:
    data = {
        "events": [
            {"tStartMs": 0, "dDurationMs": 3000, "segs": [{"utf8": "привет"}, {"utf8": " мир", "tOffsetMs": 1000}]},
            {"tStartMs": 3000, "dDurationMs": 100, "segs": [{"utf8": "\n"}]},
            {"tStartMs": 4000, "dDurationMs": 1000, "segs": [{"utf8": "конец"}]},
            {"tStartMs": 6000},
        ]
    }
    words = sub.cues_to_words(sub.parse_json3(data))
    assert [(w["w"], w["s"], w["e"]) for w in words] == [("привет", 0.0, 1.0), ("мир", 1.0, 3.0), ("конец", 4.0, 5.0)]


# --- выбор дорожки ---


def test_manual_beats_auto() -> None:
    # ручной английский лучше авто-русского: приоритет «ручные > авто» выше приоритета языка
    assert sub.pick_track(["en"], ["ru-orig", "ru"], "auto") == sub.Track("en", False)


def test_manual_russian_beats_manual_english() -> None:
    assert sub.pick_track(["en", "ru"], [], "manual") == sub.Track("ru", False)
    assert sub.pick_track(["en-GB", "ru-RU"], [], "manual") == sub.Track("ru-RU", False)


def test_auto_only_with_auto_mode() -> None:
    assert sub.pick_track([], ["ru-orig"], "manual") is None
    assert sub.pick_track([], ["ru-orig"], "auto") == sub.Track("ru-orig", True)


def test_off_takes_nothing() -> None:
    assert sub.pick_track(["ru"], ["ru-orig"], "off") is None


def test_auto_prefers_original_over_machine_translation() -> None:
    # английский ролик: в авто-списке есть машинный перевод «ru», но русской дорожки нет
    assert sub.pick_track([], ["ru", "en-orig", "en", "de"], "auto") == sub.Track("en-orig", True)


def test_other_languages_are_ignored() -> None:
    assert sub.pick_track(["de", "fr"], ["de-orig"], "auto") is None
