"""Термины задания: сходство по звучанию, исправление расшифровки, отбор из текста (docs/architecture.md, «Термины»).

Чистые функции без ввода-вывода. Их зовут служба (после расшифровки любым движком) и процесс расшифровки на Mac
(`adapters/asr_worker.py` грузит этот файл по пути, как `core/local_asr.py`): только стандартная библиотека,
синтаксис Python 3.12, без относительных импортов.

- Ключ звучания — общий для кириллицы и латиницы: буквы переводятся в латинский «скелет» (латиница — ещё и по
  правилам чтения английского), гласные сближаются, удвоения схлопываются. Сходство — взвешенное расстояние
  Левенштейна: замена гласной на гласную и звонкой на глухую дешевле замены согласной.
- Замена (`correct`) — подход G-SPIN: сначала кандидаты из фонетической окрестности (окна из подряд идущих слов
  одного спикера), потом выбор лучшего. Защита от ложных замен: порог сходства (для терминов, добытых
  автоматически, выше; для слов с низкой уверенностью модели ниже), короткие слова не меняются, обычные русские
  слова не меняются, форма термина с другим окончанием считается уже правильной.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

# --- ключ звучания ---

_CYR: Final[dict[str, str]] = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "o", "ж": "ž", "з": "z", "и": "i", "й": "i",
    "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
    "х": "h", "ц": "ts", "ч": "č", "ш": "š", "щ": "š", "ъ": "", "ы": "i", "ь": "", "э": "e", "ю": "u", "я": "a",
}  # fmt: skip
# чтение латиницы по-английски: порядок важен
_ENGLISH: Final[tuple[tuple[str, str], ...]] = (
    ("tion", "šn"), ("sch", "sk"), ("tch", "č"), ("ck", "k"), ("ph", "f"), ("th", "t"), ("sh", "š"), ("ch", "č"),
    ("kn", "n"), ("wr", "r"), ("wh", "v"), ("qu", "kv"), ("au", "o"), ("oo", "u"), ("ee", "i"), ("ea", "i"),
    ("ou", "au"), ("ai", "ei"), ("ay", "ei"), ("x", "ks"), ("w", "v"), ("q", "k"), ("j", "dž"), ("y", "i"),
)  # fmt: skip
_LETTERS: Final[tuple[tuple[str, str], ...]] = (
    ("ck", "k"), ("ph", "f"), ("sh", "š"), ("ch", "č"), ("zh", "ž"), ("x", "ks"), ("w", "v"), ("q", "k"),
    ("j", "dž"), ("y", "i"), ("c", "k"),
)  # fmt: skip
_VOWELS: Final = frozenset("aeiou")
_PAIRS: Final = frozenset(frozenset(p) for p in (("b", "p"), ("d", "t"), ("g", "k"), ("v", "f"), ("z", "s"),
                                                  ("ž", "š")))  # fmt: skip
_FINAL_DEVOICE: Final = {"b": "p", "d": "t", "g": "k", "v": "f", "z": "s", "ž": "š"}
_WORD: Final = re.compile(r"[^\W_]+", re.UNICODE)


def _squash(s: str) -> str:
    s = s.replace("o", "a")  # русское аканье: о и а в безударном слоге не различить
    s = re.sub(r"(.)\1+", r"\1", s)
    if s and s[-1] in _FINAL_DEVOICE:
        s = s[:-1] + _FINAL_DEVOICE[s[-1]]
    return s


def _latin(word: str, rules: tuple[tuple[str, str], ...], *, english: bool) -> str:
    if english:
        word = re.sub(r"c(?=[eiy])", "s", word)
        if len(word) > 3 and word.endswith("e") and word[-2] not in "aeiouy":
            word = word[:-1]  # немая e
    for a, b in rules:
        word = word.replace(a, b)
    return word.replace("c", "k")


def _spell(word: str) -> str:
    return "".join(_CYR.get(ch, ch) for ch in word)


def keys(text: str) -> tuple[str, ...]:
    """Ключи звучания слова или фразы (пробелы и знаки не в счёт). Латиница даёт два прочтения: по буквам и
    по-английски."""
    parts: list[str] = [str(p).lower() for p in _WORD.findall(text)]
    if not parts:
        return ()
    plain: list[str] = []
    english: list[str] = []
    for p in parts:
        if re.search(r"[a-z]", p):
            plain.append(_latin(_spell(p), _LETTERS, english=False))
            english.append(_latin(_spell(p), _ENGLISH, english=True))
        else:
            k = _spell(p)
            plain.append(k)
            english.append(k)
    a, b = _squash("".join(plain)), _squash("".join(english))
    return (a,) if a == b else (a, b)


def _cost_sub(a: str, b: str) -> float:
    if a == b:
        return 0.0
    if a in _VOWELS and b in _VOWELS:
        return 0.35
    if frozenset((a, b)) in _PAIRS:
        return 0.35
    return 1.0


def _cost_gap(a: str) -> float:
    return 0.6 if a in _VOWELS else 1.0


def _distance(a: str, b: str) -> float:
    prev = [0.0]
    for ch in b:
        prev.append(prev[-1] + _cost_gap(ch))
    for x in a:
        cur = [prev[0] + _cost_gap(x)]
        for j, y in enumerate(b, start=1):
            cur.append(min(prev[j] + _cost_gap(x), cur[j - 1] + _cost_gap(y), prev[j - 1] + _cost_sub(x, y)))
        prev = cur
    return prev[-1]


def similarity(a: Sequence[str], b: Sequence[str]) -> float:
    """Лучшее сходство двух наборов ключей, 0…1."""
    best = 0.0
    for x in a:
        for y in b:
            size = max(len(x), len(y))
            if size:
                best = max(best, 1.0 - _distance(x, y) / size)
    return best


# --- обычные слова и окончания ---

COMMON: Final = frozenset(
    """
    а без более больше будет будто бы был была были было быть в вам вас весь во вот все всего всех всё всю вы где даже
    два для до его ее если есть еще ещё её же за здесь знаете и из или им именно их к как какая какие какой когда
    конечно кто ли либо между меня мне много может можно мой мы на над надо наш не него нее нет ни нибудь них но ну о
    об однако он она они оно опять от очень по под после потом потому почти при про раз с сам свое свой себе себя
    сегодня сейчас со сказать так также такой там тебя тем теперь то тогда того тоже только том тот три тут ты у уж
    уже хорошо хоть чего человек чем через что чтоб чтобы чуть эти этих это этого этой этом этот эту я который которая
    которые которых можем будем значит просто сразу вообще какой-то давайте смотрите получается является нужно такие
    один одна одно другой другие первый второй год года лет время дело день раза деньги цена цене цены сумма торги
    торгов лот лота участие участник участника заявка заявки договор договора объект объекта рубль рублей проект
    проекта вопрос вопросы работа работы команда команды сервис сервиса платформа платформы отчёт отчет аукцион сессия
    сессии the a an and or of to in on for with is are was were be this that these those it its we you they he she as
    at by from but not have has had will would can could should so if then than there here what which who how when
    where why all any some more most other new one two""".split()  # noqa: SIM905 — список слов читается строкой, а не литералом
)

_ENDINGS: Final = ("ами", "ями", "ого", "ему", "ому", "ыми", "ими", "ой", "ов", "ев", "ей", "ом", "ем", "ам", "ям",
                   "ах", "ях", "ию", "ии", "ия", "ый", "ий", "ая", "ое", "ые", "ую", "а", "у", "е", "ы", "и", "ю",
                   "я", "о", "ь")  # fmt: skip
_CYRILLIC: Final = re.compile(r"[а-яё]", re.IGNORECASE)


def stems(word: str) -> list[tuple[str, str]]:
    """Возможные деления слова на основу и окончание, включая целое слово с пустым окончанием."""
    out = [(word, "")]
    low = word.lower()
    if _CYRILLIC.search(word):
        out += [(word[: -len(e)], word[-len(e) :]) for e in _ENDINGS if low.endswith(e) and len(low) - len(e) >= 3]
    return out


def _fold(s: str) -> str:
    return s.casefold().replace("ё", "е")


def same_word(word: str, term: str) -> bool:
    """Слово — сам термин или его форма с другим окончанием («Мирокубом» при термине «Мирокуб»)."""
    if _fold(word) == _fold(term):
        return True
    mine = {_fold(s) for s, _ in stems(term)}
    return any(_fold(s) in mine for s, _ in stems(word) if len(s) >= 4)


# --- исправление ---

THRESHOLD: Final = 0.85  # термин задан явно
THRESHOLD_AUTO: Final = 0.88  # термин добыт из названия, описания или слайдов
LOW_CONFIDENCE_BONUS: Final = 0.07  # на столько порог ниже у слова с низкой уверенностью
LOW_CONFIDENCE: Final = 0.7  # `c` слова ниже — модель в нём не уверена
MIN_KEY: Final = 4  # ключ короче — только точное написание, не меняем
SHORT_KEY: Final = 5  # ключ не длиннее — порог не ниже `SHORT_THRESHOLD`
SHORT_THRESHOLD: Final = 0.9
CANDIDATE: Final = 0.75  # кандидат для повторной расшифровки куска
CANDIDATE_LOW: Final = 0.55  # то же у слова с низкой уверенностью
EXPLICIT: Final = frozenset({"job", "settings", "glossary"})


@dataclass(frozen=True, slots=True)
class Term:
    text: str
    source: str = "settings"  # job | settings | glossary | title | description | slides

    @property
    def explicit(self) -> bool:
        return self.source in EXPLICIT


@dataclass(frozen=True, slots=True)
class Match:
    start: int  # номер первого слова окна
    size: int  # слов в окне
    term: Term
    score: float
    text: str  # на что менять (без внешних знаков препинания)
    was: str
    confidence: float | None


def _split_punct(word: str) -> tuple[str, str, str]:
    m = re.match(r"^(\W*)(.*?)(\W*)$", word, re.UNICODE | re.DOTALL)
    return (m[1], m[2], m[3]) if m else ("", word, "")


def _restyle(term: str, was: str) -> str:
    """Термин строчными буквами не понижает регистр слова: «Куглин» → «Куклин», а не «куклин»."""
    if term == term.lower() and was[:1].isupper():
        return term[:1].upper() + term[1:]
    return term


def _forms(term: Term, body: str) -> Iterable[tuple[str, tuple[str, ...], tuple[str, ...]]]:
    """(на что менять, ключи слова, ключи термина) — как есть и по основам с сохранением окончания слова."""
    yield term.text, keys(body), keys(term.text)
    last = term.text.split()[-1]
    if not (last[:1].isupper() or term.source == "glossary"):
        return  # обычное слово-термин («модель») сравнивается только целиком: иначе «модуле» → «моделье»
    if not _CYRILLIC.search(last) or not _CYRILLIC.search(body):
        return
    head = term.text[: len(term.text) - len(last)]
    term_stems = {s for s, e in stems(last) if len(e) <= 1}
    for stem, ending in stems(body):
        if not ending:
            continue
        for base in term_stems:
            yield head + base + ending, keys(stem), keys(head + base)


def _score(term: Term, body: str) -> tuple[float, str, int]:
    """(сходство, замена, длина ключа термина) — лучшая форма."""
    best = (0.0, term.text, 0)
    for text, mine, theirs in _forms(term, body):
        s = similarity(mine, theirs)
        if s > best[0] + 1e-9:
            best = (s, text, min((len(k) for k in theirs), default=0))
    return best


def _holds(tokens: Sequence[str], known: Sequence[Sequence[str]]) -> bool:
    """В окне уже целиком написан один из терминов и есть лишние слова: не склеивать его с соседом."""
    for term in known:
        n = len(term)
        if n < len(tokens) and any(
            all(same_word(x, y) for x, y in zip(tokens[i : i + n], term, strict=True))
            for i in range(len(tokens) - n + 1)
        ):
            return True
    return False


def _confidence(window: Sequence[Mapping[str, Any]]) -> float | None:
    got = [float(w["c"]) for w in window if isinstance(w.get("c"), int | float)]
    return min(got) if got else None


def _windows(words: Sequence[Mapping[str, Any]], term_words: int) -> Iterable[tuple[int, int, str]]:
    """Окна из 1…(слов в термине + 1) подряд идущих слов одного спикера: (начало, размер, текст без краёв)."""
    for i in range(len(words)):
        for n in range(1, term_words + 2):
            part = words[i : i + n]
            if len(part) < n or any(w.get("sp") != part[0].get("sp") for w in part):
                break
            if any(_split_punct(str(w["w"]))[2] for w in part[:-1]):
                break  # знак препинания внутри — это не один термин
            _, first, _ = _split_punct(str(part[0]["w"]))
            if not first:
                break
            body = " ".join(_split_punct(str(w["w"]))[1] for w in part)
            yield i, n, body


def matches(words: Sequence[Mapping[str, Any]], terms: Sequence[Term]) -> list[Match]:
    """Кандидаты замены, прошедшие пороги, без пересечений: лучшие по сходству — первыми."""
    known = [t.text.split() for t in terms]
    found: list[Match] = []
    for term in terms:
        for i, n, body in _windows(words, len(term.text.split())):
            tokens = body.split()
            if len(tokens) == len(term.text.split()) and all(
                same_word(x, y) for x, y in zip(tokens, term.text.split(), strict=True)
            ):
                continue  # уже написано верно (в нужной форме)
            if all(_fold(t) in COMMON for t in tokens):
                continue
            if _holds(tokens, known):
                continue
            score, text, size = _score(term, body)
            conf = _confidence(words[i : i + n])
            need = THRESHOLD if term.explicit else THRESHOLD_AUTO
            if conf is not None and conf < LOW_CONFIDENCE:
                need -= LOW_CONFIDENCE_BONUS
            if size <= SHORT_KEY:
                need = max(need, SHORT_THRESHOLD)
            if size < MIN_KEY or score < need:
                continue
            # добытый автоматически латинский термин из одного слова не заменяет уверенно распознанное русское:
            # «сервис» звучит как «Service», но написано верно
            loan = n == 1 and not term.explicit and bool(_CYRILLIC.search(body)) and not _CYRILLIC.search(term.text)
            if loan and (conf is None or conf >= LOW_CONFIDENCE):
                continue
            was = body
            new = _restyle(text, was)
            if new == was:
                continue
            found.append(Match(i, n, term, score, new, was, conf))
    taken: set[int] = set()
    out: list[Match] = []
    # при равном сходстве — меньшее окно: лишнее соседнее слово не поглощается
    for m in sorted(found, key=lambda m: (-m.score, m.size, m.start, not m.term.explicit)):
        span = set(range(m.start, m.start + m.size))
        if not span & taken:
            taken |= span
            out.append(m)
    return sorted(out, key=lambda m: m.start)


def _rebuild(window: Sequence[Mapping[str, Any]], text: str) -> list[dict[str, Any]]:
    """Слова замены с временем окна: столько же слов — времена прежние; иначе отрезок окна делится по длине слов."""
    new = text.split()
    pre = _split_punct(str(window[0]["w"]))[0]
    post = _split_punct(str(window[-1]["w"]))[2]
    if len(new) == len(window):
        out = [{**w, "w": t} for w, t in zip(window, new, strict=True)]
    else:
        s, e = float(window[0]["s"]), float(window[-1]["e"])
        total = sum(map(len, new))
        out: list[dict[str, Any]] = []
        at = s
        for k, t in enumerate(new):
            end = e if k == len(new) - 1 else round(at + (e - s) * len(t) / total, 3)
            out.append({**window[0], "w": t, "s": round(at, 3), "e": end})
            at = end
    out[0]["w"] = pre + out[0]["w"]
    out[-1]["w"] += post
    return out


def correct(
    words: Sequence[Mapping[str, Any]], terms: Sequence[Term]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Слова расшифровки → (слова с заменами, список замен `{was, became, at, term, source, score}`)."""
    out: list[dict[str, Any]] = []
    log: list[dict[str, Any]] = []
    done = 0
    for m in matches(words, terms):
        window = words[m.start : m.start + m.size]
        out += [dict(w) for w in words[done : m.start]]
        out += _rebuild(window, m.text)
        done = m.start + m.size
        entry: dict[str, Any] = {"was": m.was, "became": m.text, "at": window[0]["s"], "term": m.term.text,
                                 "source": m.term.source, "score": round(m.score, 3)}  # fmt: skip
        if m.confidence is not None:
            entry["confidence"] = round(m.confidence, 3)
        log.append(entry)
    out += [dict(w) for w in words[done:]]
    return out, log


