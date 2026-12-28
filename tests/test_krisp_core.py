"""Krisp без ввода-вывода: дерево встречи → words.json, проверка качества, transcript.md, место, коды ошибок.

Все встречи — синтетика (вымышленные id и текст), ответы Krisp с настоящими встречами в репозиторий не кладём.
"""

import copy
import itertools
import re
from collections.abc import Callable
from typing import Any

import pytest
from test_quality_gaps import checked

from media_transcribe.core import errors as E
from media_transcribe.core import krisp_space, krisp_tree, quality, retry, transcript
from media_transcribe.core.errors import MTError

MID = "0123456789abcdef0123456789abcdef"


def tree(**over: Any) -> dict[str, Any]:
    """Синтетический ответ `krisp.tree` в форме моста (extension/modules/krisp.js)."""
    t: dict[str, Any] = {
        "id": MID,
        "name": "mt: youtube:AbCdEfGhI_- (2026-12-04)",
        "status": "ready",
        "duration": 10,
        "meeting_source": "upload",
        "app_name": "Manual Import",
        "deleted_at": None,
        "hard_delete_at": None,
        "transcripts": [
            {"id": "t-old", "status": "processing", "language": "ru", "updated_at": "2026-12-04T00:00:00Z",
             "speech_data": None},
            {
                "id": "t1",
                "status": "uploaded",
                "language": "ru",
                "processor": "x",
                "variant": "default",
                "updated_at": "2026-12-04T00:01:00Z",
                "speech_data": [
                    {"speakerIndex": 1,
                     "speech": {"start": 0.5, "end": 3.0, "text": "Добрый день, коллеги.", "confidence": [1, 1, 1],
                                "wordStartTime": [0.5, 1.0, 2.0]}},
                    {"speakerIndex": 2,
                     "speech": {"start": 4.0, "end": 6.0, "text": "Вопрос", "confidence": [1],
                                "wordStartTime": [4.0]}},
                ],
            },
        ],
        "speakers": {"1": {"first_name": "Анна", "last_name": "Тестова"}, "2": "Гость"},
    }  # fmt: skip
    t.update(over)
    return t


def speech(t: dict[str, Any], i: int = 0) -> dict[str, Any]:
    return t["transcripts"][1]["speech_data"][i]["speech"]


# --- krisp.tree → words.json ---


def test_tree_to_words_json() -> None:
    w = krisp_tree.words_json(tree(), MID)
    assert w["engine"] == "krisp"
    assert w["language"] == "ru"
    # Номера спикеров — с единицы (speakerIndex Krisp + 1), как в подписи transcript.md и у команды speakers.
    assert w["speakers"] == {"1": "Анна Тестова", "2": "Гость"}
    assert w["words"] == [
        {"w": "Добрый", "s": 0.5, "e": 1.0, "sp": "1"},
        {"w": "день,", "s": 1.0, "e": 2.0, "sp": "1"},
        {"w": "коллеги.", "s": 2.0, "e": 3.0, "sp": "1"},
        {"w": "Вопрос", "s": 4.0, "e": 6.0, "sp": "2"},
    ]
    assert w["duration"] == 6.0


def test_tree_mismatched_tokens_take_time_by_position() -> None:
    """Слов в тексте больше, чем времён (дефисы, знаки): время — по месту слова в реплике, по порядку."""
    t = tree()
    speech(t)["text"] = "Добрый день — коллеги и друзья"
    w = krisp_tree.words_json(t, MID)["words"]
    starts = [x["s"] for x in w if x["sp"] == "1"]
    assert len(starts) == 6
    assert starts == sorted(starts)
    assert set(starts) <= {0.5, 1.0, 2.0}


def test_tree_not_ready_is_temporary() -> None:
    t = tree()
    t["transcripts"][1]["status"] = "processing"
    with pytest.raises(MTError) as e:
        krisp_tree.words_json(t, MID)
    assert e.value.code == E.INTERNAL


