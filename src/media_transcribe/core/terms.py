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
from bisect import bisect_left
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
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


@lru_cache(maxsize=1 << 16)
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


_GAP_MIN: Final = 0.6  # самая дешёвая вставка: разница длин ключей на неё даёт нижнюю границу расстояния


def _distance(a: str, b: str, limit: float) -> float:
    """Взвешенное расстояние; больше `limit` — счёт обрывается (`inf`)."""
    prev = [0.0]
    for ch in b:
        prev.append(prev[-1] + _cost_gap(ch))
    for x in a:
        cur = [prev[0] + _cost_gap(x)]
        for j, y in enumerate(b, start=1):
            cur.append(min(prev[j] + _cost_gap(x), cur[j - 1] + _cost_gap(y), prev[j - 1] + _cost_sub(x, y)))
        if min(cur) > limit:
            return float("inf")
        prev = cur
    return prev[-1]


def similarity(a: Sequence[str], b: Sequence[str], floor: float = 0.0) -> float:
    """Лучшее сходство двух наборов ключей, 0…1. Ниже `floor` точное значение не нужно и не считается (0)."""
    best = 0.0
    for x in a:
        for y in b:
            size = max(len(x), len(y))
            if not size:
                continue
            limit = (1.0 - max(best, floor)) * size + 1e-9
            if abs(len(x) - len(y)) * _GAP_MIN > limit:
                continue
            score = 1.0 - _distance(x, y, limit) / size
            if score > best and score >= floor - 1e-9:
                best = score
    return best


# согласные с парной звонкой/глухой — один бит: замена внутри пары дешёвая
_CLASS: Final = {c: 1 << (ord(_FINAL_DEVOICE.get(c, c)) % 128) for c in "bcdfghjklmnpqrstvwxzčšž" if c not in _VOWELS}


def _mask(key: str) -> int:
    out = 0
    for ch in key:
        out |= _CLASS.get(ch, 0)
    return out


class _Index:
    """Отбор терминов, которые вообще могут дотянуть до порога, — дёшево, до расстояния. Нижняя граница расстояния:
    разница длин на самую дешёвую вставку и согласные, которых нет в другом ключе (каждая стоит не меньше 1)."""

    def __init__(self, keys_of: Sequence[Sequence[str]]) -> None:
        self.entries = sorted((len(k), _mask(k), i) for i, group in enumerate(keys_of) for k in group)
        self.seen: dict[tuple[str, float], frozenset[int]] = {}

    def near(self, key: str, floor: float) -> frozenset[int]:
        got = self.seen.get((key, floor))
        if got is None:
            size, mask, share = len(key), _mask(key), 1.0 - floor
            # ключ термина длиннее `size / floor` или короче допустимой разницы длин до порога не дотянет
            lo = bisect_left(self.entries, (int(size * (1 - share / _GAP_MIN)),))
            hi = bisect_left(self.entries, (int(size / (1 - share / _GAP_MIN)) + 2,))
            found: set[int] = set()
            for length, other, i in self.entries[lo:hi]:
                limit = share * max(length, size) + 1e-9
                if (
                    abs(length - size) * _GAP_MIN <= limit
                    and (mask & ~other).bit_count() <= limit
                    and (other & ~mask).bit_count() <= limit
                ):
                    found.add(i)
            got = self.seen[key, floor] = frozenset(found)
        return got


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


@lru_cache(maxsize=1 << 16)
def stems(word: str) -> tuple[tuple[str, str], ...]:
    """Возможные деления слова на основу и окончание, включая целое слово с пустым окончанием."""
    out = [(word, "")]
    low = word.lower()
    if _CYRILLIC.search(word):
        out += [(word[: -len(e)], word[-len(e) :]) for e in _ENDINGS if low.endswith(e) and len(low) - len(e) >= 3]
    return tuple(out)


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
# служебные слова: замена окна из нескольких слов их не съедает (если их нет в самом термине)
SERVICE: Final = frozenset(
    "в во на к ко с со у о об от до по за из для и а но не ни да то же бы ли при под над про без или что как "  # noqa: SIM905
    "the a an of to in on for and or is at by with".split()
)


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


@dataclass(frozen=True, slots=True)
class _Prepared:
    """Термин с посчитанными ключами — один раз на весь проход по расшифровке."""

    term: Term
    parts: tuple[str, ...]
    whole: tuple[str, ...]
    bases: tuple[tuple[str, tuple[str, ...]], ...]  # основы, к которым приставляется окончание слова