def candidate_times(words: Sequence[Mapping[str, Any]], terms: Sequence[str]) -> list[tuple[float, float]]:
    """Отрезки `(начало, конец)`, где по звучанию мог прозвучать термин, а написан он не так: куски, которые стоит
    расшифровать заново со словарём."""
    out: list[tuple[float, float]] = []
    known = [t.split() for t in terms]
    for term in map(Term, terms):
        for i, n, body in _windows(words, len(term.text.split())):
            tokens = body.split()
            if len(tokens) == len(term.text.split()) and all(
                same_word(x, y) for x, y in zip(tokens, term.text.split(), strict=True)
            ):
                continue
            if all(_fold(t) in COMMON for t in tokens):
                continue
            if _holds(tokens, known):
                continue
            score, _, size = _score(term, body)
            conf = _confidence(words[i : i + n])
            need = CANDIDATE_LOW if conf is not None and conf < LOW_CONFIDENCE else CANDIDATE
            if size >= MIN_KEY - 1 and score >= need:
                out.append((float(words[i]["s"]), float(words[i + n - 1]["e"])))
    return sorted(out)


# --- повторная расшифровка отрезков со словарём (Parakeet) ---

PAD: Final = 3.0  # с звука по краям отрезка: контекст модели
MARGIN: Final = 1.0  # с вокруг кандидата: слова этой окрестности берутся из повторной расшифровки


