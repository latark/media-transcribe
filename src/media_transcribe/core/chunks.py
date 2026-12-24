"""Куски записи для Krisp: где резать, где кончается речь, склейка слов (docs/architecture.md, «Krisp: куски»).

Krisp не берёт длинные записи: 4 ч 06 мин отклонена («Recording exceeds maximum duration»), 2 ч 08 мин принята
(expert-corpus). Поэтому служба режет звук длиннее `KRISP_CHUNK` на куски не длиннее него, и каждый кусок — своя
встреча Krisp.

- **Где резать** (`plan`): в окне `window` секунд перед пределом куска ищется самая длинная пауза (по тишине из
  `ffmpeg silencedetect`, её находит адаптер), рез — посередине её части внутри окна. Паузы нет — рез ровно по
  пределу. Окно — `WINDOW_SECONDS` (5 мин), но не больше четверти предела (в тестах предел — секунды).
- **Конец речи** (`speech_end`): начало тишины, которая доходит до конца участка; нет такой — конец участка.
  Проверка качества сравнивает конец слов с концом речи, а не звука: десять минут тишины в конце лекции — не
  пропуск. Кусок без речи (`silent`) в Krisp не уходит: на пустой записи расшифровка не появится никогда.
- **Склейка** (`merge`): время слов куска сдвигается на его начало. Номера спикеров у разных кусков независимы —
  Krisp не знает, что «спикер 1» второго куска тот же человек, что «спикер 1» первого. Поэтому при нескольких
  кусках спикер — `<кусок>:<номер>` («2:1»), разные люди не сливаются молча; один кусок — номер как есть.
  У каждого спикера в `speakers` есть имя: из Krisp или подпись по умолчанию на языке задания («Спикер <ключ>»
  у русской записи, «Speaker <ключ>» у прочих, `transcript.default_name`), — та же строка, что в `transcript.md`,
  и тот же ключ, что у команды `speakers`.

Чистые функции: время в секундах, тишина — список `(начало, конец)`.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Final, cast

from . import transcript

# предел куска, с: «Recording exceeds maximum duration» у Krisp на 4 ч 06 мин, 2 ч 08 мин — берёт
KRISP_CHUNK: Final = 7200
WINDOW_SECONDS: Final = 300.0  # где искать паузу для реза: последние 5 мин перед пределом
END_EPS: Final = 0.5  # тишина «доходит до конца», если кончается не раньше чем за полсекунды до него
MEETING_PREFIX: Final = "mt: "  # начало имени каждой встречи службы (`meeting_name`); по нему адаптер Krisp узнаёт свои

type Silence = tuple[float, float]


def window_for(limit: float) -> float:
    return min(WINDOW_SECONDS, limit / 4)


def plan(duration: float, silences: Sequence[Silence], limit: float) -> list[tuple[float, float]]:
    """Границы кусков `(начало, конец)`: каждый не длиннее `limit`, вместе — вся запись."""
    if limit <= 0:
        raise ValueError("предел куска — больше нуля")
    window = window_for(limit)
    bounds: list[tuple[float, float]] = []
    start = 0.0
    while duration - start > limit:
        hard = start + limit
        lo = hard - window
        cut, longest = hard, 0.0
        for s, e in silences:
            a, b = max(s, lo), min(e, hard)
            if b - a > longest:
                cut, longest = (a + b) / 2, b - a
        bounds.append((start, cut))
        start = cut
    bounds.append((start, duration))
    return [(round(s, 3), round(e, 3)) for s, e in bounds]


def speech_end(silences: Sequence[Silence], start: float, end: float) -> float:
    """Где на участке `[start, end]` кончается речь: начало тишины, которая доходит до его конца, иначе `end`."""
    for s, e in silences:
        if s < end and e >= end - END_EPS:
            return round(max(start, s), 3)
    return round(end, 3)


def pieces(duration: float, silences: Sequence[Silence], limit: float) -> list[dict[str, Any]]:
    """Куски для `audio.json`: номер с единицы, начало, конец, конец речи, без речи ли."""
    out: list[dict[str, Any]] = []
    for n, (s, e) in enumerate(plan(duration, silences, limit), start=1):
        se = speech_end(silences, s, e)
        out.append({"n": n, "start": s, "end": e, "speech_end": se, "silent": se <= s})
    return out


def meeting_name(key: str, date: str, n: int, total: int, job: int | None = None) -> str:
    """Имя встречи Krisp: `mt: <ключ>[ #n/N] (<дата>[, job <номер задания>])`.

    Номер задания в имени — с 05.12.2026: журнал загрузок ведётся по имени, и без номера то же видео, поставленное
    заново в тот же день (после `cancel`, например с другим языком), получило бы встречи старого задания вместо
    новой загрузки. Без `job` — прежнее имя (старые загрузки в журнале)."""
    tail = f"{date}, job {job}" if job is not None else date
    if total <= 1:
        return f"{MEETING_PREFIX}{key} ({tail})"
    return f"{MEETING_PREFIX}{key} #{n}/{total} ({tail})"


def default_name(key: str, lang: object = "ru") -> str:
    return transcript.default_name(key, lang)


def merge(parts: Sequence[tuple[int, float, Mapping[str, Any]]], total: int, lang: str | None = None) -> dict[str, Any]:
    """Слова кусков `(номер, начало, words.json куска)` → один `words.json`. `total` — всего кусков записи
    (с тихими): от него зависит, ставить ли номер куска перед номером спикера. `lang` — язык задания для
    подписей спикеров без имени; нет — язык первого куска (`transcript.label_lang`)."""
    words: list[dict[str, Any]] = []
    speakers: dict[str, str] = {}
    language = "ru"
    for i, (n, offset, data) in enumerate(parts):
        piece_lang = data.get("language")
        if i == 0 and isinstance(piece_lang, str) and piece_lang:
            language = piece_lang
        raw_names = data.get("speakers")
        names: Mapping[str, object] = cast(Mapping[str, object], raw_names) if isinstance(raw_names, Mapping) else {}
        raw_words = data.get("words")
        for item in cast(list[object], raw_words) if isinstance(raw_words, list) else []:
            if not isinstance(item, Mapping):
                continue
            w = dict(cast(Mapping[str, Any], item))
            sp = "" if w.get("sp") is None else str(w.get("sp"))
            key = f"{n}:{sp}" if total > 1 and sp else sp
            if offset:
                for t in ("s", "e"):
                    if isinstance(w.get(t), int | float) and not isinstance(w.get(t), bool):
                        w[t] = round(float(w[t]) + offset, 3)
            if key:
                w["sp"] = key
                name = names.get(sp)
                if key not in speakers:
                    real = isinstance(name, str) and name.strip() and not transcript.is_default_name(name, sp)
                    speakers[key] = cast(str, name).strip() if real else ""
            words.append(w)
    words.sort(key=lambda w: (_t(w.get("s")), _t(w.get("e"))))
    label = transcript.label_lang(lang, {"language": language})
    speakers = {key: name or default_name(key, label) for key, name in speakers.items()}
    return {
        "engine": "krisp",
        "language": language,
        "duration": max((_t(w.get("e")) for w in words), default=0.0),
        "speakers": speakers,
        "words": words,
    }


def _t(v: object) -> float:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0
