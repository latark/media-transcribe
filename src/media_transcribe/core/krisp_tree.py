"""Ответ операции моста `krisp.tree` → `words.json` (docs/krisp-api.md, «Разведка страницы встречи 29.11.2026»).

Мост отдаёт из дерева блоков встречи только нужное (browser-bridge, `extension/modules/krisp.js`):

    {"id", "name", "status", "duration", "meeting_source", "app_name", "deleted_at", "hard_delete_at",
     "transcripts": [{"id", "status", "language", "processor", "variant", "updated_at",
                      "speech_data": [{"speakerIndex": 1,
                                       "speech": {"start", "end", "text", "confidence": [...],
                                                  "wordStartTime": [...]}}] | null}],
     "speakers": <speakers_map.content.data> | null}

Это скрытое API сайта: Krisp может поменять его без предупреждения. Поэтому форма проверяется строго, и
любое несовпадение — `MTError(SHAPE)`: служба ставит очередь на паузу и шлёт уведомление, а не пишет
расшифровку из того, что удалось угадать. Расшифровка ещё не готова (нет блока со статусом `uploaded`) —
`INTERNAL` (временная: шаг повторится).

Слова и времена Krisp делит по-разному у части реплик (знаки, дефисы; ~15 % на вебинаре 14.10.2026): число
слов текста и число `wordStartTime` не совпадает. Тогда время слова — по его месту в реплике. Конец слова —
начало следующего слова реплики, у последнего — конец реплики.

Имена спикеров (`speakers_map`) — справочные: их форма не разведана, поэтому разбираются по-доброму
(строка или объект с `name`/`first_name`/`last_name` по номеру спикера); что не разобралось — «Спикер N»,
переименовать можно командой `speakers`.

Номер спикера (`sp` и ключ `speakers`) — `speakerIndex` Krisp как есть: Krisp нумерует с единицы, и ключи
`speakers_map` — те же номера (15 встреч 10.12.2026, от 1 до 10 спикеров, без пропусков). До 10.12 служба
прибавляла единицу, считая счёт с нуля, — единственный спикер выходил «Спикер 2». Номер в `words.json`, подпись
«Спикер N» в `transcript.md` и ключ команды `speakers` совпадают. Имена списком (без номеров) — по месту с единицы.

Уборка (`own_upload`) по тому же ответу проверяет, что встречу можно убрать: ручная загрузка (`meeting_source`
`upload`, `app_name` `Manual Import`) и длительность совпадает с длиной куска звука. Имя встречи сверке не служит:
Krisp сам переименовывает встречу после расшифровки (живая проба 05.12.2026) — мосту передаётся имя, которое у
встречи сейчас.
"""

import math
import re
from collections.abc import Mapping
from typing import Any, cast

from . import errors as E
from .errors import MTError

READY = "uploaded"  # статус блока transcript с готовой расшифровкой (мост проверяет wordStartTime только у них)
MEETING_ID = re.compile(r"^[0-9a-f]{32}$")


def _shape(msg: str) -> MTError:
    return MTError(E.SHAPE, f"krisp.tree: {msg} — сайт Krisp поменял API?")


def _num(v: object, what: str) -> float:
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v) or v < 0:
        raise _shape(f"{what} — не неотрицательное число ({type(v).__name__})")
    return float(v)


def _obj(v: object, what: str) -> Mapping[str, Any]:
    if not isinstance(v, Mapping):
        raise _shape(f"{what} — не объект")
    return cast(Mapping[str, Any], v)


def _list(v: object, what: str) -> list[object]:
    if not isinstance(v, list):
        raise _shape(f"{what} — не список")
    return cast(list[object], v)


