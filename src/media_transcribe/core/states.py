"""Состояния задания и таблица переходов (docs/architecture.md, «Задание»).

Рабочее состояние — шаг, который задание делает сейчас или сделает следующим. `paused`, `failed` и `dead`
помнят свой шаг отдельно (поле `step` задания): возврат идёт в начало этого шага.
"""

from collections.abc import Mapping
from enum import StrEnum


class State(StrEnum):
    QUEUED = "queued"
    PROBING = "probing"
    SUBTITLES = "subtitles"
    FETCHING = "fetching"
    AUDIO = "audio"
    FRAMES = "frames"
    UPLOADING = "uploading"
    TRANSCRIBING = "transcribing"
    WORDS = "words"
    TRANSCRIBING_LOCAL = "transcribing_local"
    VERIFYING = "verifying"
    CLEANING = "cleaning"
    DONE = "done"
    PAUSED = "paused"
    FAILED = "failed"
    DEAD = "dead"
    CANCELLED = "cancelled"


S = State

# Шаги по порядку. Каждый шаг — одно действие с файлом-результатом в папке задания.
STEPS: tuple[State, ...] = (
    S.PROBING,
    S.SUBTITLES,
    S.FETCHING,
    S.AUDIO,
    S.FRAMES,
    S.UPLOADING,
    S.TRANSCRIBING,
    S.WORDS,
    S.TRANSCRIBING_LOCAL,
    S.VERIFYING,
    S.CLEANING,
)

# Движок расшифровки задания (ADR 0009, `core/engine.py`): Krisp — шаги загрузки, ожидания и слов; локальный —
# один шаг `transcribing_local` на Mac. Какой выбран, решает шаг звука и пишет в `meta.json` задания.
KRISP_STEPS: frozenset[State] = frozenset({S.UPLOADING, S.TRANSCRIBING, S.WORDS})

# Кадры рядом с Krisp (docs/architecture.md, «Кадры рядом с Krisp»): когда запись идёт в Krisp, кадры — не шаг
# основной линии, а фоновая часть задания на ресурсе ffmpeg. Она идёт, пока задание в одном из этих шагов, а шаг
# `FRAMES_JOIN` (проверка качества) ждёт её конца: после него уборка удаляет запись, кадрам нужна она. Локальная
# расшифровка — так же: кадры идут рядом с ней, а не перед ней.
ALONGSIDE: frozenset[State] = frozenset({*KRISP_STEPS, S.TRANSCRIBING_LOCAL, S.VERIFYING})
FRAMES_JOIN = S.VERIFYING

# Состояния, из которых задание можно поставить на паузу или отменить: очередь и шаги.
WORKING: frozenset[State] = frozenset({S.QUEUED, *STEPS})
# Работа над заданием кончилась. Из done один переход — в cancelled (заново, `add` с `again`).
FINAL: frozenset[State] = frozenset({S.DONE, S.CANCELLED})

# Ход вперёд: следующий шаг или пропуск ненужных (субтитры найдены, кадров нет).
_FORWARD: dict[State, frozenset[State]] = {
    S.QUEUED: frozenset({S.PROBING}),
    S.PROBING: frozenset({S.SUBTITLES, S.FETCHING}),
    S.SUBTITLES: frozenset({S.FETCHING, S.VERIFYING}),
    S.FETCHING: frozenset({S.AUDIO, S.FRAMES, S.VERIFYING}),  # в проверку — субтитры есть, кадров нет, файл оставляют
    S.AUDIO: frozenset({S.FRAMES, S.UPLOADING, S.TRANSCRIBING_LOCAL}),
    S.FRAMES: frozenset({S.UPLOADING, S.TRANSCRIBING_LOCAL, S.VERIFYING}),
    # Из шагов Krisp — и в локальную расшифровку: Krisp отказал, а настройка велит расшифровать на Mac (`engine.py`).
    S.UPLOADING: frozenset({S.TRANSCRIBING, S.TRANSCRIBING_LOCAL}),
    S.TRANSCRIBING: frozenset({S.WORDS, S.TRANSCRIBING_LOCAL}),
    S.WORDS: frozenset({S.VERIFYING, S.TRANSCRIBING_LOCAL}),
    S.TRANSCRIBING_LOCAL: frozenset({S.VERIFYING}),
    S.VERIFYING: frozenset({S.CLEANING}),
    S.CLEANING: frozenset({S.DONE}),
}


