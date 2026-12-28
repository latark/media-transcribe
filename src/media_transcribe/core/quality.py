"""Проверка расшифровки перед уборкой (docs/architecture.md, «Проверка качества»: шаг `verifying`).

Уборка убирает встречу из Krisp и удаляет звук, поэтому плохую расшифровку надо поймать до неё. Но отдать ничего —
хуже, чем отдать неполное (ADR 0011): **явный брак** — `MTError(QUALITY)` и `dead`, а **подозрение на потерю речи** —
предупреждение (`missing` в отчёте), задание доходит до `done`.

Брак:
- слов нет вовсе (после дорасшифровки, `core/refill.py`);
- слово без текста, время не `0 ≤ s ≤ e`, слова не по порядку, неизвестна длительность записи;
- **слов в минуту** вне `WPM_MIN`–`WPM_MAX` — по длине речи: до конца речи (`silencedetect`), но не меньше конца
  последнего слова и не больше длины звука; конец речи неизвестен — вся длина звука. По всей длине звука считать
  нельзя: 15 минут речи и 3 часа тишины после неё дали бы около 8 слов в минуту и `dead` (до 05.12.2026). Обычная
  русская речь — 100–160 слов в минуту, лекция с паузами — 60–120, быстрый рассказчик — до 220–250. Меньше 15 —
  расшифрована малая часть или распознавание сорвалось; больше 300 — петля сбоя («Продолжение следует…» ~1700 раз
  на встрече 04.10.2026) или задвоенные слова;
- слова идут дальше конца звука (всей записи или куска, `core/chunks.py`) больше чем на допуск (`allowed`: 3 %
  длины, не меньше 15 с) — это слова не от этой записи.

Потеря речи (`COVERED`: Krisp и локальные модели; у субтитров площадки не проверяется — они кончаются раньше
заставки и титров):
1. **Подозрение** (`suspects`): промежуток без слов (от начала записи, между словами, после последнего), в котором
   не-тишины по `silencedetect` больше `GAP_SECONDS` (15 с).
2. **Подтверждение** (`heard`): `silencedetect` слышит звук, а не речь — музыка и шум тоже «не тишина». Поэтому
   в подозрительных промежутках служба зовёт детектор речи Silero VAD. Участки речи с паузами короче `GAP_JOIN` —
   один блок; блок с речью больше `GAP_SECONDS` — пропуск. Хвост судится так же, как середина: по речи после
   последнего слова, а не по концу звука (уроки «повторите за мной» с паузами и короткими звуками не тревожат).
3. Детектора нет или он не ответил — пропуском считается только конец: речи (по `silencedetect`) всей записи или
   куска, оставшейся без слов, больше допуска. Долгий промежуток посреди записи без проверки — не пропуск (музыка);
   он остаётся в `gaps` с `speech_seconds: null`.

Чистые функции: длительность записи, конец речи, тишину и куски передаёт служба (из `audio.json` и `meta.json`), речь
в подозрительных промежутках — тоже она (порт `Speech`).
"""

import math
from collections.abc import Mapping, Sequence
from typing import Any, Final, NamedTuple, cast

from . import errors as E
from .errors import MTError

WPM_MIN: Final = 15.0
WPM_MAX: Final = 300.0
COVER_TOLERANCE: Final = 0.03
COVER_FLOOR_SECONDS: Final = 15.0
# Пропуск внутри записи: речи без единого слова больше этого, с. Не доля длины: потерянные 15 с речи — потеря и в
# двухчасовой записи. Паузы речи короче `GAP_JOIN` блок речи не рвут.
GAP_SECONDS: Final = 15.0
GAP_JOIN: Final = 5.0
# Движки, у которых проверяется покрытие: Krisp и локальные модели (`core/engine.py`). У субтитров — нет (шапка).
MISSING_SPEECH: Final = "missing_speech"  # код предупреждения (docs/reference/protocol.md)
COVERED: Final = frozenset({"krisp", "parakeet", "tinyasr", "gigaam", "gigaam-multi"})


class Piece(NamedTuple):
    """Кусок записи: начало, конец и конец речи в нём — секунды от начала записи."""

    start: float
    end: float
    speech_end: float


