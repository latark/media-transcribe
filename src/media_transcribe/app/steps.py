"""Шаги конвейера задания — в потоке шага, без базы и событий (docs/architecture.md, «Задание», «Krisp: куски»).

- Шаг идемпотентен: результат — файл в папке задания; есть файл — шаг пропускается. Порт пишет во временный путь
  (`*.part`), шаг переименовывает. Переход состояния в базе делает служба (`service.py`) после шага.
- Запись длиннее предела Krisp режется на куски (`core/chunks.py`, план — `audio.json`); каждый кусок — своя
  встреча (`krisp.json`, список `meetings`), слова кусков склеиваются со сдвигом времени. Шаги Krisp идут по
  кускам и записывают итог каждого куска сразу: повтор после сбоя на втором куске первый не трогает.
- Движок расшифровки (ADR 0009, `core/engine.py`) выбирает шаг звука и пишет в `meta.json` (`engine`, `model`):
  Krisp — шаги загрузки, ожидания и слов; локальный — один шаг `transcribing_local` (процесс модели на Mac, по
  одному на машину — свой ресурс `ASR`). Для локального движка запись не режется: куски по паузам режет сам процесс.
- Кадры при расшифровке через Krisp — `side_frames`: тот же шаг, но фоновой частью задания (служба, «Кадры рядом с
  Krisp» в docs/architecture.md); перехода он не делает.
- Здесь же связь потока шага со службой (`Run`, реализует `ports.StepContext`) и подписи шагов для меню.
"""

import asyncio
import math
import shutil
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol, cast

from ..core import chunks, cooldown, engine, jobkey, language, quality, refill, terms, transcript
from ..core import errors as E
from ..core.errors import MTError, OutOfMemory, RateLimited, StepInterrupted
from ..core.jobs import JSON, Job
from ..core.states import State, next_state
from . import jobfiles as F
from . import kept_audio, result
from .paths import Paths
from .ports import LocalAsr, Ports

S = State

# `ASR` — расшифровка на Mac: тяжёлый процесс модели, один на машину; своим ресурсом, а не `LOCAL`, чтобы быстрая
# проверка качества других заданий не ждала часовую расшифровку.
NET, FFMPEG, KRISP, LOCAL, ASR = "net", "ffmpeg", "krisp", "local", "asr"
RESOURCES: tuple[str, ...] = (NET, FFMPEG, KRISP, LOCAL, ASR)
RESOURCE: dict[State, str] = {
    S.PROBING: NET,
    S.SUBTITLES: NET,
    S.FETCHING: NET,
    S.AUDIO: FFMPEG,
    S.FRAMES: FFMPEG,
    S.UPLOADING: KRISP,
    S.TRANSCRIBING: KRISP,
    S.WORDS: KRISP,
    S.TRANSCRIBING_LOCAL: ASR,
    S.VERIFYING: LOCAL,
    S.CLEANING: KRISP,
}

LABELS: dict[State, str] = {
    S.QUEUED: "В очереди",
    S.PROBING: "Сведения о записи",
    S.SUBTITLES: "Ищу субтитры",
    S.FETCHING: "Скачиваю",
    S.AUDIO: "Готовлю звук",
    S.FRAMES: "Кадры",
    S.UPLOADING: "Загружаю в Krisp",
    S.TRANSCRIBING: "Krisp расшифровывает",
    S.WORDS: "Слова со временем",
    S.TRANSCRIBING_LOCAL: "Расшифровываю на Mac",
    S.VERIFYING: "Проверка качества",
    S.CLEANING: "Уборка",
    S.DONE: "Готово",
    S.PAUSED: "Пауза",
    S.FAILED: "Ждёт повтора",
    S.DEAD: "Не получилось",
    S.CANCELLED: "Отменено",
}


REFILL_LABEL = "Дорасшифровываю пропуск"


@dataclass(slots=True)
class Run:
    """Выполняемый шаг: связь потока шага с циклом службы (реализует ports.StepContext)."""

    job_id: int
    step: State
    loop: asyncio.AbstractEventLoop
    on_progress: Callable[[int, float | None, str | None], None]
    fraction: float | None = None
    label: str | None = None
    emitted: float = float("-inf")  # когда доля шага ушла подписчикам в последний раз (time.monotonic)
    stop: threading.Event = field(default_factory=threading.Event)
    resource: str = ""  # на чьём ресурсе идёт, если не на обычном для шага (`RESOURCE`)

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        f = None if fraction is None else min(max(fraction, 0.0), 1.0)
        self.loop.call_soon_threadsafe(self.on_progress, self.job_id, f, label)

    def cancelled(self) -> bool:
        return self.stop.is_set()


class NoRun:
    """Ход вне шага (отмена, самоуборка): прогресса нет, остановки нет."""

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        pass

    def cancelled(self) -> bool:
        return False


@dataclass(slots=True)
class PieceCtx:
    """Ход шага по кускам: доля шага = (готовые куски + доля текущего) / всего; в подписи — номер куска."""

    run: Run | NoRun
    index: int
    total: int
    step: State

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        if self.total <= 1:
            self.run.progress(fraction, label)
            return
        share = (self.index + (fraction or 0.0)) / self.total
        self.run.progress(share, f"{label or LABELS[self.step]}: кусок {self.index + 1} из {self.total}")

    def cancelled(self) -> bool:
        return self.run.cancelled()


