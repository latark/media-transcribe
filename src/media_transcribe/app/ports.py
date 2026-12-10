"""Порты службы: протоколы шагов и хранилища, модель задания (docs/architecture.md, «Слои»).

Порты лежат в `app`, а не в `adapters`: служба их потребляет, а слой `app` не может импортировать `adapters`
(контракт import-linter). Настоящие адаптеры (`adapters/*.py`) реализуют эти протоколы, подделки —
`tests/fakes.py`. Адаптер сообщает об ошибке `core.errors.MTError` с кодом из протокола; любое другое
исключение служба считает `INTERNAL` (временная ошибка).

Каждый шаг пишет результат во временный путь, который дала служба; переименование в итоговое имя делает служба.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..core.states import State

type JSON = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Probe:
    """Что известно о записи до скачивания."""

    title: str
    duration: float | None
    has_video: bool
    language: str | None = None  # язык записи по площадке как есть (yt-dlp `language`); нет — None
    upload_date: str | None = None  # ГГГГ-ММ-ДД, как отдала площадка; нет — None
    channel: str | None = None  # канал или автор по площадке; нет — None


class StepContext(Protocol):
    """Связь шага со службой: ход шага и отмена."""

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        """Доля 0..1 (None — неизвестна) и подпись для строки меню; можно звать из любого потока."""
        ...

    def cancelled(self) -> bool:
        """Задание отменили или поставили на паузу: долгому шагу пора остановиться."""
        ...


class Fetcher(Protocol):
    """Площадка или файл: сведения, субтитры, скачивание (yt-dlp, сайты, копия файла)."""

    def probe(self, source: str, ctx: StepContext) -> Probe: ...

    def subtitles(self, source: str, auto: bool, ctx: StepContext) -> JSON | None:
        """Готовые субтитры площадки в формате `words.json` (engine="subtitles") или None, если их нет."""
        ...

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path:
        """Скачивает запись в пустую папку `dest_dir` и возвращает путь к файлу `media.<расширение>` в ней.

        `frames` — режим кадров задания, `keep_media` — класть ли исходник в результат: `frames == "none"` без
        `keep_media` — видео не нужно, площадка отдаёт только звук (`fetchers.audio_only`)."""
        ...


@dataclass(frozen=True, slots=True)
class Silences:
    """Тишина в звуке: длительность и участки `(начало, конец)` в секундах, по порядку."""

    duration: float
    spans: tuple[tuple[float, float], ...]


class Audio(Protocol):
    def extract(self, media: Path, dest: Path, ctx: StepContext) -> None:
        """Звук для Krisp (mp3, моно) в файл `dest`."""
        ...

    def silences(self, audio: Path, ctx: StepContext) -> Silences:
        """Длительность звука и тишина в нём (`ffmpeg silencedetect`): где резать на куски и где кончается речь."""
        ...

    def cut(self, audio: Path, start: float, end: float, dest: Path, ctx: StepContext) -> None:
        """Кусок `[start, end)` звука в файл `dest` (mp3, без перекодирования)."""
        ...


class Frames(Protocol):
    def extract(self, media: Path, dest_dir: Path, mode: str, every: int | None, ctx: StepContext) -> None:
        """Кадры в пустую папку `dest_dir` (`slide_<ЧЧММСС>.jpg`) по режиму из «Кадры»."""
        ...


class Transcriber(Protocol):
    """Krisp: загрузка, ожидание, слова."""

    def upload(self, audio: Path, name: str, language: str, ctx: StepContext) -> str:
        """Загружает звук встречей с именем `name` на языке `language` (ISO 639-1 или `auto`, `core/language.py`)
        и возвращает id встречи (журнал загрузок — дело адаптера)."""
        ...

    def wait(self, meeting_id: str, ctx: StepContext) -> None:
        """Ждёт готовой расшифровки (опрос с нарастающим шагом); готовая — возврат сразу."""
        ...

    def words(self, meeting_id: str, ctx: StepContext) -> JSON:
        """Слова со временем в формате `words.json` (engine="krisp")."""
        ...


class Cleaner(Protocol):
    def trash(self, meeting_id: str, seconds: float | None, ctx: StepContext) -> None:
        """В корзину Krisp — только встречу из своего журнала, ручную загрузку длиной `seconds` (длина куска звука);
        уже в корзине — не ошибка. Иначе — `MTError(NOT_ALLOWED)`, встреча не тронута."""
        ...


class KrispOps(Protocol):
    """Krisp вне заданий: ежедневная проба моста и место в хранилище."""

    def probe(self, meeting_id: str) -> JSON:
        """`krisp.tree` тестовой встречи; форма ответа не та — `MTError(SHAPE)` (или код моста)."""
        ...

    def space(self, limit_bytes: int | None) -> JSON:
        """`{"used_bytes", "limit_bytes"?, "meetings"}` — сумма размеров встреч аккаунта."""
        ...


class YoutubeOps(Protocol):
    """Вход в YouTube через мост (`youtube.login`, `youtube.cookies`; ADR 0006)."""

    def login(self) -> JSON:
        """`{"logged_in": bool, "count": int}`; сбой моста — `MTError` с кодом моста."""
        ...

    def observe(self, listener: Callable[[bool], None]) -> None:
        """Подписка на каждый ответ моста о входе (да/нет): из потока шага, при заходе yt-dlp с cookies и проверке."""
        ...

    def observe_launch(self, listener: Callable[[bool], None]) -> None:
        """Подписка на запуск профиля youtube (`app/profile_wake.py`): `True` — открываем, `False` — закончили."""
        ...


class ProfileLauncher(Protocol):
    """Запуск профиля Chrome, к которому мост привязал модуль youtube, без окна (ADR 0006)."""

    def launch(self) -> None:
        """Запустить и сразу вернуться; не вышло — `profile_wake.ProfileLaunchError` с понятной причиной."""
        ...


@dataclass(frozen=True, slots=True)
class Ports:
    fetcher: Fetcher
    audio: Audio
    frames: Frames
    transcriber: Transcriber
    cleaner: Cleaner
    krisp: KrispOps | None = None  # нет — `krisp_space` отвечает UNSUPPORTED, проба не идёт
    youtube: YoutubeOps | None = None  # нет — `youtube_login` отвечает UNSUPPORTED, вход не проверяется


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


@dataclass(frozen=True, slots=True)
class Job:
    """Строка таблицы jobs. `step` — шаг, к которому задание вернётся из paused/failed/dead."""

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


class Store(Protocol):
    """Хранилище очереди. Пишет только служба (ADR 0004); каждый метод — одна короткая транзакция."""

    def add(self, new: NewJob, now: str) -> tuple[Job, bool]:
        """Новое задание в `queued` или существующее живое (не отменённое) с тем же ключом; bool — «уже было»."""
        ...

    def get(self, job_id: int) -> Job | None: ...

    def live(self, key: str) -> Job | None:
        """Неотменённое задание с этим ключом (их не больше одного) или None."""
        ...

    def recent(self, limit: int) -> list[Job]: ...

    def active(self) -> list[Job]:
        """Задания в queued, шагах и failed — кандидаты планировщика."""
        ...

    def in_states(self, states: tuple[State, ...]) -> list[Job]:
        """Задания в этих состояниях, старые обновления первыми."""
        ...

    def update(self, job_id: int, expect: State, now: str, **fields: object) -> Job | None:
        """Меняет поля, если состояние всё ещё `expect` (иначе None). Поле `state` — последним в записи."""
        ...

    def delete(self, job_id: int, expect: State) -> bool:
        """Удаляет задание вместе с попытками, если оно ещё в состоянии `expect`; False — состояние уже другое."""
        ...

    def add_attempt(self, attempt: Attempt) -> None: ...

    def attempts(self, job_id: int) -> list[Attempt]: ...

    def registry_get(self, key: str) -> RegistryEntry | None: ...

    def registry_by_title(self, norm_title: str) -> list[RegistryEntry]:
        """Записи реестра с этим нормализованным названием, новые первыми."""
        ...

    def registry_put(self, entry: RegistryEntry, *, replace: bool) -> bool:
        """Добавляет запись; с `replace` — заменяет запись с тем же ключом, без него — прежнюю оставляет.
        True — запись добавлена или заменена."""
        ...

    def registry_out_dirs(self) -> set[str]:
        """Папки результатов, которые уже есть в реестре (заполнение задним числом их пропускает)."""
        ...

    def queue_get(self, name: str) -> object: ...

    def queue_set(self, name: str, value: object) -> None: ...

    def setting(self, name: str) -> object: ...

    def set_setting(self, name: str, value: object) -> None: ...


type Clock = Callable[[], float]