class Gap(NamedTuple):
    """Промежуток без слов, в котором есть звук: начало, конец и секунды речи по детектору (None — не проверен)."""

    start: float
    end: float
    speech: float | None


def clock(seconds: float) -> str:
    m, s = divmod(round(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def suspects(
    words_json: Mapping[str, Any], audio_seconds: float | None, silences: Sequence[tuple[float, float]] = ()
) -> list[tuple[float, float]]:
    """Промежутки без слов, где не-тишины больше `GAP_SECONDS`. У субтитров и без длительности — пусто; битые слова
    пропускаются (их отвергнет `check`). Тишина неизвестна (`silences` пуст) — подозрителен любой долгий промежуток."""
    raw = words_json.get("words")
    if words_json.get("engine") not in COVERED or not isinstance(raw, list) or audio_seconds is None:
        return []
    spans: list[tuple[float, float]] = []
    for item in cast(list[object], raw):
        if isinstance(item, Mapping):
            w = cast(Mapping[str, Any], item)
            s, e = _time(w.get("s")), _time(w.get("e"))
            if s is not None and e is not None:
                spans.append((s, e))
    if not spans and raw:
        return []  # одни битые слова: их отвергнет `check`
    out: list[tuple[float, float]] = []
    at = 0.0
    for s, e in [*sorted(spans), (audio_seconds, audio_seconds)]:
        end = min(s, audio_seconds)
        quiet = sum(max(0.0, min(b, end) - max(a, at)) for a, b in silences)
        if end - at - quiet > GAP_SECONDS:
            out.append((round(at, 3), round(end, 3)))
        at = max(at, e)
    return out


def heard(gap: tuple[float, float], speech: Sequence[tuple[float, float]]) -> float:
    """Секунды речи в самом «речистом» блоке промежутка: участки речи (по порядку) с паузами короче `GAP_JOIN` — один
    блок."""
    best = block = 0.0
    last: float | None = None
    for s, e in speech:
        a, b = max(s, gap[0], last if last is not None else s), min(e, gap[1])
        if b <= a:
            continue
        if last is None or a - last >= GAP_JOIN:
            block = 0.0
        block += b - a
        last = b
        best = max(best, block)
    return round(best, 3)


def _fail(msg: str) -> MTError:
    return MTError(E.QUALITY, msg)


def _time(v: object) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
        return None
    return float(v)


def allowed(seconds: float) -> float:
    return max(seconds * COVER_TOLERANCE, COVER_FLOOR_SECONDS)


def _past_end(last_e: float, start: float, end: float, where: str) -> None:
    """Слова участка `[start, end]` не идут дальше конца звука."""
    tol = allowed(end - start)
    late = last_e - end
    if late > tol:
        raise _fail(
            f"{where}: слова идут дольше записи на {late:.0f} с (слова до {last_e:.0f} с, звук до {end:.0f} с, "
            f"допуск {tol:.0f} с)"
        )


def lost(
    gaps: Sequence[Gap], audio_seconds: float, speech_end: float | None = None, pieces: Sequence[Piece] = ()
) -> list[Gap]:
    """Промежутки, где речь потеряна: подтверждённые детектором, а без него — оставившие без слов конец речи записи
    или куска больше чем на допуск (см. шапку, п. 3)."""
    units = [Piece(0.0, audio_seconds, _speech_end(audio_seconds, speech_end)), *pieces]

    def unheard(g: Gap) -> bool:
        return any(
            g.start < u.speech_end <= g.end + 0.001 and u.speech_end - max(g.start, u.start) > allowed(u.end - u.start)
            for u in units
        )

    return [g for g in gaps if (g.speech > GAP_SECONDS if g.speech is not None else unheard(g))]


def _speech_end(audio_seconds: float, speech_end: float | None) -> float:
    if speech_end is None or not math.isfinite(speech_end):
        return audio_seconds
    return min(speech_end, audio_seconds)


def check(
    words_json: Mapping[str, Any],
    audio_seconds: float | None,
    speech_end: float | None = None,
    pieces: Sequence[Piece] = (),
    gaps: Sequence[Gap] = (),
) -> dict[str, Any]:
    """Отчёт для `quality.json` или `MTError(QUALITY)` (явный брак). Потерянная речь — в `missing`."""
    raw = words_json.get("words")
    if not isinstance(raw, list) or not raw:
        raise _fail("в words.json нет слов")
    last_s = 0.0
    last_e = 0.0
    spans: list[tuple[float, float]] = []
    items = cast(list[object], raw)
    for i, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise _fail(f"слово {i} — не объект")
        w = cast(Mapping[str, Any], item)
        s, e = _time(w.get("s")), _time(w.get("e"))
        if not isinstance(w.get("w"), str) or not str(w["w"]).strip():
            raise _fail(f"слово {i}: нет текста")
        if s is None or e is None or s < 0 or e < s:
            raise _fail(f"слово {i}: время не 0 ≤ s ≤ e")
        if s < last_s:
            raise _fail(f"слово {i}: начало раньше предыдущего слова")
        last_s, last_e = s, max(last_e, e)
        spans.append((s, e))
    if audio_seconds is None or not math.isfinite(audio_seconds) or audio_seconds <= 0:
        raise _fail("неизвестна длительность записи — проверить слова в минуту нечем")
    count = len(items)
    rate_seconds = speaking(audio_seconds, speech_end, last_e)
    wpm = count / (rate_seconds / 60)
    report: dict[str, Any] = {
        "ok": True,
        "engine": words_json.get("engine"),
        "words": count,
        "audio_seconds": round(audio_seconds, 3),
        "words_seconds": round(last_e, 3),
        "wpm_seconds": round(rate_seconds, 3),
        "wpm": round(wpm, 1),
        "wpm_range": [WPM_MIN, WPM_MAX],
    }
    if not WPM_MIN <= wpm <= WPM_MAX:
        raise _fail(f"{wpm:.1f} слов в минуту — вне {WPM_MIN:g}–{WPM_MAX:g}")
    if words_json.get("engine") not in COVERED:
        return report
    report["speech_end_seconds"] = round(_speech_end(audio_seconds, speech_end), 3)
    _past_end(last_e, 0.0, audio_seconds, "запись")
    if len(pieces) > 1:
        report["pieces"] = [_piece(n, p, spans) for n, p in enumerate(pieces, start=1)]
    report["gaps"] = [_gap(g) for g in gaps]
    report["missing"] = [_gap(g) for g in lost(gaps, audio_seconds, speech_end, pieces)]
    return report


def _gap(g: Gap) -> dict[str, Any]:
    return {"start": g.start, "end": g.end, "speech_seconds": g.speech}


def warnings_of(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """`missing` отчёта `quality.json` → предупреждения для клиентов (`warnings` задания и `show`)."""
    raw = report.get("missing")
    out: list[dict[str, Any]] = []
    for item in cast(list[object], raw) if isinstance(raw, list) else []:
        if not isinstance(item, Mapping):
            continue
        g = cast(Mapping[str, Any], item)
        start, end = _time(g.get("start")), _time(g.get("end"))
        if start is None or end is None:
            continue
        out.append({
            "code": MISSING_SPEECH,
            "start": start,
            "end": end,
            "speech_seconds": _time(g.get("speech_seconds")),
            "message": f"пропуск {clock(start)}–{clock(end)}",
        })  # fmt: skip
    return out


def speaking(audio_seconds: float, speech_end: float | None, last_word_end: float) -> float:
    """Длина речи для слов в минуту: до конца речи, но не меньше конца слов и не больше звука (см. шапку)."""
    if speech_end is None or not math.isfinite(speech_end) or speech_end <= 0:
        return audio_seconds
    return min(audio_seconds, max(speech_end, last_word_end))


def _piece(n: int, p: Piece, spans: Sequence[tuple[float, float]]) -> dict[str, Any]:
    ends = [e for s, e in spans if p.start <= s < p.end]
    if ends:
        _past_end(max(ends), p.start, p.end, f"кусок {n}")
    return {"n": n, "words": len(ends)}