def redo_windows(words: Sequence[Mapping[str, Any]], terms: Sequence[str]) -> list[tuple[float, float, float, float]]:
    """Где расшифровать заново со словарём: `(начало звука, конец звука, начало замены, конец замены)`. Отрезки
    замены идут по границам слов и не пересекаются; звук берётся шире на `PAD`."""
    spans: list[list[float]] = []
    fixed = correct(words, [Term(t) for t in terms])[0]  # что исправится и так, заново не расшифровывается
    for s, e in candidate_times(fixed, terms):
        lo, hi = s - MARGIN, e + MARGIN
        near = [w for w in words if float(w["e"]) > lo and float(w["s"]) < hi]
        a = min([s, *(float(w["s"]) for w in near)])
        b = max([e, *(float(w["e"]) for w in near)])
        if spans and a <= spans[-1][1] + PAD:
            spans[-1] = [min(a, spans[-1][0]), max(b, spans[-1][1])]
        else:
            spans.append([a, b])
    return [(max(0.0, a - PAD), b + PAD, a, b) for a, b in spans]


def splice(
    words: Sequence[Mapping[str, Any]], again: Sequence[Mapping[str, Any]], a: float, b: float
) -> list[dict[str, Any]]:
    """Слова отрезка `a…b` (по середине слова) — из повторной расшифровки, остальные — прежние. Повторная на отрезке
    пуста — прежние остаются."""

    def inside(w: Mapping[str, Any]) -> bool:
        return a <= (float(w["s"]) + float(w["e"])) / 2 <= b

    new = [dict(w) for w in again if inside(w)]
    if not new:
        return [dict(w) for w in words]
    keep = [dict(w) for w in words if not inside(w)]
    return sorted(keep + new, key=lambda w: (float(w["s"]), float(w["e"])))