def _table() -> dict[State, frozenset[State]]:
    table: dict[State, set[State]] = {s: set() for s in State}
    for src, dst in _FORWARD.items():
        table[src] |= dst
    for s in WORKING:
        table[s] |= {S.PAUSED, S.CANCELLED}
    for s in STEPS:
        # Временная ошибка → failed, постоянная или потолок попыток → dead.
        table[s] |= {S.FAILED, S.DEAD}
    resumable = {S.QUEUED, *STEPS}
    table[S.PAUSED] |= resumable | {S.CANCELLED}
    table[S.FAILED] |= set(STEPS) | {S.PAUSED, S.CANCELLED}
    table[S.DEAD] |= set(STEPS) | {S.CANCELLED}
    # Заново (`add` с `again`, или с `check`, когда папки результата уже нет): готовое задание уходит в cancelled,
    # ключ освобождается для нового. Это единственный выход из done; из cancelled выхода нет.
    table[S.DONE] |= {S.CANCELLED}
    return {s: frozenset(d) for s, d in table.items()}


TRANSITIONS: Mapping[State, frozenset[State]] = _table()


class TransitionError(ValueError):
    """Недопустимый переход."""

    def __init__(self, src: State, dst: State) -> None:
        super().__init__(f"переход {src} → {dst} недопустим")
        self.src = src
        self.dst = dst


def transition(src: State, dst: State) -> State:
    """Проверяет переход по таблице и возвращает новое состояние; недопустимый — TransitionError."""
    if dst not in TRANSITIONS[src]:
        raise TransitionError(src, dst)
    return dst


def needed_steps(
    *, subs_mode: str, subs_found: bool, frames_on: bool, keep_media: bool = False, engine: str = "krisp"
) -> tuple[State, ...]:
    """Шаги, которые нужны заданию при известных фактах.

    `subs_found` до шага `subtitles` неизвестно и считается False: решение о пропусках принимается после него.
    Кадры — шаг основной линии только без расшифровки (субтитры нашлись); с ней они идут фоновой частью
    (`ALONGSIDE`). Задание, которое уже стоит в `frames` (старая база, повтор упавших кадров), после них идёт в
    расшифровку. `engine` — движок задания: `krisp` (по умолчанию: задания до ADR 0009) или `local`.
    """
    transcribe = not subs_found
    krisp = transcribe and engine != "local"
    keep = {
        S.PROBING: True,
        S.SUBTITLES: subs_mode != "off",
        S.FETCHING: transcribe or frames_on or keep_media,
        S.AUDIO: transcribe,
        S.FRAMES: frames_on and not transcribe,
        S.UPLOADING: krisp,
        S.TRANSCRIBING: krisp,
        S.WORDS: krisp,
        S.TRANSCRIBING_LOCAL: transcribe and engine == "local",
        S.VERIFYING: True,
        S.CLEANING: True,
    }
    return tuple(s for s in STEPS if keep[s])


def next_state(  # noqa: PLR0913 — факты задания, все именованные после *
    current: State,
    *,
    subs_mode: str,
    subs_found: bool,
    frames_on: bool,
    keep_media: bool = False,
    engine: str = "krisp",
) -> State:
    """Следующее состояние после успешного шага `current` (или после `queued`)."""
    steps = needed_steps(
        subs_mode=subs_mode, subs_found=subs_found, frames_on=frames_on, keep_media=keep_media, engine=engine
    )
    if current is S.QUEUED:
        return transition(current, steps[0])
    order = STEPS.index(current)
    for s in steps:
        if STEPS.index(s) > order:
            return transition(current, s)
    return transition(current, S.DONE)
