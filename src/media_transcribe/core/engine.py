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
- Настройка `local_model`: `parakeet` (по умолчанию, Parakeet TDT v3 на MLX) или `gigaam` (GigaAM v3, ONNX).
  Замер 25.12.2026 на записях владельца: точность одна (WER 2,1–2,4 %); Parakeet ~6 мин на час звука и до 5,4 ГБ
  памяти, GigaAM ~18 мин и 1,1–1,3 ГБ.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from . import errors as e
from . import retry, transcript

ENGINE_SETTING: Final = "engine"
FAILURE_SETTING: Final = "krisp_failure"
MODEL_SETTING: Final = "local_model"

AUTO, LOCAL, KRISP = "auto", "local", "krisp"
ENGINES: Final[tuple[str, ...]] = (AUTO, LOCAL, KRISP)
ON_FAILURE_LOCAL, ON_FAILURE_PAUSE = "local", "pause"
FAILURES: Final[tuple[str, ...]] = (ON_FAILURE_LOCAL, ON_FAILURE_PAUSE)
PARAKEET, GIGAAM = "parakeet", "gigaam"
MODELS: Final[tuple[str, ...]] = (PARAKEET, GIGAAM)
DEFAULTS: Final[dict[str, str]] = {ENGINE_SETTING: AUTO, FAILURE_SETTING: ON_FAILURE_LOCAL, MODEL_SETTING: PARAKEET}
CHOICES: Final[dict[str, tuple[str, ...]]] = {ENGINE_SETTING: ENGINES, FAILURE_SETTING: FAILURES, MODEL_SETTING: MODELS}

# Сколько свободной памяти нужно до загрузки модели, байт: пик замера 25.12.2026 (Parakeet 5,4 ГБ на куске 120 с,
# GigaAM 1,3 ГБ) с запасом. Меньше — задание ждёт, а не роняет Mac (M3 с 16 ГБ в замере память исчерпал).
GB: Final = 1 << 30
MEMORY_NEED: Final[dict[str, int]] = {PARAKEET: 6 * GB, GIGAAM: 2 * GB}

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
    model: str = PARAKEET
    krisp_down_until: float | None = None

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


def memory_need(model: str) -> int:
    """Свободной памяти, байт, нужно до загрузки модели (`MEMORY_NEED`)."""
    return MEMORY_NEED.get(model, MEMORY_NEED[PARAKEET])


def job_engine(meta: Mapping[str, Any]) -> str:
    """Движок задания по его `meta.json`: `local` или `krisp`. Нет записи (задания до ADR 0009) — `krisp`."""
    return LOCAL if meta.get("engine") == LOCAL else KRISP


def local_words(words: Sequence[Mapping[str, Any]], model: str, lang: str, duration: float) -> dict[str, Any]:
    """Слова процесса расшифровки → `words.json` той же схемы, что у Krisp: один спикер без имени («Спикер 1»), как
    у субтитров; `engine` — имя модели. Спикеров модель не различает (бэклог, docs/improvements.md)."""
    out = [{"w": str(w["w"]), "s": float(w["s"]), "e": float(w["e"]), "sp": "1"} for w in words]
    last = float(out[-1]["e"]) if out else 0.0
    return {
        "engine": model,
        "language": lang,
        "duration": round(max(duration, last), 3),
        "speakers": {"1": transcript.default_name("1", lang)},
        "words": out,
    }


def memory_available(sysctl: str) -> int | None:
    """Вывод `sysctl -n kern.memorystatus_level hw.memsize` → сколько памяти можно занять, байт: доля свободной
    памяти по оценке ядра (та же, что у `memory_pressure`: свободная, вытесняемая и сжимаемая), умноженная на объём.
    Вывод не тот — None (проверка памяти не держит задание)."""
    parts = sysctl.split()
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None
    level, total = int(parts[0]), int(parts[1])
    return total * min(level, 100) // 100 if total > 0 else None