def _prepare(term: Term) -> _Prepared:
    parts = tuple(term.text.split())
    last = parts[-1]
    bases: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # обычное слово-термин («модель») сравнивается только целиком: иначе «модуле» → «моделье»
    if (last[:1].isupper() or term.source == "glossary") and _CYRILLIC.search(last):
        head = term.text[: len(term.text) - len(last)]
        found = dict.fromkeys(head + s for s, e in stems(last) if len(e) <= 1)
        bases = tuple((base, keys(base)) for base in found)
    return _Prepared(term, parts, keys(term.text), bases)


def _score(
    p: _Prepared, mine: tuple[str, ...], endings: Sequence[tuple[str, tuple[str, ...]]], floor: float
) -> tuple[float, str, int]:
    """(сходство, замена, длина ключа термина) — лучшая форма: термин как есть или основа с окончанием слова."""
    best = (0.0, p.term.text, 0)
    s = similarity(mine, p.whole, floor)
    if s:
        best = (s, p.term.text, min(map(len, p.whole), default=0))
    if p.bases:
        for ending, stem in endings:
            for base, theirs in p.bases:
                s = similarity(stem, theirs, max(floor, best[0]))
                if s > best[0] + 1e-9:
                    best = (s, base + ending, min(map(len, theirs), default=0))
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


def _windows(words: Sequence[Mapping[str, Any]], longest: int) -> Iterable[tuple[int, int, str]]:
    """Окна из 1…`longest` подряд идущих слов одного спикера: (начало, размер, текст без краёв)."""
    split = [_split_punct(str(w["w"])) for w in words]
    for i in range(len(words)):
        for n in range(1, longest + 1):
            end = i + n - 1
            if end >= len(words) or words[end].get("sp") != words[i].get("sp") or not split[end][1]:
                break  # конец записи, другой спикер или «слово» из одних знаков (тире)
            if n > 1 and (split[end - 1][2] or split[end][0]):
                break  # знак препинания внутри — это не один термин
            yield i, n, " ".join(core for _, core, _ in split[i : end + 1])


@dataclass(frozen=True, slots=True)
class _Hit:
    start: int
    size: int
    tokens: tuple[str, ...]
    prepared: _Prepared
    score: float
    text: str
    key: int  # длина ключа термина
    confidence: float | None


def _scan(
    words: Sequence[Mapping[str, Any]], terms: Sequence[Term], floor: Callable[[float | None], float]
) -> Iterable[_Hit]:
    """Пары «окно — термин» со сходством не ниже `floor(уверенность окна)`, где термин ещё не написан как надо.
    Внешний цикл — по окнам: ключи и проверки окна считаются один раз, а не на каждый термин."""
    prepared = [_prepare(t) for t in terms]
    known = [p.parts for p in prepared]
    longest = max((len(p.parts) for p in prepared), default=-1) + 1
    index = _Index([[*p.whole, *(k for _, theirs in p.bases for k in theirs)] for p in prepared])
    for i, n, body in _windows(words, longest):
        tokens = tuple(body.split())
        if all(_fold(t) in COMMON for t in tokens):
            continue
        conf = _confidence(words[i : i + n])
        low = floor(conf)
        mine = keys(body)
        endings = [(e, keys(stem)) for stem, e in stems(body) if e] if _CYRILLIC.search(body) else []
        holds: bool | None = None
        near: set[int] = set()
        for key in (*mine, *(k for _, stem in endings for k in stem)):
            near |= index.near(key, low)
        for p in (prepared[t] for t in sorted(near)):
            if n > len(p.parts) + 1:
                continue
            score, text, key = _score(p, mine, endings, low)
            if not score or score < low:
                continue
            if n == len(p.parts) and all(same_word(x, y) for x, y in zip(tokens, p.parts, strict=True)):
                continue  # уже написано верно (в нужной форме)
            if holds is None:
                holds = _holds(tokens, known)
            if holds:
                break
            yield _Hit(i, n, tokens, p, score, text, key, conf)


def _doubtful(confidence: float | None) -> bool:
    return confidence is not None and confidence < LOW_CONFIDENCE


def _eats_words(tokens: Sequence[str], parts: Sequence[str]) -> bool:
    """Замена окна проглотила бы служебное слово, которого нет в термине, или склеивала бы с обычным словом."""
    if len(tokens) < 2:
        return False
    own = {_fold(p) for p in parts}
    other = [t for t in map(_fold, tokens) if t not in own]
    banned = COMMON | SERVICE if len(tokens) > len(parts) else SERVICE
    return any(t in banned for t in other)


