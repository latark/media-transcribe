"""Модель очереди: строки заданий, попыток и реестра, настройки задания из `add` (docs/architecture.md, «Задание»).

Только данные, без ввода-вывода: их пишет и читает хранилище (`app/ports.Store`, `adapters/store.py`), по ним
решает служба. `JobFields` — поля задания, которые служба меняет записью `Store.update`: имена — столбцы таблицы
`jobs`, типы проверяет pyright у вызывающего, неизвестное имя хранилище отвергает и во время работы.
"""

from dataclasses import dataclass
from typing import Any, TypedDict

from .states import State

type JSON = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Options:
    """Настройки задания из `add`."""

    frames: str = "slides"
    every: int | None = None
    subs: str = "manual"
    title: str | None = None
    out: str | None = None
    now: bool = False
    lang: str | None = None  # язык расшифровки; None — по сведениям площадки (`core/language.py`)
    keep_media: bool = False  # оставить исходный файл записи в папке результата (`media.<расширение>`)
    again: bool = False  # готовое задание с тем же ключом — в cancelled, ставим заново
    # Сверять с реестром «уже расшифровывали» (docs/architecture.md, «Реестр и дубли»): по ключу до постановки,
    # по названию и длительности после шага сведений. Ставят приложение и CLI; expert-corpus — нет.
    check: bool = False
    engine: str | None = None  # движок этого задания (`auto`, `local`, `krisp`); None — по настройке `engine`
    hotwords: tuple[str, ...] = ()  # свои термины задания (`add --hotword`); общие — настройка `hotwords`


@dataclass(frozen=True, slots=True)
class Job:
    """Строка таблицы jobs. `step` — шаг, к которому задание вернётся из paused/failed/dead. `rev` — номер версии
    строки: каждая запись задания прибавляет единицу, запись с ожидаемым `rev` (CAS) не пройдёт, если строку за это
    время меняли — даже если состояние вернулось прежним (пауза и снятие паузы во время шага)."""

    id: int
    key: str
    source: str
    url: str | None
    title: str
    state: State
    step: State
    frames: str
    every: int | None
    subs: str
    out: str | None
    now: bool
    attempt: int
    error_code: str | None
    error_message: str | None
    next_try_at: str | None
    pause_reason: str | None
    result_dir: str | None
    created: str
    updated: str
    lang: str | None = None  # язык расшифровки; None — ещё не выбран (до шага сведений)
    keep_media: bool = False  # оставить исходный файл записи в результате
    check_registry: bool = False  # сверить с реестром по названию после шага сведений (`add` с `check`)
    duplicate: JSON | None = None  # похожая запись реестра, из-за которой задание ждёт решения (pause_reason)
    rev: int = 0  # версия строки (схема базы 6)
    engine: str | None = None  # движок, заданный в `add --engine`; None — по настройке (схема базы 7)
    hotwords: tuple[str, ...] = ()  # свои термины задания из `add --hotword` (схема базы 8)


class JobChanges(TypedDict, total=False):
    """Поля задания, которые служба меняет вместе с переходом или без него (всё, кроме самого состояния)."""

    title: str
    step: State
    attempt: int
    error_code: str | None
    error_message: str | None
    next_try_at: str | None
    pause_reason: str | None
    result_dir: str | None
    lang: str | None
    duplicate: JSON | None


class JobFields(JobChanges, total=False):
    """Что служба меняет в задании одной записью (`Store.update`): поля и состояние; `state` пишется последним.
    Состояние меняет только `Service._apply` — с проверкой перехода по таблице `core/states.py`."""

    state: State


@dataclass(frozen=True, slots=True)
class RegistryEntry:
    """Строка реестра «уже расшифровывали» (таблица `registry`): живёт дольше задания (`forget` её не трогает).
    `key` — ключ задания или `legacy:<папка>` у результата без блока `source`."""

    key: str
    title: str
    norm_title: str
    duration: float | None
    done_at: str
    out_dir: str | None
    source_url: str | None = None
    lang: str | None = None


@dataclass(frozen=True, slots=True)
class NewJob:
    key: str
    source: str
    url: str | None
    title: str
    options: Options


@dataclass(frozen=True, slots=True)
class Attempt:
    job_id: int
    step: State
    attempt: int
    started: str
    finished: str
    ok: bool
    code: str | None
    message: str | None
    output: str | None
