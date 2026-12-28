"""Проверка расшифровки перед уборкой (docs/architecture.md, «Krisp»: шаг `verifying`).

Уборка убирает встречу из Krisp и удаляет звук, поэтому плохую расшифровку надо поймать до неё. Не прошла —
`MTError(QUALITY)`: задание сразу `dead`, встреча и файлы остаются для разбора.

Пороги:
- **Слов в минуту** — по длине речи, от `WPM_MIN` до `WPM_MAX`. Длина речи — до **конца речи** (ниже), но не
  меньше конца последнего слова и не больше длины звука; конец речи неизвестен — вся длина звука. По всей длине
  звука считать нельзя: 15 минут речи и 3 часа тишины после неё дали бы около 8 слов в минуту и `dead` (до
  05.12.2026). Обычная русская речь — 100–160 слов в минуту, лекция с паузами и показом слайдов — 60–120, быстрый
  рассказчик — до 220–250. Меньше 15 в минуту
  (час записи — меньше 900 слов) — расшифрована малая часть или распознавание сорвалось; больше 300 — так не
  говорят, это петля сбоя распознавания (как «Продолжение следует…» ~1700 раз на встрече 04.10.2026) или
  задвоенные слова.
- **Покрытие** (расшифровка Krisp или на Mac — `COVERED`): конец последнего слова против **конца речи** —
  начала тишины, которой кончается запись (`ffmpeg silencedetect` в адаптере, сюда приходит числом). Слова
  кончаются раньше конца речи больше чем на допуск — движок расшифровал не всё (обрыв загрузки, кусок файла,
  пропуск детектора речи). Слова идут дальше **конца звука** больше чем на допуск — слова не от этой записи.
  Допуск — 3 % длины, но не меньше `COVER_FLOOR_SECONDS` (15 с): у короткой записи 3 % — доли секунды. Тишина
  в конце допуск не расходует: часовая лекция с 10 минутами тишины в конце проходит. Конец речи неизвестен
  (старое задание) — конец звука.
- **Покрытие каждого куска** (запись резалась для Krisp, `core/chunks.py`): то же правило внутри куска — слова,
  начавшиеся в куске, кончаются не раньше конца речи куска минус допуск и не позже его конца плюс допуск.
  Пропавший средний кусок общая проверка не видит — видит эта.
  У готовых субтитров площадки (`engine: subtitles`) покрытие не проверяется: субтитры кончаются раньше
  заставки и титров, а встречи Krisp, которую надо убирать, у них нет.
- **Участки без слов** (`COVERED`) — потеря речи в начале и середине, которую сверка конца не видит (28.12.2026:
  Krisp вернул слова только за последние 5 с из 25 с сплошной речи). Две ступени:
  1. **Подозрение** (`suspects`): промежуток без слов (от начала записи, между словами, после последнего), в котором
     не-тишины по `silencedetect` больше `GAP_SECONDS` (15 с).
  2. **Подтверждение** (`heard`): `silencedetect` слышит звук, а не речь — музыка и шум тоже «не тишина». Поэтому
     только в подозрительных промежутках служба зовёт детектор речи Silero VAD. Участки речи с паузами короче
     `GAP_JOIN` — один блок; блок с речью больше `GAP_SECONDS` — пропуск, `QUALITY`. Отдельные выкрики и пение
     урывками посреди долгой музыки в блок такой длины не складываются.
  Детектора нет (`setup` не делали) или он не ответил — подозрение не проваливает задание: ложная тревога на музыке
  хуже. Оно остаётся в `quality.json` (`gaps`, `speech_seconds: null`) и видно в `show`; проверенное и отвергнутое —
  там же, с секундами речи.
- Каждое слово — непустая строка `w`, время `0 ≤ s ≤ e`, слова по порядку начала.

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
    if not spans:
        return []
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
        a, b = max(s, gap[0]), min(e, gap[1])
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


def _cover(last_e: float, start: float, end: float, speech: float, where: str) -> dict[str, float]:
    """Слова участка `[start, end]` кончаются в `last_e`: не раньше конца речи и не дальше конца звука."""
    tol = allowed(end - start)
    early = speech - last_e
    late = last_e - end
    if early > tol:
        raise _fail(
            f"{where}: слова кончаются раньше конца речи на {early:.0f} с (слова до {last_e:.0f} с, речь до "
            f"{speech:.0f} с, допуск {tol:.0f} с)"
        )
    if late > tol:
        raise _fail(
            f"{where}: слова идут дольше записи на {late:.0f} с (слова до {last_e:.0f} с, звук до {end:.0f} с, "
            f"допуск {tol:.0f} с)"
        )
    return {"cover_gap_seconds": round(last_e - speech, 3), "cover_allowed_seconds": round(tol, 3)}


def check(
    words_json: Mapping[str, Any],
    audio_seconds: float | None,
    speech_end: float | None = None,
    pieces: Sequence[Piece] = (),
    gaps: Sequence[Gap] = (),
) -> dict[str, Any]:
    """Отчёт для `quality.json` или `MTError(QUALITY)`."""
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
    speech = audio_seconds if speech_end is None or not math.isfinite(speech_end) else min(speech_end, audio_seconds)
    report["speech_end_seconds"] = round(speech, 3)
    report.update(_cover(last_e, 0.0, audio_seconds, speech, "запись"))
    if len(pieces) > 1:
        report["pieces"] = [_piece(n, p, spans) for n, p in enumerate(pieces, start=1)]
    report["gaps"] = _gaps(gaps)
    return report


def _gaps(gaps: Sequence[Gap]) -> list[dict[str, Any]]:
    """Отчёт о промежутках без слов; подтверждённый пропуск речи — `MTError(QUALITY)` со всеми такими."""
    lost = [g for g in gaps if g.speech is not None and g.speech > GAP_SECONDS]
    if lost:
        where = ", ".join(f"{clock(g.start)}–{clock(g.end)} (речи {g.speech:.0f} с)" for g in lost)
        raise _fail(f"речь без слов: {where}")
    return [{"start": g.start, "end": g.end, "speech_seconds": g.speech} for g in gaps]


def speaking(audio_seconds: float, speech_end: float | None, last_word_end: float) -> float:
    """Длина речи для слов в минуту: до конца речи, но не меньше конца слов и не больше звука (см. шапку)."""
    if speech_end is None or not math.isfinite(speech_end) or speech_end <= 0:
        return audio_seconds
    return min(audio_seconds, max(speech_end, last_word_end))


def _piece(n: int, p: Piece, spans: Sequence[tuple[float, float]]) -> dict[str, Any]:
    ends = [e for s, e in spans if p.start <= s < p.end]
    if not ends:
        if p.speech_end - p.start > allowed(p.end - p.start):
            raise _fail(f"кусок {n}: слов нет, а речь до {p.speech_end:.0f} с")
        return {"n": n, "words": 0}
    return {"n": n, "words": len(ends), **_cover(max(ends), p.start, p.end, p.speech_end, f"кусок {n}")}