@dataclass(slots=True)
class RefillCtx:
    """Ход дорасшифровки пропуска: подпись своя, доля — по пропускам."""

    run: Run
    index: int
    total: int

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        many = f" {self.index + 1} из {self.total}" if self.total > 1 else ""
        self.run.progress((self.index + (fraction or 0.0)) / self.total, f"{REFILL_LABEL}{many}")

    def cancelled(self) -> bool:
        return self.run.cancelled()


@dataclass(frozen=True, slots=True)
class Outcome:
    """Итог шага для службы: следующее состояние и то, что шаг узнал для базы (название, язык, папка результата)."""

    next: State
    title: str | None = None
    result_dir: str | None = None
    lang: str | None = None
    rate_limited: bool = False  # YouTube отказал в субтитрах по частоте запросов: службе — перерыв `cooldown.SUBS`
    again: bool = False  # шаг не окончен: его продолжение идёт на другом ресурсе (дорасшифровка пропуска)


class StepHost(Protocol):
    """Что шагам нужно от службы. Порты и пути читаются при каждом шаге: тесты подменяют `service.ports`."""

    ports: Ports
    paths: Paths

    def youtube_cooling(self, scope: str) -> bool: ...

    def engine_conf(self) -> engine.Conf:
        """Настройки движка — снимок в памяти службы (поток шага базу не читает)."""
        ...

    def now(self) -> float: ...

    def iso(self, t: float | None = None) -> str: ...

    def alert(self, level: str, code: str, title: str, body: str, job: int | None = None) -> None: ...


GLOSSARY = "glossary.yaml"  # файл терминов в <MT_HOME>; может быть ссылкой на словарь другого проекта
MEMORY_POLL = 30.0  # с между проверками свободной памяти перед загрузкой модели
_SOURCE_STEPS = frozenset({S.PROBING, S.SUBTITLES, S.FETCHING})  # шаги, которые идут к источнику (ссылке или файлу)