def shape_mutants() -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []

    def add(name: str, change: Callable[[dict[str, Any]], object]) -> None:
        t = copy.deepcopy(tree())
        change(t)
        out.append((name, t))

    add("id не hex", lambda t: t.update(id="не-id"))
    add("чужая встреча", lambda t: t.update(id="f" * 32))
    add("transcripts не список", lambda t: t.update(transcripts={"a": 1}))
    add("готовый без speech_data", lambda t: t["transcripts"][1].update(speech_data=None))
    add("speech_data не список", lambda t: t["transcripts"][1].update(speech_data={"x": 1}))
    add("speech не объект", lambda t: t["transcripts"][1]["speech_data"][0].update(speech="текст"))
    add("text не строка", lambda t: speech(t).update(text=["Добрый"]))
    add("wordStartTime не список", lambda t: speech(t).update(wordStartTime="0.5"))
    add("время строкой", lambda t: speech(t).update(wordStartTime=["0.5", 1.0, 2.0]))
    add("время отрицательное", lambda t: speech(t).update(wordStartTime=[-1, 1.0, 2.0]))
    add("время NaN", lambda t: speech(t).update(wordStartTime=[float("nan"), 1.0, 2.0]))
    add("конец раньше начала", lambda t: speech(t).update(end=0.1))
    add("start не число", lambda t: speech(t).update(start=None))
    add("пустые времена у всех реплик", lambda t: [speech(t, i).update(wordStartTime=[]) for i in (0, 1)])
    add("спикер не номер", lambda t: t["transcripts"][1]["speech_data"][0].update(speakerIndex=[0]))
    add("спикер отрицательный", lambda t: t["transcripts"][1]["speech_data"][0].update(speakerIndex=-1))
    add("реплика не объект", lambda t: t["transcripts"][1]["speech_data"].append("реплика"))
    return out


@pytest.mark.parametrize(("name", "bad"), shape_mutants(), ids=[n for n, _ in shape_mutants()])
def test_tree_wrong_shape_is_shape(name: str, bad: dict[str, Any]) -> None:
    """Каждое отклонение формы — SHAPE (пауза очереди), а не угаданная расшифровка."""
    with pytest.raises(MTError) as e:
        krisp_tree.words_json(bad, MID)
    assert e.value.code == E.SHAPE, name


def test_tree_bad_id_without_expected_id() -> None:
    """Проба зовёт без сверки с ожидаемым id — форма id проверяется и тогда."""
    for bad in ("не-id", MID.upper(), MID + "0", MID + "\n", 123):
        with pytest.raises(MTError) as e:
            krisp_tree.words_json(tree(id=bad))
        assert e.value.code == E.SHAPE
    assert krisp_tree.words_json(tree())["words"]


def test_tree_not_object_is_shape() -> None:
    bads: list[object] = [None, [], "tree"]
    for bad in bads:
        with pytest.raises(MTError) as e:
            krisp_tree.words_json(bad, MID)
        assert e.value.code == E.SHAPE


# --- проверка качества ---


def words(n: int, step: float, engine: str = "krisp") -> dict[str, Any]:
    return {"engine": engine, "words": [{"w": f"слово{i}", "s": i * step, "e": i * step + step / 2, "sp": "0"}
                                        for i in range(n)]}  # fmt: skip


def test_quality_ok_report() -> None:
    q = quality.check(words(120, 0.5), 60.0)  # 120 слов в минуту, слова до 59.75 с
    assert q["ok"] is True
    assert q["wpm"] == 120.0
    assert q["words"] == 120


@pytest.mark.parametrize(
    ("count", "minutes", "ok"),
    [(15, 1, True), (14, 1, False), (300, 1, True), (301, 1, False)],
)
def test_quality_wpm_threshold(count: int, minutes: int, ok: bool) -> None:
    """Границы 15 и 300 слов в минуту включительно; за ними — QUALITY."""
    seconds = minutes * 60.0
    w = words(count, seconds / count, engine="subtitles")
    if ok:
        assert quality.check(w, seconds)["ok"] is True
    else:
        with pytest.raises(MTError) as e:
            quality.check(w, seconds)
        assert e.value.code == E.QUALITY


