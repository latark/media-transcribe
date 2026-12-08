"""Субтитры площадки → слова со временем (docs/architecture.md, «Задание», шаг `subtitles`).

Чистые функции: файл субтитров и ответ yt-dlp приходят строками и словарями от адаптера. Результат —
формат `words.json` (`{"w", "s", "e", "sp"}`), движок `subtitles`.

- `parse_vtt`, `parse_json3` — файл → реплики (`Cue`);
- `dedupe_rolling` — авто-субтитры YouTube «нарастают»: каждая реплика повторяет прошлую строку и
  добавляет к ней слова; повторы убираются;
- `cues_to_words`, `build_words` — реплики → слова: время реплики делится между словами по длине;
- `pick_track` — выбор дорожки: ручные ru, ручные en, и только при `subs=auto` — авто ru, авто en.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

from . import transcript

LANG_ORDER: Final = ("ru", "en")  # предпочтение языков: сначала русский, потом английский
SUBS_MODES: Final = frozenset({"manual", "auto", "off"})

_TAG = re.compile(r"<[^>]*>")
_TIME = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")
_ARROW = re.compile(r"(\S+)\s+-->\s+(\S+)")


@dataclass(frozen=True, slots=True)
class Cue:
    """Реплика субтитров: время в секундах, текст — строки через `\\n`."""

    start: float
    end: float
    text: str


@dataclass(frozen=True, slots=True)
class Track:
    """Выбранная дорожка: язык как у площадки (`ru`, `en-GB`), ручная она или авто."""

    lang: str
    auto: bool


def _seconds(stamp: str) -> float | None:
    m = _TIME.fullmatch(stamp)
    if not m:
        return None
    h, mi, s, ms = m.groups()
    return int(h or 0) * 3600 + int(mi) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000


def _clean_line(line: str) -> str:
    text = _TAG.sub("", line)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return " ".join(text.split())


def parse_vtt(text: str) -> list[Cue]:
    """WebVTT → реплики. Заголовок, `NOTE`, `STYLE`, идентификаторы и теги (`<c>`, `<00:00:01.000>`) отбрасываются."""
    cues: list[Cue] = []
    block: list[str] = []
    for raw in [*text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), ""]:
        if raw.strip():
            block.append(raw)
            continue
        cue = _vtt_block(block)
        block = []
        if cue is not None:
            cues.append(cue)
    return cues


def _vtt_block(block: list[str]) -> Cue | None:
    for i, line in enumerate(block):
        m = _ARROW.search(line)
        if not m:
            continue
        start, end = _seconds(m.group(1)), _seconds(m.group(2))
        if start is None or end is None:
            return None
        lines = [c for c in (_clean_line(x) for x in block[i + 1 :]) if c]
        return Cue(start, end, "\n".join(lines)) if lines else None
    return None


def parse_json3(data: Mapping[str, Any]) -> list[Cue]:
    """YouTube json3 → реплики. Событие со словами (`segs[].tOffsetMs`) даёт реплику на каждый сегмент:
    время слов точнее, чем у всей строки. События из одних переводов строки пропускаются."""
    cues: list[Cue] = []
    for ev in _items(data.get("events")):
        start_ms = _num(ev.get("tStartMs"))
        segs = _items(ev.get("segs"))
        if start_ms is None or not segs:
            continue
        end_ms = start_ms + (_num(ev.get("dDurationMs")) or 0)
        timed = [(s, _num(s.get("tOffsetMs"))) for s in segs]
        for i, (seg, off) in enumerate(timed):
            text = _clean_line(str(seg.get("utf8") or ""))
            if not text:
                continue
            s_ms = start_ms + (off or 0)
            nxt = next((start_ms + o for _, o in timed[i + 1 :] if o is not None), end_ms)
            cues.append(Cue(s_ms / 1000, max(nxt, s_ms) / 1000, text))
    return cues


def _items(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [cast(dict[str, Any], x) for x in cast(list[object], value) if isinstance(x, dict)]


def _num(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def dedupe_rolling(cues: Sequence[Cue]) -> list[Cue]:
    """Убирает повторы «нарастающих» авто-субтитров YouTube.

    Строка, которая уже была в прошлой реплике, пропускается; строка, начинающаяся словами прошлой строки
    («раз два» → «раз два три»), даёт только новый хвост («три»). Реплики из одних повторов исчезают.
    """
    out: list[Cue] = []
    prev_lines: list[list[str]] = []
    for cue in cues:
        lines = [line.split() for line in cue.text.split("\n") if line.strip()]
        fresh: list[str] = []
        for words in lines:
            if any(words == p for p in prev_lines):
                continue
            tail = words
            for p in prev_lines:
                if len(p) < len(words) and words[: len(p)] == p:
                    tail = words[len(p) :]
                    break
            fresh.append(" ".join(tail))
        prev_lines = lines
        if fresh:
            out.append(Cue(cue.start, cue.end, "\n".join(fresh)))
    return out


def cues_to_words(cues: Sequence[Cue], speaker: str = "1") -> list[dict[str, Any]]:
    """Реплики → слова. Время реплики делится между словами пропорционально длине слова; конец реплики
    обрезается началом следующей (у «нарастающих» авто-субтитров реплики перекрываются), слова не уходят назад."""
    words: list[dict[str, Any]] = []
    last_end = 0.0
    for i, cue in enumerate(cues):
        tokens = cue.text.split()
        if not tokens:
            continue
        start = max(cue.start, last_end)
        end = cue.end
        if i + 1 < len(cues):
            end = min(end, cues[i + 1].start)
        end = max(end, start)
        weights = [len(t) for t in tokens]
        total = sum(weights)
        t = start
        for token, wt in zip(tokens, weights, strict=True):
            e = t + (end - start) * wt / total
            words.append({"w": token, "s": round(t, 3), "e": round(e, 3), "sp": speaker})
            t = e
        last_end = end
    return words


def build_words(cues: Sequence[Cue], language: str, duration: float | None = None) -> dict[str, Any]:
    """Реплики → содержимое `words.json` (engine="subtitles"). Нет слов — пустой список (служба отвергнет QUALITY)."""
    words = cues_to_words(cues)
    last = float(words[-1]["e"]) if words else 0.0
    return {
        "engine": "subtitles",
        "language": language,
        "duration": round(max(duration or 0.0, last), 3),
        "speakers": {"1": transcript.default_name("1", language)},
        "words": words,
    }


def _lang_rank(lang: str) -> int | None:
    base = lang.lower().replace("_", "-").split("-")[0]
    return LANG_ORDER.index(base) if base in LANG_ORDER else None


def pick_track(manual: Sequence[str], automatic: Sequence[str], subs_mode: str) -> Track | None:
    """Дорожка по приоритету: ручные ru, ручные en, затем (только `subs=auto`) авто ru, авто en.

    `manual` и `automatic` — языки из `subtitles` и `automatic_captions` ответа yt-dlp. `off` — ничего.
    Внутри языка точное `ru` предпочтительнее `ru-RU`; у авто, если есть `*-orig`, берутся только оригиналы
    (остальное — машинные переводы).
    """
    if subs_mode == "off":
        return None
    pools = [(manual, False)]
    if subs_mode == "auto":
        pools.append((automatic, True))
    for langs, auto in pools:
        pool = list(langs)
        if auto and any(lang.endswith("-orig") for lang in pool):
            # у авто-субтитров YouTube в списке и машинные переводы (`ru` у английского ролика): берём только оригинал
            pool = [lang for lang in pool if lang.endswith("-orig")]
        ranked = sorted(
            (
                (r, not lang.endswith("-orig"), "-" in lang, lang)
                for lang in pool
                if (r := _lang_rank(lang)) is not None
            ),
        )
        if ranked:
            return Track(ranked[0][3], auto)
    return None
