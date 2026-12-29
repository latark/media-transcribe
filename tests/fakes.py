"""Подделки портов службы (app/ports.py). Только синтетика: ни настоящих записей, ни ответов Krisp."""

import asyncio
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path

from media_transcribe.app.ports import JSON, KrispOps, Ports, Probe, Silences, StepContext
from media_transcribe.core.engine import Memory
from media_transcribe.core.releases import Release

RESOURCE = {
    "probe": "net",
    "subtitles": "net",
    "fetch": "net",
    "audio": "ffmpeg",
    "silences": "ffmpeg",
    "cut": "ffmpeg",
    "frames": "ffmpeg",
    "vocabulary": "krisp",
    "upload": "krisp",
    "wait": "krisp",
    "words": "krisp",
    "trash": "krisp",
    "local": "asr",
}


async def wait_for(pred: Callable[[], object], timeout: float = 5.0, *, step: float = 0.005) -> None:  # noqa: ASYNC109
    """Ждёт, пока `pred()` станет истинным, но не дольше `timeout` с (иначе `AssertionError`). Вместо `sleep(0.1)`
    «на всякий случай»: тест идёт ровно столько, сколько нужно, и не зависит от скорости машины."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not pred():
        if loop.time() > deadline:
            raise AssertionError(f"условие не выполнилось за {timeout} с")
        await asyncio.sleep(step)


def synthetic_words(engine: str = "krisp") -> JSON:
    return {
        "engine": engine,
        "language": "ru",
        "duration": 3.0,
        "speakers": {"1": "Спикер 1"},
        "words": [
            {"w": "раз", "s": 0.0, "e": 0.5, "sp": "1"},
            {"w": "два", "s": 1.0, "e": 1.5, "sp": "1"},
            {"w": "три", "s": 2.0, "e": 2.5, "sp": "1"},
        ],
    }


class Fakes:
    """Общее состояние подделок: счётчик вызовов, очередь сбоев на метод, замер одновременности по ресурсам."""

    def __init__(  # noqa: PLR0913 — настройки подделок, все именованные после *
        self,
        *,
        subs: JSON | None = None,
        has_video: bool = True,
        title: str = "Синтетическая лекция",
        sleep: float = 0.0,
        words: JSON | None = None,
        krisp: KrispOps | None = None,
        audio_seconds: float = 3.0,
        silences: tuple[tuple[float, float], ...] = (),
        words_for: Callable[[str], JSON] | None = None,
        language: str | None = None,
        upload_date: str | None = None,
        channel: str | None = None,
        local: bool = False,
        krisp_configured: bool = True,
        speech: list[tuple[float, float]] | None = None,
    ) -> None:
        self.subs = subs
        self.words = words  # ответ Transcriber.words; нет — synthetic_words()
        self.krisp = krisp
        self.audio_seconds = audio_seconds  # длительность звука и тишина в нём — ответ Audio.silences
        self.silences = silences
        self.words_for = words_for  # слова по id встречи (куски); нет — self.words
        self.cuts: list[tuple[float, float]] = []
        self.has_video = has_video
        self.upload_date = upload_date  # сведения площадки — ответ Fetcher.probe
        self.channel = channel
        self.language = language  # язык записи по площадке — ответ Fetcher.probe
        self.title = title
        self.local = local  # есть ли у службы расшифровка на Mac (порт `LocalAsr`)
        self.krisp_configured = krisp_configured  # ответ Transcriber.configured
        self.speech = speech  # ответ Speech.speech; None — у службы нет детектора речи
        self.speech_asked: list[list[tuple[float, float]]] = []  # промежутки, о которых спрашивали
        self.slide_text = ""  # ответ Frames.text
        self.vocabulary: list[tuple[list[str], str | None]] = []  # вызовы Vocabulary.push
        self.local_ready: str | None = None  # ответ LocalAsr.ready всех моделей: None — готова
        self.not_ready: dict[str, str] = {}  # ответ LocalAsr.ready одной модели (поверх local_ready)
        self.free: list[int | None] = []  # доступная память в ответах LocalAsr.memory по очереди; кончились — available
        self.available: int | None = 12 * 1024**3
        self.total: int | None = 16 * 1024**3  # объём памяти Mac (hw.memsize)
        self.pressure: int | None = 1  # давление памяти: 1 — норма, 2 — предупреждение, 4 — критично
        self.local_words: list[JSON] | None = None  # слова процесса модели; нет — три синтетических
        self.local_models: list[str] = []
        # модели (или пары «модель, язык»), которые кончаются успешно, но без единого слова
        self.wordless: set[str | tuple[str, str]] = set()
        self.local_hotwords: list[list[str]] = []  # термины, с которыми звали модель, по вызовам
        self.local_langs: list[str] = []  # язык задания, с которым звали модель, по вызовам
        self.sleep = sleep
        self.hold: dict[str, threading.Event] = {}  # вызов метода ждёт события: тест решает, когда задание дойдёт
        self.calls: Counter[str] = Counter()
        self.fail: defaultdict[str, list[BaseException | None]] = defaultdict(list)  # None — этот вызов без сбоя
        self.uploaded: list[str] = []
        self.languages: list[str] = []  # язык каждой загрузки
        self.trashed: list[str] = []
        self.fetch_args: list[tuple[str, bool]] = []  # (режим кадров, keep_media) каждого скачивания
        self.trash_seconds: list[float | None] = []  # длина куска, переданная уборке
        self._lock = threading.Lock()
        self._active: Counter[str] = Counter()
        self.max_active: Counter[str] = Counter()
        self.max_total = 0

    def hit(self, name: str) -> None:
        res = RESOURCE[name]
        with self._lock:
            self.calls[name] += 1
            self._active[res] += 1
            self.max_active[res] = max(self.max_active[res], self._active[res])
            self.max_total = max(self.max_total, self._active.total())
            failure = self.fail[name].pop(0) if self.fail[name] else None
        try:
            if (gate := self.hold.get(name)) is not None and not gate.wait(30):
                raise AssertionError(f"тест не отпустил вызов {name}")
            if self.sleep:
                time.sleep(self.sleep)
            if failure is not None:
                raise failure
        finally:
            with self._lock:
                self._active[res] -= 1

    @property
    def ports(self) -> Ports:
        return Ports(
            fetcher=FakeFetcher(self),
            audio=FakeAudio(self),
            frames=FakeFrames(self),
            transcriber=FakeTranscriber(self),
            cleaner=FakeCleaner(self),
            krisp=self.krisp,
            local=FakeLocal(self) if self.local else None,
            vocabulary=FakeVocabulary(self),
            speech=None if self.speech is None else FakeSpeech(self),
        )


class FakeSpeech:
    def __init__(self, f: Fakes) -> None:
        self.f = f

    def speech(
        self, audio: Path, spans: Sequence[tuple[float, float]], work: Path, ctx: StepContext
    ) -> list[tuple[float, float]] | None:
        assert audio.is_file() and work.is_dir()
        self.f.speech_asked.append(list(spans))
        return self.f.speech


class FakeFetcher:
    def __init__(self, f: Fakes) -> None:
        self.f = f

    def probe(self, source: str, ctx: StepContext) -> Probe:
        self.f.hit("probe")
        return Probe(title=self.f.title, duration=3.0, has_video=self.f.has_video, language=self.f.language,
                     upload_date=self.f.upload_date, channel=self.f.channel)  # fmt: skip

    def subtitles(self, source: str, auto: bool, ctx: StepContext) -> JSON | None:
        self.f.hit("subtitles")
        return self.f.subs

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path:
        ctx.progress(0.5, "Скачиваю: половина")
        out = dest_dir / "media.mp4"
        out.write_bytes(b"synthetic media")
        self.f.hit("fetch")
        self.f.fetch_args.append((frames, keep_media))
        ctx.progress(1.0)
        return out


class FakeAudio:
    def __init__(self, f: Fakes) -> None:
        self.f = f

    def extract(self, media: Path, dest: Path, ctx: StepContext) -> None:
        assert media.is_file()
        dest.write_bytes(b"synthetic audio")
        self.f.hit("audio")

    def silences(self, audio: Path, ctx: StepContext) -> Silences:
        assert audio.is_file()
        self.f.hit("silences")
        return Silences(self.f.audio_seconds, self.f.silences)

    def cut(self, audio: Path, start: float, end: float, dest: Path, ctx: StepContext) -> None:
        assert audio.is_file()
        self.f.hit("cut")
        dest.write_bytes(f"synthetic piece {start}-{end}".encode())
        self.f.cuts.append((start, end))


class FakeFrames:
    def __init__(self, f: Fakes) -> None:
        self.f = f

    def extract(self, media: Path, dest_dir: Path, mode: str, every: int | None, ctx: StepContext) -> None:
        assert media.is_file()
        (dest_dir / "slide_000010.jpg").write_bytes(b"synthetic frame")
        self.f.hit("frames")

    def text(self, slides: Path) -> str:
        return self.f.slide_text


class FakeTranscriber:
    def __init__(self, f: Fakes) -> None:
        self.f = f

    def configured(self) -> bool:
        return self.f.krisp_configured

    def upload(self, audio: Path, name: str, language: str, ctx: StepContext) -> str:
        assert audio.is_file()
        ctx.progress(1.0, "Загружаю в Krisp")
        self.f.hit("upload")
        mid = f"meeting-{len(self.f.uploaded) + 1}"
        self.f.uploaded.append(name)
        self.f.languages.append(language)
        return mid

    def wait(self, meeting_id: str, ctx: StepContext) -> None:
        self.f.hit("wait")

    def words(self, meeting_id: str, ctx: StepContext) -> JSON:
        self.f.hit("words")
        if self.f.words_for is not None:
            return self.f.words_for(meeting_id)
        return self.f.words if self.f.words is not None else synthetic_words()


class FakeLocal:
    """Расшифровка на Mac без модели: слова — синтетика, память — по списку `Fakes.free`, сбой —
    `Fakes.fail["local"]`."""

    def __init__(self, f: Fakes) -> None:
        self.f = f

    def ready(self, model: str) -> str | None:
        return self.f.not_ready.get(model, self.f.local_ready)

    def memory(self) -> Memory:
        return Memory(self.f.free.pop(0) if self.f.free else self.f.available, self.f.total, self.f.pressure)

    def transcribe(  # noqa: PLR0913, PLR0917 — термины и язык задания идут к модели рядом со звуком
        self, audio: Path, work: Path, model: str, ctx: StepContext, hotwords: Sequence[str] = (), lang: str = "ru"
    ) -> JSON:
        assert audio.is_file()
        assert work.is_dir()
        ctx.progress(0.5, "Расшифровываю на Mac: кусок 1 из 1")
        self.f.local_models.append(model)
        self.f.local_hotwords.append(list(hotwords))
        self.f.local_langs.append(lang)
        self.f.hit("local")
        words = [] if self.f.wordless & {model, (model, lang)} else self.f.local_words
        if words is None:
            words = [
                {"w": "раз", "s": 0.1, "e": 0.4},
                {"w": "два", "s": 1.1, "e": 1.4},
                {"w": "три", "s": 2.1, "e": 2.4},
            ]
        return {"model": model, "words": words, "duration": self.f.audio_seconds, "pieces": 1}


class FakeVocabulary:
    def __init__(self, f: Fakes) -> None:
        self.f = f

    def push(self, terms: Sequence[str], language: str | None) -> JSON:
        self.f.hit("vocabulary")
        self.f.vocabulary.append((list(terms), language))
        return {"added": list(terms), "removed": []}


class FakeCleaner:
    def __init__(self, f: Fakes) -> None:
        self.f = f

    def trash(self, meeting_id: str, seconds: float | None, ctx: StepContext) -> None:
        self.f.hit("trash")
        self.f.trashed.append(meeting_id)
        self.f.trash_seconds.append(seconds)


class QuietCtx:
    """Контекст шага без службы: ход шага запоминается, отмена — по флагу."""

    def __init__(self, *, cancelled: bool = False) -> None:
        self.stop = cancelled
        self.labels: list[str | None] = []

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        self.labels.append(label)

    def cancelled(self) -> bool:
        return self.stop


class FakeUpdates:
    """Порт `Updates`: релиз и состояние обновления задаёт тест, `start` только считает вызовы."""

    def __init__(self, latest: str | None = "0.99.0") -> None:
        self.auto = True
        self.release = None if latest is None else Release(latest, f"v{latest}", f"https://github.com/x/y/v{latest}")
        self.fail: Exception | None = None
        self.status: JSON = {"state": "idle", "message": None}
        self.asked = 0
        self.started = 0

    def latest(self) -> Release | None:
        self.asked += 1
        if self.fail is not None:
            raise self.fail
        return self.release

    def state(self) -> JSON:
        return dict(self.status)

    def start(self) -> None:
        self.started += 1
