"""Порты службы: протоколы шагов и хранилища (docs/architecture.md, «Слои»); модель задания — `core/jobs.py`.

Порты лежат в `app`, а не в `adapters`: служба их потребляет, а слой `app` не может импортировать `adapters`
(контракт import-linter). Настоящие адаптеры (`adapters/*.py`) реализуют эти протоколы, подделки —
`tests/fakes.py`. Адаптер сообщает об ошибке `core.errors.MTError` с кодом из протокола; любое другое
исключение служба считает `INTERNAL` (временная ошибка).

Каждый шаг пишет результат во временный путь, который дала служба; переименование в итоговое имя делает служба.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Unpack

from ..core.engine import Memory
from ..core.jobs import JSON, Attempt, Job, JobChanges, JobFields, NewJob, Options, RegistryEntry
from ..core.releases import Release
from ..core.states import State

# Модель очереди живёт в core (`core/jobs.py`); здесь — для тех, кто берёт её вместе с портами.
__all__ = ["JSON", "Attempt", "Job", "JobChanges", "JobFields", "NewJob", "Options", "RegistryEntry"]


@dataclass(frozen=True, slots=True)
class Probe:
    """Что известно о записи до скачивания."""

    title: str
    duration: float | None
    has_video: bool
    language: str | None = None  # язык записи по площадке как есть (yt-dlp `language`); нет — None
    upload_date: str | None = None  # ГГГГ-ММ-ДД, как отдала площадка; нет — None
    channel: str | None = None  # канал или автор по площадке; нет — None
    description: str | None = None  # подпись автора (у reels и TikTok в ней часто суть ролика); нет — None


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


class Speech(Protocol):
    """Детектор речи для проверки качества: что в промежутке без слов — речь или музыка и шум."""

    def speech(
        self, audio: Path, spans: Sequence[tuple[float, float]], work: Path, ctx: StepContext
    ) -> list[tuple[float, float]] | None:
        """Участки речи внутри промежутков `spans` записи `audio` (время от её начала, по порядку). `work` — пустая
        папка для служебных файлов. None — проверить нечем или не вышло; отмена задания — `StepInterrupted`."""
        ...


class Frames(Protocol):
    def extract(self, media: Path, dest_dir: Path, mode: str, every: int | None, ctx: StepContext) -> None:
        """Кадры в пустую папку `dest_dir` (`slide_<ЧЧММСС>.jpg`) по режиму из «Кадры»."""
        ...

    def text(self, slides: Path) -> str:
        """Текст на кадрах папки `slides` — источник терминов задания. Распознать нечем — пустая строка."""
        ...


class Transcriber(Protocol):
    """Krisp: загрузка, ожидание, слова."""

    def configured(self) -> bool:
        """Krisp подключён на этой машине (ключ и мост есть); для движка `auto` (`core/engine.py`). Сеть не нужна."""
        ...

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


class Vocabulary(Protocol):
    """Словарь терминов Krisp: в него уходят слова терминов заданий (настройка `krisp_vocabulary`)."""

    def push(self, terms: Sequence[str], language: str | None) -> JSON:
        """Добавить недостающие слова; чужие слова словаря не трогать. Итог — `{"added", "removed"}`."""
        ...


class LocalAsr(Protocol):
    """Расшифровка на Mac локальной моделью (ADR 0009): отдельный процесс в своём окружении (`setup`)."""

    def ready(self, model: str) -> str | None:
        """None — окружение и веса модели `model` поставлены; иначе причина для человека (что запустить)."""
        ...

    def memory(self) -> Memory:
        """Память Mac на сейчас (`engine.Memory`: доступная, объём, давление); что не прочиталось — None."""
        ...

    def transcribe(  # noqa: PLR0913, PLR0917 — термины и язык задания идут к модели рядом со звуком
        self, audio: Path, work: Path, model: str, ctx: StepContext, hotwords: Sequence[str] = (), lang: str = "ru"
    ) -> JSON:
        """Итог процесса модели для записи `audio`: `words` — [{"w", "s", "e"}] со временем от начала записи,
        `duration`, `pieces`, `speech_seconds`, `peak_bytes`, `hotwords` (сколько терминов модель применила); в
        `words.json` его переводит шаг (`engine.local_words`). `hotwords` — термины задания (их знает только Parakeet),
        `lang` — язык задания (GigaAM Multilingual получает его как язык речи).
        `work` — пустая папка для служебных файлов процесса. Отмена (`ctx.cancelled`) гасит процесс —
        `StepInterrupted`; процессу не хватило памяти — `OutOfMemory`."""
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


class Updates(Protocol):
    """Новые версии программы (ADR 0012)."""

    auto: bool  # суточная проверка разрешена окружением (`MT_UPDATE_CHECK=0` выключает)

    def latest(self) -> Release | None:
        """Последний опубликованный релиз или None; сеть и неверный ответ — `OSError`/`ValueError`."""
        ...

    def state(self) -> JSON:
        """`{"state": "idle"|"running"|"done"|"failed"|"rolled_back", "message"}` последнего обновления."""
        ...

    def start(self) -> None:
        """Запустить обновление отдельным процессом; не вышло — `MTError`."""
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
    local: LocalAsr | None = None  # нет — расшифровка только в Krisp (как до ADR 0009)
    vocabulary: Vocabulary | None = None  # нет — в словарь Krisp ничего не уходит
    speech: Speech | None = None  # нет — промежутки без слов не проверяются (остаются пометкой в quality.json)
    updates: Updates | None = None  # нет — новая версия не проверяется, `update_check` и `update` — UNSUPPORTED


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

    def update(
        self, job_id: int, expect: State, now: str, *, rev: int | None = None, **fields: Unpack[JobFields]
    ) -> Job | None:
        """Меняет поля, если состояние всё ещё `expect` и (когда задан) номер версии строки всё ещё `rev` — иначе
        None, ничего не записано. Каждая запись прибавляет к `rev` единицу. Поле `state` — последним в записи."""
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