def pick_transcript(tree: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Готовый блок расшифровки (последний по `updated_at`) или None, если готового нет."""
    ready: list[Mapping[str, Any]] = []
    for i, raw in enumerate(_list(tree.get("transcripts"), "transcripts")):
        t = _obj(raw, f"transcripts[{i}]")
        if t.get("status") == READY:
            ready.append(t)
    if not ready:
        return None
    return max(ready, key=lambda t: str(t.get("updated_at") or ""))


def _speaker(v: object) -> str:
    """Номер спикера в `words.json` — номер Krisp (с единицы), как в подписи `transcript.md` («Спикер 1»)."""
    if v is None:
        return "1"
    if isinstance(v, bool) or not isinstance(v, int | str) or (isinstance(v, int) and v < 0):
        raise _shape(f"speakerIndex — не номер ({v!r})")
    return str(v)


def _replica_words(i: int, raw: object) -> tuple[list[dict[str, Any]], bool]:
    """Слова реплики и «время слов дал Krisp». Нет `wordStartTime` при тексте — слова ровно по отрезку
    `start…end` реплики (19.12.2026: у одной реплики встречи времён не было, у остальных были)."""
    item = _obj(raw, f"speech_data[{i}]")
    speech = _obj(item.get("speech"), f"speech_data[{i}].speech")
    text = speech.get("text")
    if not isinstance(text, str):
        raise _shape(f"speech_data[{i}].speech.text — не строка")
    times = [
        _num(t, f"speech_data[{i}].speech.wordStartTime") for t in _list(speech.get("wordStartTime"), "wordStartTime")
    ]
    start = _num(speech.get("start"), f"speech_data[{i}].speech.start")
    end = _num(speech.get("end"), f"speech_data[{i}].speech.end")
    if end < start:
        raise _shape(f"speech_data[{i}]: конец реплики раньше начала")
    sp = _speaker(item.get("speakerIndex"))
    tokens = text.split()
    if not tokens:
        return [], True
    starts: list[float] = []
    if not times:
        step = (end - start) / len(tokens)
        starts = [start + k * step for k in range(len(tokens))]
    for k in range(len(tokens) if times else 0):
        j = k if len(tokens) == len(times) else min(len(times) - 1, round(k * len(times) / len(tokens)))
        starts.append(times[j])
    # уверенность слов — подсказка исправлению терминов: нет её или другой длины — слова без неё, это не сбой
    raw_conf = speech.get("confidence")
    conf = cast(list[object], raw_conf) if isinstance(raw_conf, list) else []
    words: list[dict[str, Any]] = []
    for k, token in enumerate(tokens):
        s = starts[k]
        e = starts[k + 1] if k + 1 < len(starts) else max(end, s)
        words.append({"w": token, "s": round(s, 3), "e": round(max(e, s), 3), "sp": sp})
        c = conf[k] if len(conf) == len(tokens) else None
        if isinstance(c, int | float) and 0 <= c < 0.99:
            words[-1]["c"] = round(float(c), 3)
    return words, bool(times)


def _speakers(raw: object) -> dict[str, str]:
    """Имена по номеру спикера — что удалось разобрать (см. шапку)."""
    items: list[tuple[str, object]] = []
    if isinstance(raw, Mapping):
        items = [(str(k), v) for k, v in cast(Mapping[object, object], raw).items()]
    elif isinstance(raw, list):
        items = [(str(k + 1), v) for k, v in enumerate(cast(list[object], raw))]
    out: dict[str, str] = {}
    for key, v in items:
        slot = key
        name = ""
        if isinstance(v, str):
            name = v
        elif isinstance(v, Mapping):
            d = cast(Mapping[str, object], v)
            if isinstance(d.get("name"), str):
                name = str(d["name"])
            else:
                name = " ".join(str(d[p]) for p in ("first_name", "last_name") if isinstance(d.get(p), str) and d[p])
            idx = d.get("index", d.get("speakerIndex"))
            if isinstance(idx, int) and not isinstance(idx, bool):
                slot = str(idx)
        if name.strip():
            out[slot] = name.strip()
    return out


# --- сведения о встрече для уборки (docs/architecture.md, «Krisp», уборка) ---

UPLOAD_SOURCE = "upload"  # `meeting_source` встречи из `POST /import` (ручная загрузка)
UPLOAD_APP = "Manual Import"  # её `app_name`; та же пара — условие моста `krisp.trash`
DURATION_TOLERANCE = 0.03  # длительность встречи против длины куска: 3 %, но не меньше DURATION_FLOOR
DURATION_FLOOR = 15.0


def facts(tree: object) -> dict[str, Any]:
    """Что уборке нужно знать о встрече из ответа `krisp.tree`: имя сейчас, источник, приложение, длительность.
    Поля нет или оно не той формы — None (решает `own_upload`); сам ответ не объект — `SHAPE`."""
    t = _obj(tree, "ответ")
    name, source, app, dur = t.get("name"), t.get("meeting_source"), t.get("app_name"), t.get("duration")
    seconds: float | None = None
    if isinstance(dur, int | float) and not isinstance(dur, bool) and math.isfinite(dur) and dur >= 0:
        seconds = float(dur)
    return {
        "name": name if isinstance(name, str) and name else None,
        "meeting_source": source if isinstance(source, str) else None,
        "app_name": app if isinstance(app, str) else None,
        "duration": seconds,
    }


def duration_unit(krisp: float, seconds: float) -> str | None:
    """В каких единицах `duration` Krisp совпала с длиной куска `seconds`: `s`, `ms` или None — не совпала.

    Единицы `duration` в дереве встречи не разведаны (секунды или миллисекунды), поэтому сравниваем в обеих:
    кусок 2 ч — это 7200 или 7 200 000. Перепутать их нельзя: на тысячу различаются, а допуск — 3 %."""
    tol = max(seconds * DURATION_TOLERANCE, DURATION_FLOOR)
    if abs(krisp - seconds) <= tol:
        return "s"
    if abs(krisp / 1000 - seconds) <= tol:
        return "ms"
    return None


def own_upload(meeting_id: str, tree: object, seconds: float | None) -> dict[str, Any]:
    """Встречу можно убрать в корзину: это та встреча, ручная загрузка, длительность совпадает с куском.

    Возвращает `facts` встречи с полем `unit` (единицы длительности); иначе `MTError(NOT_ALLOWED)` с причиной —
    задание `dead`, встреча остаётся в Krisp. Ответ другой встречи — `SHAPE`."""
    t = _obj(tree, "ответ")
    if t.get("id") != meeting_id:
        raise _shape(f"пришло дерево другой встречи ({str(t.get('id'))[:40]})")
    f = facts(t)
    if f["meeting_source"] != UPLOAD_SOURCE or f["app_name"] != UPLOAD_APP:
        raise MTError(
            E.NOT_ALLOWED,
            f"встреча {meeting_id} — не ручная загрузка (meeting_source {f['meeting_source']!r}, app_name "
            f"{f['app_name']!r}) — в корзину не убираю",
        )
    if seconds is None or not math.isfinite(seconds) or seconds <= 0:
        raise MTError(E.NOT_ALLOWED, f"встреча {meeting_id}: длина куска неизвестна — сверить нечем, не убираю")
    if f["duration"] is None:
        raise MTError(E.NOT_ALLOWED, f"встреча {meeting_id}: Krisp не отдал длительность — сверить нечем, не убираю")
    unit = duration_unit(f["duration"], seconds)
    if unit is None:
        raise MTError(
            E.NOT_ALLOWED,
            f"встреча {meeting_id}: длительность {f['duration']:g} не совпала с куском {seconds:.0f} с (ни в секундах, "
            "ни в миллисекундах) — в корзину не убираю",
        )
    if f["name"] is None:
        raise MTError(E.NOT_ALLOWED, f"встреча {meeting_id}: у встречи нет имени — мосту нечего сверить, не убираю")
    return {**f, "unit": unit}


def words_json(tree: object, meeting_id: str | None = None) -> dict[str, Any]:
    """`words.json` (engine="krisp") из ответа `krisp.tree`; форма не та — SHAPE, не готово — INTERNAL."""
    t = _obj(tree, "ответ")
    tid = t.get("id")
    if not isinstance(tid, str) or not MEETING_ID.fullmatch(tid):
        raise _shape("id встречи — не 32 шестнадцатеричных знака")
    if meeting_id is not None and tid != meeting_id:
        raise _shape(f"пришло дерево другой встречи ({tid})")
    transcript = pick_transcript(t)
    if transcript is None:
        raise MTError(E.INTERNAL, f"krisp.tree: у встречи {tid} ещё нет готовой расшифровки ({READY})")
    speech = transcript.get("speech_data")
    if speech is None:
        raise _shape(f"у готовой расшифровки нет speech_data (статус {READY})")
    words: list[dict[str, Any]] = []
    timed = untimed = 0
    for i, raw in enumerate(_list(speech, "speech_data")):
        got, has_times = _replica_words(i, raw)
        words.extend(got)
        if got:
            timed += has_times
            untimed += not has_times
    if untimed and not timed:  # ни у одной реплики нет времени слов — это уже не сбой встречи, а другой ответ сайта
        raise _shape("ни у одной реплики нет wordStartTime")
    words.sort(key=lambda w: (w["s"], w["e"]))
    language = transcript.get("language")
    return {
        "engine": "krisp",
        "language": language if isinstance(language, str) and language else "ru",
        "duration": max((w["e"] for w in words), default=0.0),
        "speakers": _speakers(t.get("speakers")),
        "words": words,
    }
