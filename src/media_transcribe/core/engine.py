"""Выбор движка расшифровки (ADR 0009, docs/architecture.md, «Движок расшифровки»).

Чистые правила, без ввода-вывода: служба читает настройки и состояние Krisp, шаг звука спрашивает адаптеры, а
решают функции этого модуля.

- Настройка `engine`: `auto` (по умолчанию) — Krisp, если он подключён и исправен, иначе расшифровка на Mac;
  `local` — всегда на Mac; `krisp` — всегда Krisp (без него задание получает `KRISP_NOT_CONFIGURED`). Задание
  может переопределить её (`add --engine`).
- Настройка `krisp_failure` — что делать, когда Krisp отказал системной ошибкой (нет входа, мост, место, ключ):
  `local` (по умолчанию) — это задание расшифровать на Mac и пометить почему (`engine_fallback` в `meta.json`,
  результат, уведомление); `pause` — пауза очереди, как до ADR 0009. Действует только при `engine` = `auto`:
  выбранный явно Krisp не подменяется молча.
- Настройка `local_model`: `auto` (по умолчанию) — модель по свободной памяти в момент старта шага расшифровки
  (`pick_model`), `parakeet` (Parakeet TDT v3 на MLX), `tinyasr` (TinyASR, отдельный бинарь; язык вне её пакетов
  или `auto` — GigaAM) или `gigaam` (GigaAM, ONNX) — всегда эта. С 28.12.2026
  `gigaam` — GigaAM для языка задания (`gigaam_for`): русский и английский — GigaAM v4, другой язык или `auto` —
  GigaAM Multilingual v2 (`gigaam-multi`, ставится по желанию). Модели задание на языке, которого она не знает, не
  достаётся никогда; в `meta.json`, записанном до замены, модель меняется на шаге расшифровки (`model_for_lang`).
  Замер 25.12.2026 на записях владельца: точность одна (WER 2,1–2,4 %); Parakeet ~4–5 мин на час звука и до
  ~2,8 ГБ памяти (куски 60 с, кэш MLX выключен), GigaAM v3 ~18 мин и 1,1–1,3 ГБ. Замер 28.12.2026 (ADR 0009):
  GigaAM v4 на русском и английском точнее v3 или наравне, быстрее на 20–60 %, пик 1,3–1,7 ГБ.
- Правило `auto` (решения владельца 25.12 и 28.12.2026): Parakeet — если доступно не меньше `MEMORY_NEED[parakeet]`
  при давлении памяти macOS «норма», не меньше порога плюс `PRESSURE_WARN_MARGIN` при «предупреждении» (на Mac
  владельца уровень скачет между 1 и 2 и в обычной работе) и памяти у Mac больше `SMALL_MAC`. Иначе лёгкая модель,
  без ожидания: TinyASR, а если она не готова или не знает языка задания (`auto`) — GigaAM этого языка (`light_for`).
  Готова только одна модель — она. Выбранная модель пишется в `meta.json`; меняется она только при сбое
  (`fallback_model`, `model_fallback`): Parakeet не хватило памяти — повтор на лёгкой; TinyASR упала
  или не нашла ни слова — на GigaAM.
- Термины (`core/terms.py`): настройка `hotwords` — общий список, `add --hotword` — свои термины задания, к ним —
  добытые из названия, описания, слайдов и файла `glossary.yaml`. Parakeet расшифровывает отрезки, где термин мог
  прозвучать, ещё раз лучевым поиском с бустером слов (`core/local_asr.HOTWORD_BOOST`, замер — ADR 0009); TinyASR
  получает названные людьми как подсказку своему лучевому поиску (ADR 0010); GigaAM и Krisp терминов при расшифровке
  не знают. После расшифровки любым движком похожие по звучанию слова исправляются (`core/terms.correct`); уверенности
  слов у TinyASR нет — её слова исправляются по более строгим порогам «уверенного» слова. Что применилось —
  `hotwords`, `terms` и `replacements` в `meta.json`.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

from . import errors as e
from . import retry, transcript
from .local_asr import speaks

ENGINE_SETTING: Final = "engine"
FAILURE_SETTING: Final = "krisp_failure"
MODEL_SETTING: Final = "local_model"
HOTWORDS_SETTING: Final = "hotwords"
HOTWORDS_MAX: Final = 100  # терминов на задание: бустер растёт с каждым, а луч и так медленнее жадного поиска
HOTWORD_MAX_LEN: Final = 64  # знаков в термине: это слово или короткое сочетание, а не фраза

AUTO, LOCAL, KRISP = "auto", "local", "krisp"
ENGINES: Final[tuple[str, ...]] = (AUTO, LOCAL, KRISP)
ON_FAILURE_LOCAL, ON_FAILURE_PAUSE = "local", "pause"
FAILURES: Final[tuple[str, ...]] = (ON_FAILURE_LOCAL, ON_FAILURE_PAUSE)
PARAKEET, TINYASR, GIGAAM, GIGAAM_MULTI = "parakeet", "tinyasr", "gigaam", "gigaam-multi"
# Модели на Mac (`setup --model`, `meta.json` `model`, `words.json` `engine`). Настройка `local_model` называет
# семейство: `gigaam` — GigaAM для языка задания (`gigaam_for`), отдельного значения у Multilingual нет.
MODELS: Final[tuple[str, ...]] = (PARAKEET, TINYASR, GIGAAM, GIGAAM_MULTI)
SETTING_MODELS: Final[tuple[str, ...]] = (PARAKEET, TINYASR, GIGAAM)
# `setup` без `--model`, `doctor` и подсказка `local_hint`: TinyASR — лёгкая модель, GigaAM v4 — её запас.
# Замер 28.12.2026 — GigaAM v4 точнее или в пределах 0,3 п. п.
# от Multilingual на русском и английском при пике 1,7 ГБ против 4,1, поэтому Multilingual (3,1 ГБ весов) — по
# желанию, для других языков.
DEFAULT_MODELS: Final[tuple[str, ...]] = (PARAKEET, TINYASR, GIGAAM)
MODEL_NAMES: Final[dict[str, str]] = {
    PARAKEET: "Parakeet", TINYASR: "TinyASR", GIGAAM: "GigaAM", GIGAAM_MULTI: "GigaAM Multilingual",
}  # fmt: skip
RU: Final = "ru"
MODEL_AUTO: Final = "auto"
MODEL_CHOICES: Final[tuple[str, ...]] = (MODEL_AUTO, *SETTING_MODELS)
DEFAULTS: Final[dict[str, str]] = {ENGINE_SETTING: AUTO, FAILURE_SETTING: ON_FAILURE_LOCAL, MODEL_SETTING: MODEL_AUTO}
VOCABULARY_SETTING: Final = "krisp_vocabulary"  # термины заданий → словарь Krisp (по умолчанию выключено)
VOCABULARY_OFF, VOCABULARY_ON = "off", "on"
DEFAULTS[VOCABULARY_SETTING] = VOCABULARY_OFF
CHOICES: Final[dict[str, tuple[str, ...]]] = {
    VOCABULARY_SETTING: (VOCABULARY_OFF, VOCABULARY_ON),
    ENGINE_SETTING: ENGINES,
    FAILURE_SETTING: FAILURES,
    MODEL_SETTING: MODEL_CHOICES,
}

# Сколько свободной памяти нужно до загрузки модели, байт: пик замера 25.12.2026 (Parakeet ~2,8 ГБ на куске 60 с с
# выключенным кэшем MLX, GigaAM 1,3 ГБ) с запасом. Меньше — задание ждёт, а не роняет Mac (M3 с 16 ГБ в замере
# память исчерпал). Пороги выбора `auto` — здесь же, одно место.
GB: Final = 1 << 30
# Замер 28.12.2026 (docs/adr/0009): пик GigaAM v4 1,3–1,7 ГБ — порог 2 ГБ как у v3; Multilingual v2 3,4–4,1 ГБ — 5 ГБ.
# TinyASR — 0,22–0,30 ГБ (docs/adr/0010) — порог 0,5 ГБ.
MEMORY_NEED: Final[dict[str, int]] = {PARAKEET: 4 * GB, TINYASR: GB // 2, GIGAAM: 2 * GB, GIGAAM_MULTI: 5 * GB}
SMALL_MAC: Final = (
    8 * GB
)  # памяти у Mac не больше — `auto` берёт лёгкую модель (`light_for`): Parakeet загнал бы его в подкачку
# Давление памяти macOS (`kern.memorystatus_vm_pressure_level`): 1 — норма, 2 — предупреждение, 4 — критично.
PRESSURE_NORMAL, PRESSURE_WARN, PRESSURE_CRITICAL = 1, 2, 4
PRESSURE_WARN_MARGIN: Final = 1 * GB  # при «предупреждении» Parakeet нужно больше на этот запас

# Отказ Krisp, после которого `auto` с `krisp_failure` = `local` расшифровывает задание на Mac: системные ошибки
# Krisp и моста и «ключа нет». Остальные (сеть, 5xx) — обычный повтор шага Krisp.
FALLBACK_CODES: Final[frozenset[str]] = frozenset(
    {e.NOT_LOGGED_IN, e.KRISP_NO_SPACE, e.SHAPE, e.NO_BRIDGE, e.KRISP_NOT_CONFIGURED, *retry.BRIDGE_PROFILE_CODES}
)
# Krisp отказал — сколько секунд `auto` не выбирает его для новых заданий (успешная проба снимает раньше).
KRISP_DOWN_HOLD: Final = 3600.0


@dataclass(frozen=True, slots=True)
class Conf:
    """Настройки движка на сейчас — снимок, который служба держит в памяти для потоков шагов (базу они не трогают).
    `krisp_down_until` — до какого времени (секунды `clock`) `auto` не выбирает Krisp после его отказа."""

    mode: str = AUTO
    on_failure: str = ON_FAILURE_LOCAL
    model: str = MODEL_AUTO
    krisp_down_until: float | None = None
    hotwords: tuple[str, ...] = ()  # общие термины (настройка `hotwords`)
    vocabulary: str = VOCABULARY_OFF  # настройка `krisp_vocabulary`

    def krisp_down(self, now: float) -> bool:
        return self.krisp_down_until is not None and now < self.krisp_down_until


def value(key: str, stored: object) -> str:
    """Действующее значение настройки движка: сохранённое, если оно из списка, иначе умолчание."""
    return stored if isinstance(stored, str) and stored in CHOICES[key] else DEFAULTS[key]


def check(key: str, raw: object) -> str | None:
    """Значение для `settings_set`: одно из списка или `None` (вернуть умолчание); иначе `MTError(BAD_REQUEST)`."""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or raw not in CHOICES[key]:
        raise e.MTError(e.BAD_REQUEST, f"{key} — одно из: {', '.join(CHOICES[key])}")
    return raw


def hotwords_value(raw: object) -> list[str]:
    """Термины из `add` или `settings_set`: список строк; пробелы по краям и подряд схлопываются, пустые и повторы
    (без учёта регистра) убираются. `None` — пусто. Иначе `MTError(BAD_REQUEST)`."""
    if raw is None:
        return []
    if not isinstance(raw, list | tuple):
        raise e.MTError(e.BAD_REQUEST, 'hotwords — список терминов, например ["Kubernetes", "Claude Code"]')
    out: list[str] = []
    seen: set[str] = set()
    for item in cast(Sequence[object], raw):
        if not isinstance(item, str):
            raise e.MTError(e.BAD_REQUEST, "hotwords — список строк")
        term = " ".join(item.split())
        if not term or term.casefold() in seen:
            continue
        if len(term) > HOTWORD_MAX_LEN:
            raise e.MTError(e.BAD_REQUEST, f"термин «{term[:20]}…» длиннее {HOTWORD_MAX_LEN} знаков")
        seen.add(term.casefold())
        out.append(term)
    if len(out) > HOTWORDS_MAX:
        raise e.MTError(e.BAD_REQUEST, f"терминов {len(out)}, можно не больше {HOTWORDS_MAX}")
    return out


def resolve(mode: str, *, krisp_ready: bool, local_ready: bool) -> str:
    """Движок задания: `krisp` или `local`. `krisp_ready` — ключ Krisp есть и Krisp не отказывал недавно;
    `local_ready` — у службы есть локальный движок (сама модель проверяется на шаге расшифровки)."""
    if mode == LOCAL:
        return LOCAL
    if mode == KRISP:
        return KRISP
    if krisp_ready or not local_ready:
        return KRISP
    return LOCAL


def falls_back(mode: str, on_failure: str, code: str) -> bool:
    """Отказ Krisp с кодом `code` уводит задание в локальную расшифровку (а не на паузу очереди)."""
    return mode == AUTO and on_failure == ON_FAILURE_LOCAL and code in FALLBACK_CODES


def model_meta(setting: str, lang: str = RU) -> dict[str, str]:
    """Поля модели для `meta.json` при выборе движка на Mac: ручная модель пишется сразу (`model`; `gigaam` — GigaAM
    языка задания), у `auto` — только `model_setting`: модель выберет шаг расшифровки по памяти (`pick_model`)."""
    if setting == PARAKEET:
        return {"model": PARAKEET, "model_setting": setting}
    if setting == TINYASR:
        return {"model": light_for(lang, (TINYASR,)), "model_setting": setting}
    if setting == GIGAAM:
        return {"model": gigaam_for(lang), "model_setting": setting}
    return {"model_setting": MODEL_AUTO}


def model_for_lang(model: str, lang: str) -> str:
    """Модель из `meta.json` для языка задания: модель, которая этого языка не знает (запись до 28.12.2026 или язык
    поменялся), заменяется GigaAM этого языка; остальные — как есть."""
    return model if speaks(model, lang) else gigaam_for(lang)


def memory_need(model: str) -> int:
    """Свободной памяти, байт, нужно до загрузки модели (`MEMORY_NEED`)."""
    return MEMORY_NEED.get(model, MEMORY_NEED[PARAKEET])


def job_engine(meta: Mapping[str, Any]) -> str:
    """Движок задания по его `meta.json`: `local` или `krisp`. Нет записи (задания до ADR 0009) — `krisp`."""
    return LOCAL if meta.get("engine") == LOCAL else KRISP


def local_words(words: Sequence[Mapping[str, Any]], model: str, lang: str, duration: float) -> dict[str, Any]:
    """Слова процесса расшифровки → `words.json` той же схемы, что у Krisp: один спикер без имени («Спикер 1»), как
    у субтитров; `engine` — имя модели. Спикеров модель не различает (бэклог, docs/improvements.md)."""
    out: list[dict[str, Any]] = [
        {"w": str(w["w"]), "s": float(w["s"]), "e": float(w["e"]), "sp": "1", **({"c": w["c"]} if "c" in w else {})}
        for w in words
    ]
    last = float(out[-1]["e"]) if out else 0.0
    return {
        "engine": model,
        "language": lang,
        "duration": round(max(duration, last), 3),
        "speakers": {"1": transcript.default_name("1", lang)},
        "words": out,
    }


@dataclass(frozen=True, slots=True)
class Memory:
    """Память Mac на сейчас: `available` — доступная по `vm_stat` (`parse_vm_stat`), байт; `total` — объём
    (`hw.memsize`); `pressure` — уровень давления macOS (`PRESSURE_NORMAL` — норма). Не прочиталось — None."""

    available: int | None
    total: int | None = None
    pressure: int | None = None


def gigaam_for(lang: str | None) -> str:
    """GigaAM для языка задания: русский и английский — GigaAM v4, другой (и `auto`) — Multilingual v2. Модели
    задание на языке, которого она не знает (`local_asr.MODEL_LANGS`), не достаётся никогда."""
    return GIGAAM if speaks(GIGAAM, lang) else GIGAAM_MULTI


def light_for(lang: str | None, ready: Sequence[str]) -> str:
    """Лёгкая модель задания: TinyASR, если она готова (`ready`) и знает язык, иначе GigaAM этого языка. Язык у
    TinyASR ровно один — задание с `auto` достаётся GigaAM Multilingual, как и раньше."""
    return TINYASR if TINYASR in ready and speaks(TINYASR, lang) else gigaam_for(lang)


def candidates(setting: str, lang: str | None = None) -> tuple[str, ...]:
    """Модели, которые может взять настройка `local_model` для задания на языке `lang`: у `auto` — Parakeet, TinyASR
    и её запас GigaAM этого языка; у ручного выбора — одна (`tinyasr` на языке, которого она не знает, — GigaAM).
    `lang` None (язык ещё не известен: готов ли Mac вообще) — модели настройки из `DEFAULT_MODELS`; Multilingual —
    по желанию, её отсутствие Mac не портит."""
    gigaam = GIGAAM if lang is None else gigaam_for(lang)
    tiny = (TINYASR,) if lang is None or speaks(TINYASR, lang) else ()
    if setting == PARAKEET:
        return (PARAKEET,)
    if setting == GIGAAM:
        return (gigaam,)
    if setting == TINYASR:
        return tiny or (gigaam,)
    return (PARAKEET, *tiny, gigaam)


def pick_model(setting: str, ready: Sequence[str], mem: Memory, lang: str = RU) -> str | None:
    """Модель задания по настройке `local_model` и языку задания (правило `auto` — в шапке модуля). `ready` —
    готовые модели. None — взять нечего (ни одна не готова)."""
    if setting == PARAKEET:
        return PARAKEET
    if setting in (GIGAAM, TINYASR):
        return light_for(lang, (setting,))
    light = light_for(lang, ready)
    got = [m for m in (PARAKEET, light) if m in ready]
    if len(got) <= 1:
        return got[0] if got else None
    if mem.total is not None and mem.total <= SMALL_MAC:
        return light
    # давление «критично» или не прочиталось — не Parakeet: его берём только при уверенности, что память есть
    margin = {PRESSURE_NORMAL: 0, PRESSURE_WARN: PRESSURE_WARN_MARGIN}.get(mem.pressure or 0)
    if margin is None or mem.available is None:
        return light
    return PARAKEET if mem.available >= MEMORY_NEED[PARAKEET] + margin else light


# Язык, который TinyASR пробует, когда на языке по умолчанию у файла не нашла ни слова.
_RETRY_LANG: Final[dict[str, str]] = {RU: "en", "en": RU}


def retry_lang(lang: str) -> str | None:
    """Второй язык для TinyASR, когда язык задания никто не называл: `ru` ↔ `en`; у других — None."""
    return _RETRY_LANG.get(lang)


def tinyasr_silent(lang: str) -> str:
    """Отказ «TinyASR не нашла ни слова»: на речи не того языка, что назван, она может промолчать, а у файла без
    `--lang` назван `ru`."""
    return (
        f"TinyASR не нашла ни слова. Язык задания — «{lang}»: если в записи другой, поставьте заново — "
        f"add … --lang <код> --again. Или в записи нет речи"
    )


def fallback_model(setting: str, model: str, lang: str, ready: Sequence[str], *, oom: bool) -> str | None:
    """Чем повторить задание, когда модель `model` упала: только у `auto` (выбранная явно не подменяется).
    Parakeet не хватило памяти (`oom`) — лёгкая модель (`light_for`); TinyASR упала по любой причине
    или не нашла ни слова — GigaAM.
    None — повторять нечем, ошибка остаётся."""
    if setting != MODEL_AUTO:
        return None
    if model == PARAKEET and oom:
        other = light_for(lang, ready)
    elif model == TINYASR:
        other = gigaam_for(lang)
    else:
        return None
    return other if other in ready else None


# Признаки нехватки памяти в последних строках stderr процесса расшифровки: MemoryError Python (код 3 процесса),
# отказ выделения в Metal у MLX (`[metal::malloc]`, `Insufficient Memory`), C++ `std::bad_alloc`, onnxruntime.
_OOM_MARKERS: Final = (
    "memoryerror",
    "не хватило памяти",
    "[metal::malloc]",
    "insufficient memory",
    "outofmemory",
    "out of memory",
    "bad_alloc",
    "unable to allocate",
    "failed to allocate",
)
OOM_EXIT: Final = 3  # код процесса расшифровки на MemoryError (adapters/asr_worker.py)


def out_of_memory(returncode: int, stderr: str) -> str | None:
    """Процесс расшифровки упал от нехватки памяти? Причина одной строкой или None (другая ошибка). Убит сигналом
    (код < 0: macOS при нехватке памяти убивает процесс, Metal — `SIGABRT`) — тоже нехватка."""
    text = stderr.lower()
    if returncode == OOM_EXIT or any(m in text for m in _OOM_MARKERS):
        return "не хватило памяти"
    if returncode < 0:
        return f"процесс убит сигналом {-returncode}"
    return None


def parse_vm_stat(text: str) -> int | None:
    """Вывод `vm_stat` → доступная память, байт. Не тот — None."""
    size = re.search(r"page size of (\d+) bytes", text)
    if size is None:
        return None
    pages: dict[str, int] = {}
    for name, count in re.findall(r"^Pages (free|inactive|speculative|purgeable):\s+(\d+)\.?$", text, re.MULTILINE):
        pages[name] = int(count)
    if not {"free", "inactive", "speculative"} <= pages.keys():
        return None
    # доступно = (free + inactive + speculative + purgeable) × размер страницы: всё это macOS отдаёт без подкачки
    # (purgeable программы сами разрешили выбросить). `kern.memorystatus_level` даёт больше, но не описан — не берём.
    return sum(pages.values()) * int(size.group(1))


def parse_sysctl(text: str) -> tuple[int | None, int | None]:
    """Вывод `sysctl -n hw.memsize kern.memorystatus_vm_pressure_level` → (объём, давление); строка не число — None."""
    parts = text.split()
    nums = [int(p) if p.isdigit() else None for p in parts[:2]] + [None, None]
    total = nums[0] or None
    return total, nums[1]
