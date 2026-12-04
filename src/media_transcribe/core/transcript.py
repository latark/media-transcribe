"""`transcript.md` из `words.json` (docs/architecture.md, «Формат результата»).

Абзацы по спикеру; в начале абзаца — метка `**Имя | ЧЧ:ММ:СС**`. Абзац закрывается:
- при смене спикера;
- на конце предложения, когда абзац набрал `PARAGRAPH_SECONDS` (30 с) — как прежний разбор expert-corpus;
- принудительно, когда до следующего слова прошло `LABEL_MAX_SECONDS` (60 с) от метки, — так метка времени
  встречается не реже раза в минуту, и ссылка на место в записи не уходит дальше минуты.

Фразы-сбои распознавания (`clean_text`) из текста убираются; сырые слова в `words.json` остаются как есть.
Только стандартная библиотека: модуль грузит и `adapters/krisp_api.py` под `python3 -I`.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any, cast

PARAGRAPH_SECONDS = 30
LABEL_MAX_SECONDS = 60
SENTENCE_END = (".", "?", "!", "…")

# Сбой распознавания на тишине и шуме: модель выдаёт фразы, которых никто не говорил (встреча 04.10.2026 —
# «Продолжение следует…» ~1700 раз, 16 % текста). Из расшифровки убираем; сырые слова (words.json) — как есть
HALLUCINATIONS = re.compile(
    r"(?:\.{3}\s*)?\b(?:Продолжение следует|Субтитры (?:сделал|создавал)[^.]*|"
    r"Спасибо за просмотр|Редактор субтитров[^.]*)\s*(?:\.{1,3}|…)?",
    re.I,
)


def clean_text(text: str) -> str:
    """Убрать фразы-сбои; знаки препинания настоящей речи не трогать. Остались одни знаки — пустая строка."""
    text = HALLUCINATIONS.sub(" ", text)
    text = re.sub(r"(?:\s*\.{3}\s*){2,}", " … ", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    return "" if re.fullmatch(r"[\s.…,!?—-]*", text) else text


def hhmmss(seconds: float) -> str:
    s = max(int(seconds), 0)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def speaker_name(speakers: Mapping[str, Any], sp: object) -> str:
    """Имя из `speakers`; нет имени — «Спикер <ключ>»: ключ как в `words.json`, его же берёт команда `speakers`
    (Krisp нумерует с единицы — `core/krisp_tree.py`; кусок записи — «<кусок>:<номер>», `core/chunks.py`)."""
    key = "" if sp is None else str(sp)
    name = speakers.get(key)
    if isinstance(name, str) and name.strip():
        return name.strip()
    return f"Спикер {key}" if key else "Спикер"


def markdown(words_json: Mapping[str, Any]) -> str:
    """Текст `transcript.md`. Пустой список слов — пустая строка (проверка качества до этого не пустит)."""
    raw_speakers = words_json.get("speakers")
    speakers: Mapping[str, Any] = cast(Mapping[str, Any], raw_speakers) if isinstance(raw_speakers, Mapping) else {}
    raw_words = words_json.get("words")
    words: Sequence[object] = cast(Sequence[object], raw_words) if isinstance(raw_words, list) else []
    out: list[str] = []
    texts: list[str] = []
    current: object = None
    start = 0.0

    def close() -> None:
        paragraph = clean_text(" ".join(texts))
        if paragraph:
            out.append(f"**{speaker_name(speakers, current)} | {hhmmss(start)}**\n{paragraph}\n")

    for item in words:
        if not isinstance(item, Mapping):
            continue
        w = cast(Mapping[str, Any], item)
        word = str(w.get("w") or "").strip()
        if not word:
            continue
        t = float(w.get("s") or 0)
        sp = w.get("sp")
        if texts:
            age = t - start
            sentence_done = texts[-1].endswith(SENTENCE_END)
            if sp != current or (sentence_done and age >= PARAGRAPH_SECONDS) or age >= LABEL_MAX_SECONDS:
                close()
                texts = []
        if not texts:
            current, start = sp, t
        texts.append(word)
    if texts:
        close()
    return "\n".join(out)
