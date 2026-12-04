"""Проверка расшифровки перед уборкой (docs/architecture.md, «Krisp»: шаг `verifying`).

Уборка убирает встречу из Krisp и удаляет звук, поэтому плохую расшифровку надо поймать до неё. Не прошла —
`MTError(QUALITY)`: задание сразу `dead`, встреча и файлы остаются для разбора.

Пороги:
- **Слов в минуту** — по всей длине записи, от `WPM_MIN` до `WPM_MAX`. Обычная русская речь — 100–160 слов в
  минуту, лекция с паузами и показом слайдов — 60–120, быстрый рассказчик — до 220–250. Меньше 15 в минуту
  (час записи — меньше 900 слов) — расшифрована малая часть или распознавание сорвалось; больше 300 — так не
  говорят, это петля сбоя распознавания (как «Продолжение следует…» ~1700 раз на встрече 04.10.2026) или
  задвоенные слова.
- **Длительность по словам ≈ длительность звука ±3 %** (только для Krisp): конец последнего слова против
  длительности записи. Короче — Krisp расшифровал не всё (обрыв загрузки, кусок файла); длиннее — слова не
  от этой записи. Допуск не меньше `COVER_FLOOR_SECONDS` (15 с): у короткой записи 3 % — доли секунды, а
  тишина в начале и конце бывает у любой.
  У готовых субтитров площадки (`engine: subtitles`) эта проверка не делается: субтитры кончаются раньше
  заставки и титров, а встречи Krisp, которую надо убирать, у них нет.
- Каждое слово — непустая строка `w`, время `0 ≤ s ≤ e`, слова по порядку начала.

Чистая функция: длительность записи передаёт служба (из `meta.json`).
"""

import math
from collections.abc import Mapping
from typing import Any, Final, cast

from . import errors as E
from .errors import MTError

WPM_MIN: Final = 15.0
WPM_MAX: Final = 300.0
COVER_TOLERANCE: Final = 0.03
COVER_FLOOR_SECONDS: Final = 15.0


def _fail(msg: str) -> MTError:
    return MTError(E.QUALITY, msg)


def _time(v: object) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
        return None
    return float(v)


def check(words_json: Mapping[str, Any], audio_seconds: float | None) -> dict[str, Any]:
    """Отчёт для `quality.json` или `MTError(QUALITY)`."""
    raw = words_json.get("words")
    if not isinstance(raw, list) or not raw:
        raise _fail("в words.json нет слов")
    last_s = 0.0
    last_e = 0.0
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
    if audio_seconds is None or not math.isfinite(audio_seconds) or audio_seconds <= 0:
        raise _fail("неизвестна длительность записи — проверить слова в минуту нечем")
    count = len(items)
    wpm = count / (audio_seconds / 60)
    report: dict[str, Any] = {
        "ok": True,
        "engine": words_json.get("engine"),
        "words": count,
        "audio_seconds": round(audio_seconds, 3),
        "words_seconds": round(last_e, 3),
        "wpm": round(wpm, 1),
        "wpm_range": [WPM_MIN, WPM_MAX],
    }
    if not WPM_MIN <= wpm <= WPM_MAX:
        raise _fail(f"{wpm:.1f} слов в минуту — вне {WPM_MIN:g}–{WPM_MAX:g}")
    if words_json.get("engine") == "krisp":
        allowed = max(audio_seconds * COVER_TOLERANCE, COVER_FLOOR_SECONDS)
        gap = last_e - audio_seconds
        report["cover_gap_seconds"] = round(gap, 3)
        report["cover_allowed_seconds"] = round(allowed, 3)
        if abs(gap) > allowed:
            where = "кончаются раньше" if gap < 0 else "идут дольше"
            raise _fail(
                f"слова {where} записи на {abs(gap):.0f} с (слова до {last_e:.0f} с, запись {audio_seconds:.0f} с, "
                f"допуск {allowed:.0f} с)"
            )
    return report
