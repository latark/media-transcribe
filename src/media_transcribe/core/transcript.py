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
from typing import Any, Final, cast

from .errors import BAD_REQUEST, MTError

PARAGRAPH_SECONDS = 30
LABEL_MAX_SECONDS = 60
SENTENCE_END = (".", "?", "!", "…")

# Сбой распознавания на тишине и шуме: модель выдаёт фразы, которых никто не говорил (встреча 04.10.2026 —
# «Продолжение следует…» ~1700 раз, 16 % текста). Из расшифровки убираем; сырые слова (words.json) — как есть
HALLUCINATIONS = re.compile(
    r"(?:\.{3}\s*)?\b(?:Продолжение следует|Субтитры (?:сделал|создавал)[^.]*|"
    r"Спасибо за просмотр|Редактор субтитров[^.]*)\s*(?:\.{1,3}|…)?",
    re.IGNORECASE,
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


# --- спикеры (docs/architecture.md, «Спикеры») ---
#
# Ключ спикера — как в подписи `transcript.md`: номер с единицы (`krisp_tree`), у записи из кусков —
# «<кусок>:<номер>» (`chunks.merge`). Подпись без имени — «Спикер N» у русской записи, «Speaker N» у прочих.
# Старые `words.json` (до 04.12.2026, и субтитры до 08.12) нумеровали спикеров с нуля (`sp: "0"`): их слова на
# диске не переписываются, а читаются со сдвигом на единицу (`normalized`), и ключи пользователя к ним
# переводятся обратно при записи имени (`rename`).

LABELS: Final = {"ru": "Спикер"}
OTHER_LABEL: Final = "Speaker"


def label_word(lang: object) -> str:
    """«Спикер» для русского, «Speaker» для любого другого языка (`en`, `de`, неизвестный)."""
    base = str(lang or "").lower().replace("_", "-").split("-")[0]
    return LABELS.get(base, OTHER_LABEL)


def default_name(key: str, lang: object = "ru") -> str:
    word = label_word(lang)
    return f"{word} {key}" if key else word


def is_default_name(name: str, key: str) -> bool:
    """Имя — подпись по умолчанию («Спикер 2», «Speaker 2»), а не имя человека: её переводят на язык задания."""
    return name.strip() in {f"{word} {key}" for word in (*LABELS.values(), OTHER_LABEL)}


def label_lang(lang: object, words_json: Mapping[str, Any]) -> str:
    """Язык подписей: язык задания (`meta.json`, `lang`); его нет или `auto` — язык из `words.json`, иначе `ru`."""
    if isinstance(lang, str) and lang and lang != "auto":
        return lang
    found = words_json.get("language")
    return found if isinstance(found, str) and found and found != "auto" else "ru"


def _words(words_json: Mapping[str, Any]) -> list[object]:
    raw = words_json.get("words")
    return cast(list[object], raw) if isinstance(raw, list) else []


def _speakers(words_json: Mapping[str, Any]) -> dict[str, Any]:
    raw = words_json.get("speakers")
    return {str(k): v for k, v in cast(Mapping[object, Any], raw).items()} if isinstance(raw, Mapping) else {}


def zero_based(words_json: Mapping[str, Any]) -> bool:
    """Старый формат: у какого-то слова `sp` «0» — спикеры нумеруются с нуля."""
    return any(isinstance(w, Mapping) and str(cast(Mapping[str, Any], w).get("sp")) == "0" for w in _words(words_json))


def _up(key: str) -> str:
    return str(int(key) + 1) if key.isdigit() else key


def normalized(words_json: Mapping[str, Any]) -> dict[str, Any]:
    """Копия `words.json` с номерами спикеров с единицы. Новый формат — как есть; старый (`sp` «0») — номер
    каждого слова и ключ `speakers` на единицу больше. Файл на диске не меняется."""
    data = dict(words_json)
    if not zero_based(words_json):
        return data
    words: list[object] = []
    for item in _words(words_json):
        if isinstance(item, Mapping) and cast(Mapping[str, Any], item).get("sp") is not None:
            w = dict(cast(Mapping[str, Any], item))
            w["sp"] = _up(str(w["sp"]))
            words.append(w)
        else:
            words.append(cast(object, item))
    data["words"] = words
    data["speakers"] = {_up(k): v for k, v in _speakers(words_json).items()}
    return data


def speaker_keys(words_json: Mapping[str, Any]) -> list[str]:
    """Ключи спикеров в порядке первого слова — те, что в подписях `transcript.md`."""
    keys: list[str] = []
    for item in _words(normalized(words_json)):
        if isinstance(item, Mapping):
            sp = cast(Mapping[str, Any], item).get("sp")
            if sp is not None and str(sp) not in keys:
                keys.append(str(sp))
    return keys


def speaker_name(speakers: Mapping[str, Any], sp: object, lang: object = "ru") -> str:
    """Имя из `speakers`; нет имени или там подпись по умолчанию — «Спикер <ключ>» / «Speaker <ключ>» по языку.
    Ключ — как в `words.json` (с единицы; кусок записи — «<кусок>:<номер>»), его же берёт команда `speakers`."""
    key = "" if sp is None else str(sp)
    name = speakers.get(key)
    if isinstance(name, str) and name.strip() and not is_default_name(name, key):
        return name.strip()
    return default_name(key, lang)


def speaker_labels(words_json: Mapping[str, Any], lang: object = None) -> dict[str, str]:
    """Ключ спикера → подпись в `transcript.md`, по всем спикерам записи."""
    data = normalized(words_json)
    language = label_lang(lang, words_json)
    speakers = _speakers(data)
    return {key: speaker_name(speakers, key, language) for key in speaker_keys(words_json)}


def rename(words_json: Mapping[str, Any], names: Mapping[str, str], lang: object = None) -> dict[str, Any]:
    """Новое содержимое `words.json` с именами спикеров. Ключ — как в подписи `transcript.md` («2», у записи из
    кусков «1:2»); неизвестный ключ — `BAD_REQUEST` со списком ключей записи. Пустое имя — снова подпись по
    умолчанию. Слова не меняются; у файла старого формата ключ пишется в его нумерации (с нуля)."""
    keys = speaker_keys(words_json)
    zero = zero_based(words_json)
    language = label_lang(lang, words_json)
    speakers = _speakers(words_json)
    for raw_key, raw_name in names.items():
        key = raw_key.strip()
        if key not in keys:
            raise MTError(BAD_REQUEST, _unknown(key, keys))
        stored = str(int(key) - 1) if zero and key.isdigit() else key
        name = raw_name.strip()
        speakers[stored] = name or default_name(key, language)
    return {**words_json, "speakers": speakers}


def _unknown(key: str, keys: Sequence[str]) -> str:
    if not keys:
        return "в расшифровке нет спикеров"
    text = f"спикера «{key}» в расшифровке нет; есть: {', '.join(keys)}"
    if ":" not in key and any(":" in k for k in keys):
        text += " (запись из кусков: ключ — <кусок>:<номер>, как в transcript.md, например 1:2=Имя)"
    return text


def markdown(words_json: Mapping[str, Any], lang: object = None) -> str:
    """Текст `transcript.md`. Пустой список слов — пустая строка (проверка качества до этого не пустит).
    `lang` — язык задания для подписей без имени (`label_lang`)."""
    data = normalized(words_json)
    language = label_lang(lang, words_json)
    speakers = _speakers(data)
    words: Sequence[object] = _words(data)
    out: list[str] = []
    texts: list[str] = []
    current: object = None
    start = 0.0

    def close() -> None:
        paragraph = clean_text(" ".join(texts))
        if paragraph:
            out.append(f"**{speaker_name(speakers, current, language)} | {hhmmss(start)}**\n{paragraph}\n")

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