def matches(words: Sequence[Mapping[str, Any]], terms: Sequence[Term]) -> list[Match]:
    """Кандидаты замены, прошедшие пороги, без пересечений: лучшие по сходству — первыми."""
    found: list[Match] = []

    def floor(conf: float | None) -> float:
        return THRESHOLD - (LOW_CONFIDENCE_BONUS if _doubtful(conf) else 0.0)

    for h in _scan(words, terms, floor):
        term = h.prepared.term
        body = " ".join(h.tokens)
        need = THRESHOLD if term.explicit else THRESHOLD_AUTO
        if _doubtful(h.confidence):
            need -= LOW_CONFIDENCE_BONUS
        if h.key <= SHORT_KEY:
            need = max(need, SHORT_THRESHOLD)
        if h.key < MIN_KEY or h.score < need or _eats_words(h.tokens, h.prepared.parts):
            continue
        # добытый автоматически латинский термин из одного слова не заменяет уверенно распознанное русское — ни само,
        # ни вместе с соседом: «сервис» звучит как «Service», «в постгрес» — как «Postgres», но написано верно
        loan = not term.explicit and len(h.prepared.parts) == 1 and not _CYRILLIC.search(term.text)
        if loan and _CYRILLIC.search(body) and not _doubtful(h.confidence):
            continue
        new = _restyle(h.text, body)
        if new != body:
            found.append(Match(h.start, h.size, term, h.score, new, body, h.confidence))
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

    def floor(conf: float | None) -> float:
        return CANDIDATE_LOW if _doubtful(conf) else CANDIDATE

    spans = {
        (float(words[h.start]["s"]), float(words[h.start + h.size - 1]["e"]))
        for h in _scan(words, [Term(t) for t in terms], floor)
        if h.key >= MIN_KEY - 1
    }
    return sorted(spans)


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

_TOKEN: Final = re.compile(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё0-9'’+.-]*[A-Za-zА-Яа-яЁё0-9+]")
_URL: Final = re.compile(r"\b(?:https?://|www\.)\S+|\S+@\S+|[@#]\w+")


_MINOR: Final = frozenset("a an the to of in on for and or at by with vs и в во на по с к о у за из для а".split())  # noqa: SIM905


# конец предложения или пункта; точка внутри «Node.js» не в счёт
_BREAK: Final = re.compile(r"[.!?](?=\s|$)|[:;|•]")


def _title_case(part: str) -> bool:
    """Заголовок Title Case: не меньше трёх значимых слов без перечисления, и почти все значимые — с заглавной."""
    words = re.findall(r"[^\W\d_][\w'’]*", part)
    major = [w for w in words if w.lower() not in _MINOR]
    if len(major) < 3 or re.search(r"[,()—–/+&]", part):
        return False
    return sum(w[0].isupper() for w in major) >= 0.8 * len(major)


def extract(text: str) -> list[str]:
    """Имена собственные, аббревиатуры и латиница в русском тексте — по частоте, затем по порядку появления.
    Обычные слова, ссылки и адреса не берутся. Слово с заглавной в начале предложения берётся, только если оно так же
    встречается и в середине. В тексте на латинице из латинских слов берутся только аббревиатуры и CamelCase; в строке
    заголовка Title Case («How to Build Agents»)
    заглавная — не признак имени."""
    text = _URL.sub(" ", text.replace("_", " "))
    russian = len(_CYRILLIC.findall(text)) > len(re.findall(r"[A-Za-z]", text)) / 2
    lower = set(re.findall(r"\b[а-яёa-z]{3,}\b", text))
    count: dict[str, int] = {}
    first: dict[str, int] = {}
    starting: set[str] = set()
    # строка целиком прописными — заголовок слайда, а не аббревиатуры
    text = "\n".join("" if line.isupper() and len(line.split()) > 1 else line for line in text.split("\n"))
    pos = 0
    for part in (part for line in text.split("\n") for part in _BREAK.split(line)):
        titled = _title_case(part)
        english_title = titled and not _CYRILLIC.search(part)
        start = True
        for raw in _TOKEN.findall(part):
            pos += 1
            word = raw.strip(".-'’")
            at_start, start = start, False
            low = _fold(word)
            if len(word) < 3 or len(word) > 32 or low in COMMON or word.isdigit():
                continue
            abbr = word.isupper() and len(word) <= 6
            camel = any(c.isupper() for c in word[1:]) and not word.isupper()
            is_latin = bool(re.match(r"[A-Za-z]", word))
            latin = is_latin and russian and not english_title
            proper = (
                not titled
                and (russian or not is_latin)
                and word[0].isupper()
                and not word.isupper()
                and word.lower() not in lower
            )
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


_PLAIN: Final = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)*")


def vocabulary_words(terms: Iterable[str]) -> list[str]:
    """Слова терминов для словаря Krisp: он принимает только отдельные слова из букв и апострофа, до 32 знаков.
    Короткие, обычные и слова с цифрами не берутся."""
    out: dict[str, str] = {}
    for term in terms:
        for part in re.split(r"[\s\-/.,]+", term.replace("’", "'")):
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