def test_quality_cover_three_percent() -> None:
    """Слова кончаются раньше звука больше чем на 3 % (и больше 15 с) — предупреждение; в пределах — ничего."""
    w = words(1200, 0.5)  # слова до ~600 с
    last_e = w["words"][-1]["e"]
    assert checked(w, last_e * 1.029)["missing"] == []
    assert len(checked(w, last_e * 1.04)["missing"]) == 1
    with pytest.raises(MTError) as e:
        quality.check(w, last_e * 0.96)  # слова дольше записи — не от этой записи
    assert e.value.code == E.QUALITY


def test_quality_cover_floor_for_short_records() -> None:
    w = words(30, 1.0)  # слова до 29.5 с
    assert checked(w, 44.0)["missing"] == []  # 3 % от 44 с — 1.3 с, но допуск не меньше 15 с
    assert len(checked(w, 46.0)["missing"]) == 1


def test_quality_cover_not_for_subtitles() -> None:
    w = words(60, 0.5, engine="subtitles")  # слова до 30 с
    assert quality.check(w, 60.0)["ok"] is True


@pytest.mark.parametrize(
    "bad",
    [
        {"engine": "krisp", "words": []},
        {"engine": "krisp", "words": [{"w": "", "s": 0, "e": 1}]},
        {"engine": "krisp", "words": [{"w": "а", "s": 2, "e": 1}]},
        {"engine": "krisp", "words": [{"w": "а", "s": 1, "e": 1}, {"w": "б", "s": 0.5, "e": 1}]},
        {"engine": "krisp", "words": [{"w": "а", "s": True, "e": 1}]},
    ],
)
def test_quality_broken_words(bad: dict[str, Any]) -> None:
    with pytest.raises(MTError) as e:
        quality.check(bad, 2.0)
    assert e.value.code == E.QUALITY


def test_quality_unknown_duration() -> None:
    for seconds in (None, 0.0, float("nan")):
        with pytest.raises(MTError) as e:
            quality.check(words(10, 1.0), seconds)
        assert e.value.code == E.QUALITY


# --- transcript.md ---


def test_transcript_paragraphs_by_speaker_and_labels() -> None:
    md = transcript.markdown(krisp_tree.words_json(tree(), MID))
    assert md == "**Анна Тестова | 00:00:00**\nДобрый день, коллеги.\n\n**Гость | 00:00:04**\nВопрос\n"


def test_transcript_label_at_least_every_minute() -> None:
    """Один спикер без точек 10 минут: подпись не реже раза в 60 с, время подписи — начало абзаца."""
    w: dict[str, Any] = {
        "speakers": {},
        "words": [{"w": "слово", "s": float(i), "e": i + 0.5, "sp": "1"} for i in range(600)],
    }
    md = transcript.markdown(w)
    stamps = [int(h) * 3600 + int(m) * 60 + int(s) for h, m, s in re.findall(r"\| (\d\d):(\d\d):(\d\d)\*\*", md)]
    assert stamps[0] == 0
    assert all(0 < b - a <= 60 for a, b in itertools.pairwise(stamps))
    assert stamps[-1] >= 540
    assert md.startswith("**Спикер 1 | 00:00:00**\n")


def test_transcript_sentence_end_after_30s() -> None:
    w = {"speakers": {"0": "Лектор"}, "words": [
        {"w": "Начало.", "s": 0.0, "e": 1, "sp": "0"},
        {"w": "Ещё", "s": 10.0, "e": 11, "sp": "0"},
        {"w": "фраза.", "s": 31.0, "e": 32, "sp": "0"},
        {"w": "Новый", "s": 32.0, "e": 33, "sp": "0"},
    ]}  # fmt: skip
    assert transcript.markdown(w) == "**Лектор | 00:00:00**\nНачало. Ещё фраза.\n\n**Лектор | 00:00:32**\nНовый\n"


def test_transcript_hours_and_unknown_speaker() -> None:
    w = {"words": [{"w": "Поздно", "s": 3725.0, "e": 3726, "sp": "7"}, {"w": "ок", "s": 3726, "e": 3727}]}
    assert transcript.markdown(w) == "**Спикер 7 | 01:02:05**\nПоздно\n\n**Спикер | 01:02:06**\nок\n"