class Steps:
    """Шаги задания. Каждый: есть файл-результат — ничего не делает; иначе порт пишет во временный путь, шаг
    переименовывает. Возвращает `Outcome` только ради названия, языка или папки результата."""

    def __init__(self, host: StepHost, krisp_chunk: float) -> None:
        self._host = host
        self.krisp_chunk = krisp_chunk  # предел куска для Krisp, с; тесты ставят секунды
        self.memory_poll = MEMORY_POLL  # с между проверками свободной памяти; тесты ставят доли секунды

    @property
    def _ports(self) -> Ports:
        return self._host.ports

    def run(self, job: Job, step: State, run: Run) -> Outcome:
        if step in _SOURCE_STEPS and not jobkey.key_supported(job.key):
            site = job.key.partition(":")[0]
            raise MTError(
                E.NOT_ALLOWED,
                f"площадка {site} убрана из белого списка: источник не обработать, задание остаётся для просмотра",
            )
        d = self._host.paths.job_dir(job.id)
        d.mkdir(parents=True, exist_ok=True)
        steps: dict[State, Callable[[Job, Path, Run], Outcome | None]] = {
            S.PROBING: self.probing,
            S.SUBTITLES: self.subtitles,
            S.FETCHING: self.fetching,
            S.AUDIO: self.audio,
            S.FRAMES: self.frames,
            S.UPLOADING: self.uploading,
            S.TRANSCRIBING: self.transcribing,
            S.WORDS: self.words,
            S.TRANSCRIBING_LOCAL: self.transcribing_local,
            S.VERIFYING: self.verifying,
            S.CLEANING: self.cleaning,
        }
        extra = steps[step](job, d, run)
        if extra is not None and extra.again:
            return extra
        meta = F.read_json_or_empty(d / "meta.json")
        words = d / "words.json"
        subs_found = words.is_file() and F.read_json(words).get("engine") == "subtitles"
        nxt = next_state(
            step,
            subs_mode=job.subs,
            subs_found=subs_found,
            frames_on=F.frames_on(job, meta),
            keep_media=job.keep_media,
            engine=engine.job_engine(meta),
        )
        if extra is None:
            return Outcome(nxt)
        return replace(extra, next=nxt)

    def side_frames(self, job: Job, run: Run) -> None:
        """Кадры фоновой частью задания, рядом с шагами Krisp (`core.states.ALONGSIDE`): тот же шаг `frames`, но
        без перехода — итог только папка `slides/`. Её ждёт проверка качества (`FRAMES_JOIN`)."""
        d = self._host.paths.job_dir(job.id)
        d.mkdir(parents=True, exist_ok=True)
        self.frames(job, d, run)

    def probing(self, job: Job, d: Path, run: Run) -> Outcome:
        meta = d / "meta.json"
        if not meta.is_file():
            info = self._ports.fetcher.probe(job.source, run)
            # Язык расшифровки — здесь, один на задание (core/language.py): `language` — как сказала площадка,
            # `lang` — что уйдёт в Krisp. База узнаёт его из итога шага (пишет цикл службы, а не поток шага).
            lang = language.choose(job.lang, info.language)
            F.write_json(meta, {"title": info.title, "duration": info.duration, "has_video": info.has_video,
                                "language": info.language, "lang": lang,
                                # язык файла никто не называл — `ru` взят по умолчанию (`_transcribe`)
                                **({"lang_default": True} if job.url is None and job.lang is None
                                   and language.normalize(info.language) is None else {}),
                                "upload_date": info.upload_date, "channel": info.channel,
                                **({"description": info.description} if info.description else {})})  # fmt: skip
        data = F.read_json(meta)
        lang = F.job_lang(job, data)
        if job.title != job.source:
            return Outcome(S.PROBING, lang=lang)  # название дал владелец или это имя файла
        title = str(data.get("title") or "")
        return Outcome(S.PROBING, title=title or None, lang=lang)

    def subtitles(self, job: Job, d: Path, run: Run) -> Outcome | None:
        # Итог шага — subs.json и при «нет субтитров»: иначе после падения поиск пошёл бы заново.
        # YouTube отказал в субтитрах по частоте запросов (сейчас или недавно) — субтитры не просим, запись идёт
        # на звук и Krisp: повтор продлил бы ограничение, а cookies аккаунта на такой отказ не подставляются.
        if (d / "subs.json").is_file():
            return None
        auto = job.subs == "auto"
        youtube = job.key.startswith("youtube:")
        skipped = {"found": False, "auto": auto, "skipped": "rate_limited"}
        if youtube and self._host.youtube_cooling(cooldown.SUBS):
            F.write_json(d / "subs.json", skipped)
            return None
        try:
            found = self._ports.fetcher.subtitles(job.source, auto, run)
        except RateLimited:
            if not youtube:
                raise
            F.write_json(d / "subs.json", skipped)
            return Outcome(S.SUBTITLES, rate_limited=True)
        if found is not None:
            F.write_json(d / "words.json", {**found, "engine": "subtitles"})
        F.write_json(d / "subs.json", {"found": found is not None, "auto": auto})
        return None

    def fetching(self, job: Job, d: Path, run: Run) -> None:
        if F.media(d) is not None:
            return
        # `add --again`, пока хранится звук прошлого раза: запись нужна только ради звука — не скачиваем.
        meta = F.read_json_or_empty(d / "meta.json")
        audio_only = not job.keep_media and not F.frames_on(job, meta)
        if audio_only and kept_audio.reuse(self._host.paths.jobs, job.key, d, self._host.now()):
            return
        tmp = F.fresh_dir(d / "media.part")
        got = self._ports.fetcher.fetch(job.source, tmp, run, job.frames, job.keep_media)
        if got.parent != tmp or not got.is_file():
            raise MTError(E.INTERNAL, f"скачивание вернуло не файл в {tmp}: {got}")
        got.replace(d / f"media{got.suffix}")
        shutil.rmtree(tmp, ignore_errors=True)

    def audio(self, job: Job, d: Path, run: Run) -> None:
        if not (d / "audio.mp3").is_file():
            part = d / "audio.mp3.part"
            self._ports.audio.extract(F.need_media(d), part, run)
            part.replace(d / "audio.mp3")
        if (d / "audio.json").is_file():
            return
        eng = self.choose_engine(job, d)
        # План кусков и конец речи — из тишины в звуке (core/chunks.py); короткая запись — один кусок, сам audio.mp3.
        # Расшифровке на Mac куски Krisp не нужны: запись — одним куском (по паузам её режет процесс модели).
        found = self._ports.audio.silences(d / "audio.mp3", run)
        limit = self.krisp_chunk if eng == engine.KRISP else math.ceil(found.duration) + 1.0
        plan = chunks.pieces(found.duration, found.spans, limit)
        if len(plan) == 1:
            plan[0]["file"] = "audio.mp3"
        for i, p in enumerate(plan if len(plan) > 1 else []):
            if p["silent"]:
                continue  # кусок без речи в Krisp не уходит: расшифровка пустой записи не появится
            name = f"audio_{p['n']}.mp3"
            if not (d / name).is_file():
                run.progress(i / len(plan), f"Режу звук: кусок {p['n']} из {len(plan)}")
                part = d / f"{name}.part"
                self._ports.audio.cut(d / "audio.mp3", p["start"], p["end"], part, run)
                part.replace(d / name)
            p["file"] = name
        speech = chunks.speech_end(found.spans, 0.0, found.duration)
        F.write_json(d / "audio.json", {"duration": found.duration, "speech_end": speech,
                                        "limit": limit, "pieces": plan, "silences": found.spans})  # fmt: skip

    def choose_engine(self, job: Job, d: Path) -> str:
        """Движок задания (`core/engine.py`) — один раз, в `meta.json`: повтор шага и снятие паузы его не меняют."""
        path = d / "meta.json"
        meta = F.read_json_or_empty(path)
        if meta.get("engine") in (engine.KRISP, engine.LOCAL):
            return str(meta["engine"])
        conf = self._host.engine_conf()
        mode = job.engine or conf.mode
        configured = self._ports.transcriber.configured()
        ready = mode == engine.AUTO and not conf.krisp_down(self._host.now()) and configured
        # Mac годится, если модель готова; без ключа Krisp — в любом случае: шаг расшифровки скажет, что поставить.
        lp = self._ports.local
        local = lp is not None and (any(lp.ready(m) is None for m in engine.candidates(conf.model)) or not configured)
        eng = engine.resolve(mode, krisp_ready=ready, local_ready=local)
        meta = {**meta, "engine": eng, "engine_mode": mode}
        if eng == engine.LOCAL:
            meta.update(engine.model_meta(conf.model, F.job_lang(job, meta)))
        F.write_json(path, meta)
        return eng

    def frames(self, job: Job, d: Path, run: Run) -> None:
        if not (d / "slides").is_dir():
            tmp = F.fresh_dir(d / "slides.part")
            self._ports.frames.extract(F.need_media(d), tmp, job.frames, job.every, run)
            tmp.replace(d / "slides")

    def uploading(self, job: Job, d: Path, run: Run) -> None:
        plan = F.pieces(d)
        live = [p for p in plan if p.get("file")]
        meetings = F.meetings(d)
        done = {int(m["n"]) for m in meetings}
        lang = F.job_lang(job, F.read_json_or_empty(d / "meta.json"))
        if not done:
            self.push_vocabulary(job, d)  # до загрузки: словарь может пригодиться этому же заданию
        for i, p in enumerate(live):
            n = int(p["n"])
            if n in done:
                continue  # кусок уже загружен: его встреча в krisp.json
            name = chunks.meeting_name(job.key, job.created[:10], n, len(plan), job.id)
            ctx = PieceCtx(run, i, len(live), S.UPLOADING)
            mid = self._ports.transcriber.upload(d / str(p["file"]), name, lang, ctx)
            meetings.append({"n": n, "start": p["start"], "meeting_id": mid, "trashed": False})
            F.write_meetings(d, len(plan), meetings)  # сразу: сбой на следующем куске этот не повторит
        if not meetings:
            raise MTError(E.INTERNAL, "в записи нет кусков с речью — загружать в Krisp нечего")

    def transcribing(self, job: Job, d: Path, run: Run) -> None:
        # Своего файла нет: ожидание идемпотентно, готовая встреча возвращается сразу.
        meetings = F.meetings(d)
        for i, m in enumerate(meetings):
            self._ports.transcriber.wait(str(m["meeting_id"]), PieceCtx(run, i, len(meetings), S.TRANSCRIBING))

    def words(self, job: Job, d: Path, run: Run) -> None:
        if (d / "words.json").is_file():
            return
        meetings = F.meetings(d)
        total = len(F.pieces(d))
        parts: list[tuple[int, float, JSON]] = []
        for i, m in enumerate(meetings):
            n = int(m["n"])
            cache = d / f"words_{n}.json"  # слова куска: повтор после сбоя на следующем не читает их заново
            if cache.is_file():
                data = F.read_json(cache)
            else:
                ctx = PieceCtx(run, i, len(meetings), S.WORDS)
                data = self._ports.transcriber.words(str(m["meeting_id"]), ctx)
                if total > 1:
                    F.write_json(cache, data)
            parts.append((n, float(m.get("start") or 0.0), data))
        lang = F.job_lang(job, F.read_json_or_empty(d / "meta.json"))
        F.write_json(d / "words.json", chunks.merge(parts, total, lang))

    def transcribing_local(self, job: Job, d: Path, run: Run) -> Outcome | None:
        """Расшифровка на Mac: процесс модели в своём окружении (`ports.LocalAsr`). Модель выбирается здесь, один раз
        на задание (`engine.pick_model`, настройка `local_model`), и пишется в `meta.json`. Перед загрузкой модели шаг
        ждёт свободной памяти (`engine.memory_need`): на Mac с 16 ГБ модель рядом с браузером память исчерпала.
        У `auto` упавшая модель заменяется (`engine.fallback_model`, `model_fallback` в `meta.json`): Parakeet без
        памяти — TinyASR, TinyASR с любой ошибкой, без единого слова или не готовая — GigaAM.
        Термины задания (`job_terms`) получает Parakeet, TinyASR — только названные людьми (`_model_terms`); что
        применилось — `hotwords` в `meta.json`. У файла без названного языка TinyASR, не найдя ни слова, пробует
        второй (`engine.retry_lang`); сработал он — это язык задания (`lang` и `lang_retry` в `meta.json`).
        Слайды к этому времени могут ещё резаться (`ALONGSIDE`): расшифровка их не ждёт, исправление после неё —
        ждёт."""
        if (d / "words.json").is_file():
            return self._retried_lang(d)
        local = self._ports.local
        if local is None:
            raise MTError(E.LOCAL_NOT_READY, "в этой службе нет расшифровки на Mac — выберите движок krisp")
        lang = F.job_lang(job, F.read_json_or_empty(d / "meta.json"))
        meta, model, setting = self._local_model(local, d, lang, run)
        wanted = self.job_terms(job, d)
        meta = self._hotwords_meta(d, meta, wanted, model)
        while True:
            try:
                got, heard = self._transcribe(local, d, model, run, self._model_terms(wanted, model), lang)
                break
            except MTError as exc:
                ready = [m for m in engine.candidates(setting, lang) if local.ready(m) is None]
                oom = isinstance(exc, OutOfMemory)
                other = engine.fallback_model(setting, model, lang, ready, oom=oom)
                if other is None:
                    raise
                meta = self._fall_back(job, d, meta, (model, other), exc)
                model = other
                meta = self._hotwords_meta(d, meta, wanted, model)
                self._wait_memory(local, model, run)
        if heard != lang:
            meta = {**meta, "lang": heard, "lang_retry": {"from": lang, "to": heard}}
            F.write_json(d / "meta.json", meta)
        raw = got.get("words")
        items = cast(list[JSON], raw) if isinstance(raw, list) else []
        plan = F.read_json_or_empty(d / "audio.json")
        seconds = F.num(plan.get("duration")) or F.num(got.get("duration")) or 0.0
        F.write_json(d / "words.json", engine.local_words(items, model, heard, seconds))
        shutil.rmtree(d / "asr.part", ignore_errors=True)
        return self._retried_lang(d)

    def _transcribe(  # noqa: PLR0913, PLR0917 — то же, что получает процесс модели
        self, local: LocalAsr, d: Path, model: str, run: Run, hints: list[str], lang: str
    ) -> tuple[JSON, str]:
        """Один заход модели: итог и язык, на котором он получен. TinyASR на речи чужого языка может не упасть, а
        отдать пустой список: у языка по умолчанию — ещё заход на втором языке, а нет слов и там — отказ модели."""
        other = engine.retry_lang(lang) if F.read_json_or_empty(d / "meta.json").get("lang_default") else None
        for code in (lang, other):
            if code is None:
                break
            work = F.fresh_dir(d / "asr.part")
            got = local.transcribe(d / "audio.mp3", work, model, run, hints, code)
            if model != engine.TINYASR or got.get("words"):
                return got, code
        raise MTError(E.QUALITY, engine.tinyasr_silent(lang))

    @staticmethod
    def _retried_lang(d: Path) -> Outcome | None:
        """Язык задания сменился на расшифровке (`lang_retry`) — его узнаёт и база."""
        swap = F.read_json_or_empty(d / "meta.json").get("lang_retry")
        return Outcome(S.TRANSCRIBING_LOCAL, lang=str(cast(JSON, swap)["to"])) if isinstance(swap, dict) else None

    def _local_model(self, local: LocalAsr, d: Path, lang: str, run: Run) -> tuple[JSON, str, str]:
        """Модель задания: записанная в `meta.json` или выбранная сейчас по памяти (`_pick_model`). Возвращает
        `meta`, модель и настройку `local_model`, по которой она выбрана. Модель готова и памяти хватает."""
        meta = F.read_json_or_empty(d / "meta.json")
        setting = str(meta.get("model_setting") or "")
        model = str(meta.get("model") or "")
        if model in engine.MODELS and engine.model_for_lang(model, lang) != model:  # русскоязычной — только русское
            model = engine.model_for_lang(model, lang)
            meta = {**meta, "model": model}
            F.write_json(d / "meta.json", meta)
        if model not in engine.MODELS:  # модель ещё не выбрана (`auto`) — выбрать по памяти и записать
            setting = engine.value(engine.MODEL_SETTING, self._host.engine_conf().model)
            model = self._pick_model(local, setting, lang, run)
            meta = {**meta, "model": model, "model_setting": setting}
            F.write_json(d / "meta.json", meta)
            return meta, model, setting
        why = local.ready(model)
        if why and model == engine.TINYASR and setting == engine.MODEL_AUTO:
            backup = engine.gigaam_for(lang)
            if local.ready(backup) is None:  # записана TinyASR, а её больше нет — сразу запас
                model, why = backup, None
                meta = {**meta, "model": model}
                F.write_json(d / "meta.json", meta)
        if why:
            raise MTError(E.LOCAL_NOT_READY, why)
        self._wait_memory(local, model, run)
        return meta, model, setting

    def _fall_back(self, job: Job, d: Path, meta: JSON, swap: tuple[str, str], exc: MTError) -> JSON:
        """Замена упавшей модели: `model_fallback` в `meta.json` (`from` — первая из упавших) и предупреждение.
        Модель пишется до повтора: повтор шага после сбоя возьмёт уже её."""
        model, other = swap
        before = meta.get("model_fallback")
        first = cast(JSON, before).get("from") if isinstance(before, dict) else None
        reason = exc.reason if isinstance(exc, OutOfMemory) else "не справилась"
        fallback: JSON = {"from": first or model, "to": other, "reason": reason, "message": exc.message,
                          "at": self._host.iso()}  # fmt: skip
        meta = {**meta, "model": other, "model_fallback": fallback}
        F.write_json(d / "meta.json", meta)
        names = engine.MODEL_NAMES
        what = "не хватило памяти" if isinstance(exc, OutOfMemory) else "не справилась"
        self._host.alert(
            "warning", E.INTERNAL, f"{names[model]} {what} — расшифровываю {names[other]}",
            f"{job.title}: {exc.message}", job.id,
        )  # fmt: skip
        return meta

    @staticmethod
    def _model_terms(wanted: list[terms.Term], model: str) -> list[str]:
        """Термины, которые уходят модели. Parakeet — все: он перепроверяет только отрезки, где термин мог прозвучать.
        TinyASR подсказывает декодеру по всей записи, поэтому ей — только названные людьми (задание, настройка, файл):
        добытые из названия, описания и слайдов не замерены, их исправляет `correct_terms`. GigaAM терминов не знает."""
        if model == engine.PARAKEET:
            return [t.text for t in wanted]
        return [t.text for t in wanted if t.explicit] if model == engine.TINYASR else []

    def _hotwords_meta(self, d: Path, meta: JSON, wanted: list[terms.Term], model: str) -> JSON:
        """`hotwords` в `meta.json`: термины задания и получила ли их модель (`applied`). Терминов нет — поля нет."""
        if not wanted:
            return meta
        note = {"terms": [t.text for t in wanted], "applied": bool(self._model_terms(wanted, model))}
        meta = {**meta, "hotwords": note}
        F.write_json(d / "meta.json", meta)
        return meta

    def _pick_model(self, local: LocalAsr, setting: str, lang: str, run: Run) -> str:
        """Модель `auto` по памяти на сейчас и языку задания; даже GigaAM не помещается — ждёт и выбирает заново на
        каждом опросе (освободилось много — может взять и Parakeet). Ни одной готовой модели — `LOCAL_NOT_READY`."""
        why = {m: local.ready(m) for m in engine.candidates(setting, lang)}
        ready = [m for m, w in why.items() if w is None]
        if not ready:
            raise MTError(E.LOCAL_NOT_READY, next((w for w in why.values() if w), "модель на Mac не готова"))
        while True:
            mem = local.memory()
            model = engine.pick_model(setting, ready, mem, lang)
            if model is None:  # не бывает: готовая есть; на случай правки правила — та же ошибка
                raise MTError(E.LOCAL_NOT_READY, "модель на Mac не готова")
            if not self._short(model, mem.available, run):
                return model

    def _wait_memory(self, local: LocalAsr, model: str, run: Run) -> None:
        """Ждёт, пока доступной памяти станет не меньше нужного модели `model`; ход виден в меню, отмена прерывает."""
        while self._short(model, local.memory().available, run):
            pass

    def _short(self, model: str, have: int | None, run: Run) -> bool:
        """Памяти для `model` мало: подпись «жду свободной памяти», пауза опроса и True. Хватает или неизвестно —
        False сразу (проверка памяти задание не держит). Отмена или пауза задания во время ожидания —
        `StepInterrupted`."""
        need = engine.memory_need(model)
        if have is None or have >= need:
            return False
        gb = engine.GB
        run.progress(None, f"Жду свободной памяти: нужно {need / gb:g} ГБ, свободно {have / gb:.1f} ГБ")
        if run.stop.wait(self.memory_poll):
            raise StepInterrupted("ожидание памяти: задание на паузе или отменено")
        return True

    def job_terms(self, job: Job, d: Path) -> list[terms.Term]:
        """Термины задания по убыванию важности (`core/terms.collect`): свои (`add --hotword`), общие (настройка
        `hotwords`), файл `<MT_HOME>/glossary.yaml`, затем добытые из названия и канала, описания и текста слайдов
        (только из готовой папки `slides/`)."""
        meta = F.read_json_or_empty(d / "meta.json")
        glossary = self._host.paths.home / GLOSSARY
        own = terms.parse_glossary(glossary.read_text(encoding="utf-8", errors="replace")) if glossary.is_file() else []
        head = "\n".join(str(meta.get(k) or "") for k in ("title", "channel"))
        return terms.collect(
            [
                ("job", job.hotwords),
                ("settings", self._host.engine_conf().hotwords),
                ("glossary", own),
                ("title", terms.extract(head)),
                ("description", terms.extract(str(meta.get("description") or ""))),
                ("slides", terms.extract(self._slides_text(d))),
            ]
        )

    def _slides_text(self, d: Path) -> str:
        """Текст слайдов задания, распознанный один раз (`terms_slides.txt` в папке задания)."""
        cache = d / "terms_slides.txt"
        if cache.is_file():
            return cache.read_text(encoding="utf-8")
        if not (d / "slides").is_dir():
            return ""
        text = self._ports.frames.text(d / "slides")
        F.write_text(cache, text)
        return text

    def push_vocabulary(self, job: Job, d: Path) -> None:
        """Слова терминов — в словарь Krisp, если настройка `krisp_vocabulary` включена; что добавлено и убрано или
        почему не вышло — `krisp_vocabulary` в `meta.json`. Сбой словаря задание не роняет."""
        store = self._ports.vocabulary
        if store is None or self._host.engine_conf().vocabulary != engine.VOCABULARY_ON:
            return
        wanted = [t.text for t in self.job_terms(job, d)]
        meta = F.read_json_or_empty(d / "meta.json")
        lang = F.job_lang(job, meta)
        before = cast(JSON, meta.get("krisp_vocabulary") or {})
        try:
            got = store.push(wanted, lang if lang != "auto" else None)
            note: JSON = {k: [*(before.get(k) or []), *(got.get(k) or [])] for k in ("added", "removed")}
        except MTError as exc:
            note = {**before, "error": f"{exc.code}: {exc.message}"}
        F.write_json(d / "meta.json", {**meta, "krisp_vocabulary": note})

    def correct_terms(self, job: Job, d: Path) -> None:
        """Слова, похожие на термины по звучанию, — в правильное написание (`core/terms.py`), любым движком; субтитры
        набраны людьми или площадкой и не трогаются. Термины и их источники — `terms` в `meta.json`, что заменено —
        `replacements` там же (было, стало, время): по нему замену можно проверить и откатить. Замены пишутся в
        `meta.json` раньше слов: повтор после сбоя между ними посчитает то же самое."""
        data = F.read_json(d / "words.json")
        if data.get("engine") == "subtitles":
            return
        wanted = self.job_terms(job, d)
        if not wanted:
            return
        words, log = terms.correct(cast(list[JSON], data.get("words") or []), wanted)
        meta = F.read_json_or_empty(d / "meta.json")
        meta["terms"] = [{"term": t.text, "source": t.source} for t in wanted]
        if log:
            meta["replacements"] = log
        F.write_json(d / "meta.json", meta)
        if log:
            F.write_json(d / "words.json", {**data, "words": words})

    def verifying(self, job: Job, d: Path, run: Run) -> Outcome | None:
        """Замены терминов, проверка качества (`core/quality.py`) и `transcript.md`. Найден пропуск речи, а модель
        на Mac есть — план в `refill.json` и выход с `again`: служба продолжит этот же шаг на ресурсе `ASR` (модель
        на машине одна за раз), там пропуск дорасшифруется и проверка пройдёт по новым словам."""
        planned = d / "refill.json"
        if not (d / "transcript.md").is_file() and not planned.is_file():
            if (d / "krisp.json").is_file():
                self.push_vocabulary(job, d)  # термины слайдов — следующим записям
            self.correct_terms(job, d)  # до проверки качества: она сверяет то, что уйдёт в результат
        # Проверка качества — до уборки: в корзину Krisp встреча уходит только после неё.
        if not (d / "quality.json").is_file():
            # Длительность и конец речи — из audio.json (ffprobe и silencedetect звука); его нет (субтитры, старое
            # задание) — длительность из сведений о записи, конец речи — конец звука.
            plan = F.read_json_or_empty(d / "audio.json")
            meta = F.read_json_or_empty(d / "meta.json")
            seconds = F.num(plan.get("duration")) or F.num(meta.get("duration"))
            end = F.num(plan.get("speech_end"))
            parts = [
                quality.Piece(float(p["start"]), float(p["end"]), float(p["speech_end"]))
                for p in cast(list[JSON], plan.get("pieces") or [])
            ]
            note = F.read_json_or_empty(planned)
            if note and not note.get("done") and seconds:
                note = self._refill(job, d, note, seconds, run)
                F.write_json(planned, note)
            words = F.read_json(d / "words.json")
            gaps = self._gaps(d, words, seconds, plan, run)
            if not note and seconds and self._ready_models(job, d):
                # Дорасшифровывается только подтверждённое детектором речи: на музыке модель выдумывала бы слова.
                found = [g for g in quality.lost(gaps, seconds, end, parts) if g.speech is not None]
                if found and (d / "audio.mp3").is_file():
                    F.write_json(planned, {"gaps": [[g.start, g.end] for g in found]})
                    return Outcome(S.VERIFYING, again=True)
            report = quality.check(words, seconds, end, parts, gaps)
            if note.get("refilled"):
                report["refilled"] = note["refilled"]
            F.write_json(d / "quality.json", report)
        if not (d / "transcript.md").is_file():
            meta = F.read_json_or_empty(d / "meta.json")
            words = F.read_json(d / "words.json")
            F.write_text(d / "transcript.md", transcript.markdown(words, F.job_lang(job, meta)))
        return None

    def _gaps(self, d: Path, words: JSON, seconds: float | None, plan: JSON, run: Run) -> list[quality.Gap]:
        """Промежутки без слов со звуком и сколько в них речи (`core/quality.py`). Детектор речи запускается, только
        если такие есть."""
        silences = [(float(a), float(b)) for a, b in cast(list[list[float]], plan.get("silences") or [])]
        suspects = quality.suspects(words, seconds, silences)
        if not suspects:
            return []
        detector, audio = self._ports.speech, d / "audio.mp3"
        found = None
        if detector is not None and audio.is_file():
            work = F.fresh_dir(d / "vad.part")
            found = detector.speech(audio, suspects, work, run)
            shutil.rmtree(work, ignore_errors=True)
        return [quality.Gap(a, b, None if found is None else quality.heard((a, b), found)) for a, b in suspects]

    def _ready_models(self, job: Job, d: Path) -> list[str]:
        """Готовые модели на Mac, которые настройка `local_model` может дать заданию."""
        local = self._ports.local
        if local is None:
            return []
        lang = F.job_lang(job, F.read_json_or_empty(d / "meta.json"))
        setting = engine.value(engine.MODEL_SETTING, self._host.engine_conf().model)
        return [m for m in engine.candidates(setting, lang) if local.ready(m) is None]

    def _refill(self, job: Job, d: Path, note: JSON, seconds: float, run: Run) -> JSON:
        """Пропуски из плана `refill.json` — моделью на Mac (`core/refill.py`): кусок с полями, слова со сдвигом,
        замены терминов, вклейка в `words.json`. Нет модели, мало памяти или модель упала — пропуск остаётся, и
        проверка качества о нём предупредит; задание из-за дорасшифровки не падает. Возвращает план с итогом."""
        done: JSON = {**note, "done": True, "refilled": []}
        local, ready = self._ports.local, self._ready_models(job, d)
        if local is None or not ready:
            return {**done, "skipped": "модель на Mac не готова"}
        lang = F.job_lang(job, F.read_json_or_empty(d / "meta.json"))
        setting = engine.value(engine.MODEL_SETTING, self._host.engine_conf().model)
        mem = local.memory()
        model = engine.pick_model(setting, ready, mem, lang)
        if model not in ready or (mem.available is not None and mem.available < engine.memory_need(model)):
            return {**done, "skipped": "не хватает свободной памяти"}
        data = F.read_json(d / "words.json")
        words = cast(list[JSON], data.get("words") or [])
        wanted = self.job_terms(job, d)
        hotwords = self._model_terms(wanted, model)
        gaps = [(float(a), float(b)) for a, b in cast(list[list[float]], note.get("gaps") or [])]
        replaced: list[JSON] = []
        for i, gap in enumerate(gaps):
            lo, hi = refill.window(gap, seconds)
            work = F.fresh_dir(d / "refill.part")
            ctx = RefillCtx(run, i, len(gaps))
            ctx.progress(None)
            try:
                self._ports.audio.cut(d / "audio.mp3", lo, hi, work / "gap.mp3", ctx)
                got = local.transcribe(work / "gap.mp3", work, model, ctx, hotwords, lang)
                found = cast(list[JSON], got.get("words") or [])
                log: list[JSON] = []
                if wanted:
                    found, log = terms.correct(found, wanted)
                words, added = refill.splice(words, found, gap, lo, model)
            except (MTError, OSError, KeyError, TypeError, ValueError) as exc:
                if run.cancelled():
                    raise StepInterrupted("дорасшифровка: задание на паузе или отменено") from exc
                done["skipped"] = str(exc)
                continue
            if added:
                done["refilled"].append({"start": gap[0], "end": gap[1], "words": added, "model": model})
                # время замены — от начала куска; замены в полях (не вклеенных словах) не пишем
                replaced += [r for x in log if gap[0] <= (r := {**x, "at": round(x["at"] + lo, 3)})["at"] <= gap[1]]
        shutil.rmtree(d / "refill.part", ignore_errors=True)
        if done["refilled"]:
            F.write_json(d / "words.json", {**data, "words": words})
        if replaced:
            meta = F.read_json_or_empty(d / "meta.json")
            meta["replacements"] = [*cast(list[JSON], meta.get("replacements") or []), *replaced]
            F.write_json(d / "meta.json", meta)
        return done

    def cleaning(self, job: Job, d: Path, run: Run) -> Outcome:
        if (d / "krisp.json").is_file():
            meetings = F.meetings(d)
            plan = F.pieces(d)
            total = len(plan)
            # Задание ушло на Mac после отказа Krisp (ADR 0009): Krisp может так и не отвечать. Сбой корзины тогда
            # не держит готовую расшифровку — встречи остаются в `krisp.json`, их уберёт самоуборка.
            fell_back = isinstance(F.read_json_or_empty(d / "meta.json").get("engine_fallback"), dict)
            for i, m in enumerate(meetings):
                if m.get("trashed"):
                    continue
                F.need_quality(d)  # страж: без пройденной проверки встречи не трогаем
                # Длина куска — для сверки длительности встречи перед корзиной (адаптер, krisp_tree.own_upload).
                seconds = F.piece_seconds(d, plan, int(m["n"]))
                ctx = PieceCtx(run, i, len(meetings), S.CLEANING)
                try:
                    self._ports.cleaner.trash(str(m["meeting_id"]), seconds, ctx)
                except MTError as err:
                    if not fell_back or err.code not in engine.FALLBACK_CODES:
                        raise
                    break  # самоуборка повторит и, если корзина снова откажет, предупредит (alert из цикла службы)
                m["trashed"] = True
                F.write_meetings(d, total, meetings)  # каждая встреча — сразу: повтор не зовёт корзину заново
        out = Path(job.out) if job.out else result.result_dir(self._host.paths.out_root, job)
        now = self._host.now()
        result.publish(job, d, out, now, self._host.iso(now + kept_audio.KEEP_AUDIO_SECONDS))
        return Outcome(S.CLEANING, result_dir=str(out))
