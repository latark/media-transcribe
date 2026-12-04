"""Ответ операции моста `krisp.tree` → `words.json` (docs/krisp-api.md, «Разведка страницы встречи 29.11.2026»).

Мост отдаёт из дерева блоков встречи только нужное (browser-bridge, `extension/modules/krisp.js`):

    {"id", "name", "status", "duration", "meeting_source", "app_name", "deleted_at", "hard_delete_at",
     "transcripts": [{"id", "status", "language", "processor", "variant", "updated_at",
                      "speech_data": [{"speakerIndex": 0,
                                       "speech": {"start", "end", "text", "confidence": [...],
                                                  "wordStartTime": [...]}}] | null}],
     "speakers": <speakers_map.content.data> | null}

Это скрытое API сайта: Krisp может поменять его без предупреждения. Поэтому форма проверяется строго, и
любое несовпадение — `MTError(SHAPE)`: служба ставит очередь на паузу и шлёт уведомление, а не пишет
расшифровку из того, что удалось угадать. Расшифровка ещё не готова (нет блока со статусом `uploaded`) —
`INTERNAL` (временная: шаг повторится).

Слова и времена Krisp делит по-разному у части реплик (знаки, дефисы; ~15 % на вебинаре 14.10.2026): число
слов текста и число `wordStartTime` не совпадает. Тогда время слова — по его месту в реплике (как
`tools/krisp_words.py`). Конец слова — начало следующего слова реплики, у последнего — конец реплики.

Имена спикеров (`speakers_map`) — справочные: их форма не разведана, поэтому разбираются по-доброму
(строка или объект с `name`/`first_name`/`last_name` по номеру спикера); что не разобралось — «Спикер N»,
переименовать можно командой `speakers`.

Номер спикера (`sp` и ключ `speakers`) — с единицы: `speakerIndex` Krisp + 1. Так номер в `words.json`, подпись
«Спикер N» в `transcript.md` и ключ команды `speakers` совпадают (до 04.12 подпись была на единицу больше `sp`).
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
    """Номер спикера в `words.json` — с единицы, как в подписи `transcript.md` («Спикер 1»); у Krisp — с нуля."""
    if v is None:
        return "1"
    if isinstance(v, bool) or not isinstance(v, int | str) or (isinstance(v, int) and v < 0):
        raise _shape(f"speakerIndex — не номер ({v!r})")
    return _human(str(v))


def _human(key: str) -> str:
    return str(int(key) + 1) if key.isdigit() else key


def _replica_words(i: int, raw: object) -> list[dict[str, Any]]:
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
        return []
    if not times:
        raise _shape(f"speech_data[{i}]: текст есть, а wordStartTime пуст")
    starts: list[float] = []
    for k in range(len(tokens)):
        j = k if len(tokens) == len(times) else min(len(times) - 1, round(k * len(times) / len(tokens)))
        starts.append(times[j])
    words: list[dict[str, Any]] = []
    for k, token in enumerate(tokens):
        s = starts[k]
        e = starts[k + 1] if k + 1 < len(starts) else max(end, s)
        words.append({"w": token, "s": round(s, 3), "e": round(max(e, s), 3), "sp": sp})
    return words


def _speakers(raw: object) -> dict[str, str]:
    """Имена по номеру спикера — что удалось разобрать (см. шапку)."""
    items: list[tuple[str, object]] = []
    if isinstance(raw, Mapping):
        items = [(str(k), v) for k, v in cast(Mapping[object, object], raw).items()]
    elif isinstance(raw, list):
        items = [(str(k), v) for k, v in enumerate(cast(list[object], raw))]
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
            out[_human(slot)] = name.strip()
    return out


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
    for i, raw in enumerate(_list(speech, "speech_data")):
        words.extend(_replica_words(i, raw))
    words.sort(key=lambda w: (w["s"], w["e"]))
    language = transcript.get("language")
    return {
        "engine": "krisp",
        "language": language if isinstance(language, str) and language else "ru",
        "duration": max((w["e"] for w in words), default=0.0),
        "speakers": _speakers(t.get("speakers")),
        "words": words,
    }