# --- место ---


def test_space_sum_and_shape() -> None:
    rows = [{"id": "a", "storage_size": 100}, {"id": "b", "storage_size": None}, {"id": "a", "storage_size": 100}]
    assert krisp_space.summarize(rows, 1000) == {"used_bytes": 100, "meetings": 2, "limit_bytes": 1000}
    for bad in ([{"storage_size": 1}], [{"id": "a", "storage_size": "1"}], [{"id": "a", "storage_size": -1}],
                [{"id": "a", "storage_size": True}], ["a"]):  # fmt: skip
        with pytest.raises(MTError) as e:
            krisp_space.summarize(bad)
        assert e.value.code == E.SHAPE


def test_space_low_free_at_15_percent() -> None:
    assert krisp_space.low_free({"used_bytes": 86, "limit_bytes": 100})
    assert not krisp_space.low_free({"used_bytes": 85, "limit_bytes": 100})
    assert not krisp_space.low_free({"used_bytes": 99})


# --- коды ошибок и шаг опроса ---


def test_poll_delay_grows_to_five_minutes() -> None:
    assert [retry.poll_delay(n) for n in range(7)] == [30, 60, 120, 240, 300, 300, 300]
    assert retry.poll_delay(10_000) == 300


@pytest.mark.parametrize(
    ("status", "import_call", "code"),
    [
        (None, False, E.NETWORK),
        (429, False, E.NETWORK),
        (503, True, E.NETWORK),
        (401, False, E.NOT_LOGGED_IN),
        (403, True, E.KRISP_NO_SPACE),
        (403, False, E.NOT_LOGGED_IN),
        (404, False, E.UNAVAILABLE),
        (400, True, E.BAD_REQUEST),
    ],
)
def test_http_code(status: int | None, import_call: bool, code: str) -> None:
    assert retry.http_code(status, import_call=import_call) == code


def test_bridge_codes_system_ones_pause_queue() -> None:
    for code in ("NO_BRIDGE", "NOT_LOGGED_IN", "SHAPE"):
        assert retry.bridge_code(code) in retry.SYSTEM_CODES
    assert retry.bridge_code("REFUSED") == E.NOT_ALLOWED
    assert retry.bridge_code("HTTP") == E.NETWORK
    assert retry.bridge_code("что-то новое") == E.INTERNAL
    assert retry.bridge_code(None) == E.INTERNAL


def test_krisp_speaker_numbers_kept_as_is() -> None:
    """Krisp нумерует спикеров с единицы (15 встреч 10.12.2026): единственный спикер — «1», а не «2»."""
    t = tree()
    for item in t["transcripts"][1]["speech_data"]:
        item["speakerIndex"] = 1
    t["speakers"] = {"1": {}}
    w = krisp_tree.words_json(t)
    assert {x["sp"] for x in w["words"]} == {"1"}
    assert set(w.get("speakers") or {"1": ""}) == {"1"}


def test_speaker_names_as_list_count_from_one() -> None:
    t = tree()
    t["speakers"] = ["Анна", "Гость"]
    assert krisp_tree.words_json(t)["speakers"] == {"1": "Анна", "2": "Гость"}


def test_replica_without_word_times_spreads_words_over_its_span() -> None:
    """Сбой одной встречи (19.12.2026): у реплики есть текст и границы, но нет времени слов — слова ровно по отрезку."""
    t = tree()
    speech(t).update(start=0.0, end=3.0, wordStartTime=[])
    out = krisp_tree.words_json(t, MID)
    first = [w for w in out["words"] if w["sp"] == "1"]
    assert [(w["w"], w["s"], w["e"]) for w in first] == [
        ("Добрый", 0.0, 1.0),
        ("день,", 1.0, 2.0),
        ("коллеги.", 2.0, 3.0),
    ]
    assert [w["w"] for w in out["words"] if w["sp"] == "2"] == ["Вопрос"]