# --- отбор терминов из текста ---

_TOKEN: Final = re.compile(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё0-9'’+.-]*[A-Za-zА-Яа-яЁё0-9+]|[.!?\n:;|•]")
_URL: Final = re.compile(r"\b(?:https?://|www\.)\S+|\S+@\S+|[@#]\w+")


def extract(text: str) -> list[str]:
    """Имена собственные, аббревиатуры и латиница в русском тексте — по частоте, затем по порядку появления.
    Обычные слова, ссылки и адреса не берутся. Слово с заглавной в начале предложения берётся, только если оно так же
    встречается и в середине. В тексте на латинице латинские слова без признаков имени не берутся."""
    text = _URL.sub(" ", text.replace("_", " "))
    russian = len(_CYRILLIC.findall(text)) > len(re.findall(r"[A-Za-z]", text)) / 2
    lower = set(re.findall(r"\b[а-яёa-z]{3,}\b", text))
    count: dict[str, int] = {}
    first: dict[str, int] = {}
    starting: set[str] = set()
    # строка целиком прописными — заголовок слайда, а не аббревиатуры
    text = "\n".join("" if line.isupper() and len(line.split()) > 1 else line for line in text.split("\n"))
    start = True
    for pos, raw in enumerate(_TOKEN.findall(text)):
        if len(raw) == 1 and raw in ".!?\n:;|•":
            start = True
            continue
        word = raw.strip(".-'’")
        at_start, start = start, False
        low = _fold(word)
        if len(word) < 3 or len(word) > 32 or low in COMMON or word.isdigit():
            continue
        abbr = word.isupper() and len(word) <= 6
        camel = any(c.isupper() for c in word[1:]) and not word.isupper()
        latin = russian and bool(re.match(r"[A-Za-z]", word))
        proper = word[0].isupper() and not word.isupper() and word.lower() not in lower
        if not (abbr or camel or latin or proper):
            continue
        if at_start and not (abbr or camel or latin):
            starting.add(word)
            continue
        count[word] = count.get(word, 0) + 1
        first.setdefault(word, pos)
    for word in starting:
        if word in count:
            count[word] += 1
    return sorted(count, key=lambda w: (-count[w], first[w]))


def parse_glossary(text: str) -> list[str]:
    """Файл терминов: строки вида `- [канон, вариант, …]` (как `data/glossary.yaml` у expert-corpus) — берётся
    первый, остальные варианты — не термины; прочие непустые строки без `#` — по термину в строке."""
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        group = re.match(r"^-\s*\[(.*)\]", line)
        item = group[1].split(",")[0] if group else line.removeprefix("- ")
        item = " ".join(item.strip().strip("\"'").split())
        if 2 < len(item) <= 64:
            out.append(item)
    return out


_PLAIN: Final = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*")


def vocabulary_words(terms: Iterable[str]) -> list[str]:
    """Слова терминов для словаря Krisp: он принимает только отдельные слова из букв и апострофа, до 32 знаков.
    Короткие, обычные и слова с цифрами не берутся."""
    out: dict[str, str] = {}
    for term in terms:
        for part in re.split(r"[\s\-/.,]+", term):
            if 3 <= len(part) <= 32 and _PLAIN.fullmatch(part) and _fold(part) not in COMMON:
                out.setdefault(_fold(part), part)
    return list(out.values())


JOB_MAX: Final = 100  # терминов на задание всего
AUTO_MAX: Final = 40  # из них добытых из названия, описания и слайдов


def collect(groups: Iterable[tuple[str, Iterable[str]]]) -> list[Term]:
    """Группы `(источник, термины)` по убыванию важности → термины задания без повторов и с пределами."""
    out: list[Term] = []
    seen: set[str] = set()
    auto = 0
    for source, items in groups:
        for item in items:
            key = _fold(item)
            if key in seen or len(out) >= JOB_MAX:
                continue
            term = Term(item, source)
            if not term.explicit:
                if auto >= AUTO_MAX:
                    continue
                auto += 1
            seen.add(key)
            out.append(term)
    return out
