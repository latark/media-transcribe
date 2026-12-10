"""Служба: очередь, планировщик шагов, повторы, пауза, восстановление (docs/architecture.md, «Задание», «Нагрузка»).

Устройство:
- Состояние задания в базе — шаг, который оно делает или сделает следующим. Что выполняется прямо сейчас, знает
  только память службы (`_running`), поэтому после падения задание просто начинает свой шаг заново.
- Шаг идемпотентен: результат — файл в папке задания; есть файл — шаг пропускается. Порт пишет во временный путь
  (`*.part`), служба переименовывает; переход состояния в базе — после файла, последней записью.
- Ресурсы: сеть (сведения, субтитры, скачивание), ffmpeg (звук, кадры), Krisp (загрузка, ожидание, слова, уборка),
  местный (проверка). На каждом ресурсе в каждый момент — не больше одного шага.
- Ошибка шага: временная → `failed` и повтор через `core.retry.delay`, после потолка — `dead`; системная → шаг
  остаётся, вся очередь на паузе с причиной — кодом ошибки — и событие `alert`; постоянная → сразу `dead`.
- Вся работа с базой и событиями — в потоке цикла asyncio; сами шаги — в потоках (`asyncio.to_thread`).
- Запись длиннее предела Krisp режется на куски (`core/chunks.py`, план — `audio.json`); каждый кусок — своя
  встреча (`krisp.json`, список `meetings`), слова кусков склеиваются со сдвигом времени (docs/architecture.md,
  «Krisp: куски»). Шаги Krisp идут по кускам и записывают итог каждого куска сразу: повтор после сбоя на втором
  куске первый не трогает.
"""

import asyncio
import contextlib
import errno
import hashlib
import json
import os
import random
import re
import shutil
import threading
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from ..core import chunks, jobkey, krisp_space, krisp_tree, language, quality, registry, retry, transcript
from ..core import errors as E
from ..core.errors import MTError
from ..core.states import FINAL, WORKING, State, next_state, transition
from .paths import Paths
from .ports import JSON, Attempt, Job, NewJob, Options, Ports, RegistryEntry, Store
from .profile_wake import ProfileLaunchError

S = State

FRAME_MODES = frozenset({"slides", "screen", "interval", "describe", "none"})
SUBS_MODES = frozenset({"manual", "auto", "off"})
# Причины паузы очереди — множество: эти три ставят клиенты, системная ошибка ставит свой код (SHAPE, …).
CLIENT_PAUSE_REASONS = frozenset({"user", "power", "thermal"})
DEFAULT_EVERY = 10
RECENT = 50

NET, FFMPEG, KRISP, LOCAL = "net", "ffmpeg", "krisp", "local"
RESOURCES: tuple[str, ...] = (NET, FFMPEG, KRISP, LOCAL)
RESOURCE: dict[State, str] = {
    S.PROBING: NET,
    S.SUBTITLES: NET,
    S.FETCHING: NET,
    S.AUDIO: FFMPEG,
    S.FRAMES: FFMPEG,
    S.UPLOADING: KRISP,
    S.TRANSCRIBING: KRISP,
    S.WORDS: KRISP,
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
    S.VERIFYING: "Проверка качества",
    S.CLEANING: "Уборка",
    S.DONE: "Готово",
    S.PAUSED: "Пауза",
    S.FAILED: "Ждёт повтора",
    S.DEAD: "Не получилось",
    S.CANCELLED: "Отменено",
}

# Сколько ждать, если будить некому: страховка, а не опрос.
_IDLE_WAKE = 300.0
PROGRESS_EVERY = 1.0  # с: доля шага с прежней подписью рассылается подписчикам не чаще, чем раз в секунду на задание
# Проба Krisp — раз в сутки (docs/architecture.md, «Krisp»): тестовая встреча из настройки `krisp_probe_meeting`.
KRISP_PROBE_EVERY = 24 * 3600.0
KRISP_PROBE_SETTING = "krisp_probe_meeting"
KRISP_LIMIT_SETTING = "krisp_limit_bytes"
# Место в Krisp — кэш в `queue.krisp_space`: мост открывает в Chrome окно и отвечает около 10 с, поэтому в Krisp
# ходим по плану раз в 2 часа, как к YouTube (владелец, 10.12), и вне плана — после пробы, корзины и выгрузки.
# Операция `krisp_space` без `fresh` отдаёт кэш любой давности и в Krisp не ходит.
KRISP_SPACE_KEY = "krisp_space"
KRISP_SPACE_EVERY = 2 * 60 * 60.0
# Вход в YouTube — кэш в `queue.youtube` {logged_in, reason, checked}: спрашиваем мост не чаще раза в 2 часа, а ещё
# после отказа «нет входа», после захода yt-dlp с cookies и по явной операции `youtube_login` (ADR 0006).
YOUTUBE_KEY = "youtube"
YOUTUBE_EVERY = 2 * 60 * 60.0  # плановая проверка запускает профиль youtube — реже (владелец, 10.12)
EXTRA_HOSTS_SETTING = "extra_hosts"
# Какие настройки приложение и CLI читают и меняют операциями `settings_get` и `settings_set`.
CLIENT_SETTINGS = frozenset({EXTRA_HOSTS_SETTING, KRISP_LIMIT_SETTING})
_HOST = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")
# Встречи заданий dead и cancelled остаются в Krisp на разбор столько, потом самоуборка (docs/architecture.md).
DEAD_TRASH_AFTER = 7 * 86400.0
# Не вышло убрать встречи задания в самоуборке — это задание не трогаем столько секунд, чтобы оно не держало очередь.
_TRASH_RETRY = 3600.0
# Что остаётся в папке отменённого задания, если встречи не ушли в корзину: по `krisp.json` их подберёт самоуборка.
_KEEP_FOR_TRASH = frozenset({"krisp.json", "audio.json"})
# Удачная проба снимает паузу только по кодам, которые проба и проверяет (мост, вход, форма ответа).
PROBE_CLEARS = frozenset({E.SHAPE, E.NOT_LOGGED_IN, E.NO_BRIDGE, *retry.BRIDGE_PROFILE_CODES})
# Пауза задания из-за похожей записи в реестре: ждёт решения владельца (операция `decide`).
DUPLICATE_REASON = "duplicate"
DUPLICATE_LABEL = "Похоже, уже расшифровано"
# Исполнитель ресурса и проба не умирают от сбоя (база, файлы, ошибка в коде службы): запись в журнал и пауза
# `CRASH_PAUSE`; `CRASH_LIMIT` сбоев подряд — служба выходит с кодом 1, launchd её перезапустит (ServiceBroken).
CRASH_PAUSE = 2.0
CRASH_LIMIT = 5

type Listener = Callable[[str, JSON], None]


class ServiceBroken(RuntimeError):
    """Исполнитель или проба упали `CRASH_LIMIT` раз подряд: служба останавливается, `serve` выходит с кодом 1."""


class AlreadyDone(Exception):
    """`add` с `check`: запись с этим ключом уже расшифрована, папка результата на месте. Задание не ставится;
    сокет отвечает `{"already": view}` (docs/reference/protocol.md)."""

    def __init__(self, view: JSON) -> None:
        super().__init__(f"уже расшифровано: {view.get('out_dir')}")
        self.view = view


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    base: float = retry.BASE_SECONDS
    cap: float = retry.CAP_SECONDS
    max_attempts: int = retry.MAX_ATTEMPTS


@dataclass(slots=True)
class _Run:
    """Выполняемый шаг: связь потока шага с циклом службы (реализует ports.StepContext)."""

    job_id: int
    step: State
    loop: asyncio.AbstractEventLoop
    on_progress: Callable[[int, float | None, str | None], None]
    fraction: float | None = None
    label: str | None = None
    emitted: float = float("-inf")  # когда доля шага ушла подписчикам в последний раз (time.monotonic)
    stop: threading.Event = field(default_factory=threading.Event)

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        f = None if fraction is None else min(max(fraction, 0.0), 1.0)
        self.loop.call_soon_threadsafe(self.on_progress, self.job_id, f, label)

    def cancelled(self) -> bool:
        return self.stop.is_set()


@dataclass(frozen=True, slots=True)
class _Outcome:
    next: State
    title: str | None = None
    result_dir: str | None = None
    lang: str | None = None


def _hosts_value(value: object) -> list[str]:
    """Домены владельца для `extra_hosts`: список строк вида `example.org` (без схемы, пути и пробелов)."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise MTError(E.BAD_REQUEST, 'extra_hosts — список доменов, например ["example.org"]')
    out: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str):
            raise MTError(E.BAD_REQUEST, "extra_hosts — список строк")
        host = item.strip().lower().strip(".")
        if not host:
            continue
        if not _HOST.fullmatch(host):
            raise MTError(E.BAD_REQUEST, f"«{item}» — не домен. Нужно имя сайта без http:// и без пути: example.org")
        if host not in out:
            out.append(host)
    return out


def _limit_value(value: object) -> int | None:
    """Предел места Krisp в байтах: целое больше нуля; `null` — вернуть умолчание (тариф Core)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise MTError(E.BAD_REQUEST, "krisp_limit_bytes — целое число байт больше нуля или null")
    return value


class Service:
    def __init__(  # noqa: PLR0913 — зависимости службы, все именованные после *
        self,
        store: Store,
        ports: Ports,
        paths: Paths,
        *,
        clock: Callable[[], float] = time.time,
        rand: Callable[[], float] = random.random,
        policy: RetryPolicy | None = None,
        krisp_chunk: float = chunks.KRISP_CHUNK,
    ) -> None:
        self.store = store
        self.ports = ports
        self.paths = paths
        self._clock = clock
        self._rand = rand
        self._policy = policy or RetryPolicy()
        self._krisp_chunk = krisp_chunk  # предел куска для Krisp, с; тесты ставят секунды
        self._running: dict[int, _Run] = {}
        self._delete_after: set[int] = set()
        self._trash_after: set[int] = set()  # отменено на ходу: встречи — в корзину, когда шаг остановится
        self._trash_retry_at: dict[int, float] = {}
        self._durations: dict[int, float | None] = {}  # длительность записи готовых заданий: файлы читаем один раз
        self._listeners: list[Listener] = []
        self._wake: asyncio.Event | None = None
        self._space_attempt = 0.0  # когда в последний раз ходили в Krisp за местом (удачно или нет)
        self._space_lock: asyncio.Lock | None = None
        self._space_task: asyncio.Task[None] | None = None
        self._space_redo = False
        self._yt_attempt = 0.0  # когда в последний раз ходили в мост за входом (удачно или нет)
        self._yt_checking = False  # идёт `youtube_login`
        self._yt_busy: str | None = None  # `queue.youtube.busy`: "checking" | "launching" | None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._crash_pause = CRASH_PAUSE  # тесты ставят меньше
        self._crash_limit = CRASH_LIMIT
        # Причины паузы, которые не удалось записать в базу (диск полон): действуют до перезапуска или `resume`.
        self._mem_pause: set[str] = set()
        if ports.youtube is not None:
            ports.youtube.observe(self._youtube_seen)
            ports.youtube.observe_launch(self._youtube_launching)

    # --- события ---

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def _emit(self, event: str, data: JSON) -> None:
        for listener in list(self._listeners):
            listener(event, data)

    def _job_changed(self, job: Job) -> None:
        self._emit("job.updated", self.job_view(job))
        self._emit("queue.updated", self.queue_view())
        self._notify()

    def _alert(self, level: str, code: str, title: str, body: str, job: int | None = None) -> None:
        data: JSON = {"level": level, "code": code, "title": title, "body": body}
        if job is not None:
            data["job"] = job
        self._emit("alert", data)

    # --- представления для протокола ---

    def job_view(self, job: Job) -> JSON:
        run = self._running.get(job.id)
        label = (run.label if run and run.label else None) or LABELS[job.state]
        duplicate = job.duplicate if _waits_decision(job) else None
        if duplicate is not None:
            label = DUPLICATE_LABEL
        error = {"code": job.error_code, "message": job.error_message or ""} if job.error_code else None
        return {
            "id": job.id,
            "key": job.key,
            "title": job.title,
            "url": job.url,
            "source": job.source,
            "state": str(job.state),
            "step": str(job.step),
            "step_progress": run.fraction if run else None,
            "step_label": label,
            "frames": job.frames,
            "lang": job.lang,
            "keep_media": job.keep_media,
            "attempt": job.attempt,
            "error": error,
            "now": job.now,
            "created": job.created,
            "updated": job.updated,
            "out_dir": job.result_dir or job.out,
            "duration": self._duration(job),
            "pause_reason": job.pause_reason if job.state is S.PAUSED else None,
            "duplicate": duplicate,
        }

    def _duration(self, job: Job) -> float | None:
        """Длительность записи, с: у готового задания из `audio.json`/`meta.json` его папки, иначе из `meta.json`
        результата. У остальных — `None`."""
        if job.state is not S.DONE:
            return None
        if job.id not in self._durations:
            dirs = [self.paths.job_dir(job.id)] + ([Path(job.result_dir)] if job.result_dir else [])
            self._durations[job.id] = next((sec for d in dirs if (sec := _file_duration(d))), None)
        return self._durations[job.id]

    def queue_view(self) -> JSON:
        reasons = self._pause_reasons()
        active = self.store.active()
        krisp = self.store.queue_get("krisp")
        cache = self.store.queue_get(YOUTUBE_KEY)
        youtube: JSON = dict(cast(JSON, cache)) if isinstance(cache, dict) else {"logged_in": None, "reason": None}
        if self._yt_busy is not None:
            youtube["busy"] = self._yt_busy
        return {
            "paused": bool(reasons),
            "pause_reasons": sorted(reasons),
            "running": len(self._running),
            "queued": sum(1 for j in active if j.id not in self._running),
            "krisp": krisp if isinstance(krisp, dict) else {"ok": True, "last_probe": None},
            "youtube": youtube,
            "out_dir": str(self.paths.out_root),
        }

    def status(self) -> JSON:
        return {"queue": self.queue_view(), "jobs": [self.job_view(j) for j in self.store.recent(RECENT)]}

    # --- команды клиентов (вызываются в потоке цикла) ---

    async def add(self, target: str, options: Options) -> tuple[Job, bool]:
        opts = _check_options(options)
        target = target.strip()
        if not target:
            raise MTError(E.BAD_REQUEST, "пустая ссылка")
        if jobkey.is_url(target):
            link = jobkey.parse(target, self._extra_hosts())
            new = NewJob(key=link.key, source=link.url, url=link.url, title=opts.title or link.url, options=opts)
        else:
            path = await asyncio.to_thread(_expand_path, target)
            if not path.is_absolute():
                raise MTError(E.BAD_REQUEST, f"{target} — не ссылка и не полный путь к файлу. Начните путь с / или ~")
            if not path.is_file():
                raise MTError(E.NOT_FOUND, f"нет файла {path}")
            sha = await asyncio.to_thread(_sha256, path)
            new = NewJob(key=jobkey.file_key(sha), source=str(path), url=None, title=opts.title or path.name,
                         options=opts)  # fmt: skip
        if opts.check and not opts.again:
            # Реестр — до постановки, без сети: ключ уже известен. Незаконченное задание с тем же ключом важнее
            # реестра (его вернёт store.add как есть); готовое с папкой на месте — «уже расшифровано».
            live = self.store.live(new.key)
            if live is None or live.state is S.DONE:
                view = self._already(new.key, live)
                if view is not None:
                    raise AlreadyDone(view)
        job, existing = self.store.add(new, self._iso())
        # Заново: готовое задание уходит в cancelled (результат в папке вывода остаётся), ключ свободен.
        # Незаконченное не трогаем. Переход done → cancelled — по таблице (`_apply`), запись — с ожидаемым состоянием.
        # С `check` готовое задание дошло сюда, только если его папки результата уже нет: делаем заново без флага.
        redo = opts.again or opts.check
        if existing and redo and job.state is S.DONE and (gone := self._apply(job, S.DONE, S.CANCELLED)):
            self._job_changed(gone)
            job, existing = self.store.add(new, self._iso())
        if not existing:
            self._job_changed(job)
        return job, existing

    # --- реестр «уже расшифровывали» (docs/architecture.md, «Реестр и дубли», ADR 0008) ---

    def _already(self, key: str, done: Job | None) -> JSON | None:
        """Запись с ключом `key` уже расшифрована и её папка на месте: вид для ответа `already`. Удалённая с диска
        папка повтором не считается — удалённое можно сделать заново без `again`."""
        entry = self.store.registry_get(key)
        if entry is not None and _dir_exists(entry.out_dir):
            return _already_view(entry, "key")
        if done is not None and _dir_exists(done.result_dir):  # готовое задание, а в реестре его нет
            return _already_view(self._registry_entry(done), "key")
        return None

    def _registry_entry(self, job: Job) -> RegistryEntry:
        """Строка реестра для готового задания: название и длительность — из `meta.json` (папка задания, иначе
        папка результата), дата — когда задание стало `done`."""
        dirs = [self.paths.job_dir(job.id)] + ([Path(job.result_dir)] if job.result_dir else [])
        meta: JSON = {}
        for d in dirs:
            if (d / "meta.json").is_file():
                with contextlib.suppress(OSError, ValueError, MTError):
                    meta = _read_json(d / "meta.json")
                    break
        platform = meta.get("title")
        # Название площадки — для сверки (то же у зеркала и перезалива); своё название владельца — для показа.
        match_title = platform if isinstance(platform, str) and platform and platform != job.source else job.title
        return RegistryEntry(
            key=job.key,
            title=job.title,
            norm_title=registry.norm_title(match_title),
            duration=self._duration(job) or _num(meta.get("duration")),
            done_at=job.updated,
            out_dir=job.result_dir,
            source_url=job.url,
            lang=job.lang,
        )

    def _record_done(self, job_id: int) -> None:
        """Задание дошло до `done`: строка реестра заменяет прежнюю с тем же ключом (новая папка, новая дата)."""
        job = self.store.get(job_id)
        if job is not None and job.state is S.DONE:
            self.store.registry_put(self._registry_entry(job), replace=True)

    async def sync_registry(self) -> int:
        """Заполнение реестра задним числом, при старте службы: готовые задания базы, затем папки результатов
        (`<out_root>/*/meta.json`). Прежние строки не меняются, повтор ничего не добавляет. Ключ папки — из блока
        `source` (`<kind>:<id>`); без него (результаты до 09.12.2026) — `legacy:<имя папки>`: такая строка
        участвует только в сверке по названию. Возвращает, сколько строк добавлено. Файлы читаются в потоке
        (папок результатов бывают сотни), база — в цикле: соединение SQLite живёт в его потоке."""
        done = self.store.in_states((S.DONE,))
        entries = await asyncio.to_thread(lambda: [self._registry_entry(job) for job in done])
        added = sum(self.store.registry_put(e, replace=False) for e in entries)
        known = self.store.registry_out_dirs()
        for entry in await asyncio.to_thread(_folder_entries, self.paths.out_root, known):
            added += self.store.registry_put(entry, replace=False)
        return added

    def _similar(self, job: Job) -> JSON | None:
        """После сведений: запись с тем же названием и длительностью, но другим ключом уже расшифрована, и её папка
        на месте — вид первой из них (`match: "title"`, `count` — сколько всего). Иначе None."""
        try:
            meta = _read_json(self.paths.job_dir(job.id) / "meta.json")
        except OSError, ValueError, MTError:
            return None
        title = meta.get("title")
        if not isinstance(title, str) or not title or title == job.source:
            return None  # названия нет: площадка не отдала, у ссылки вместо него адрес
        norm = registry.norm_title(title)
        if not registry.comparable(norm):
            return None
        seconds = _num(meta.get("duration"))
        found = [
            e
            for e in self.store.registry_by_title(norm)
            if e.key != job.key and registry.same_length(e.duration, seconds) and _dir_exists(e.out_dir)
        ]
        if not found:
            return None
        return {**_already_view(found[0], "title"), "count": len(found)}

    async def decide(self, job_id: int, action: str) -> None:
        """Операция `decide`: решение по заданию, которое ждёт из-за похожей записи. `continue` — дальше с того же
        шага (в реестре сверки больше нет), `cancel` — отмена с удалением рабочих файлов."""
        job = self._job(job_id)
        if not _waits_decision(job):
            raise MTError(E.BAD_REQUEST, f"задание {job_id} не ждёт решения о повторе")
        if action == "continue":
            self._job_changed(self._move(job, job.step, pause_reason=None, duplicate=None))
        elif action == "cancel":
            await self.cancel(job_id, delete_files=True)
        else:
            raise MTError(E.BAD_REQUEST, "action — continue или cancel")

    def pause(self, job_id: int | None, reason: str | None = None) -> None:
        """Пауза очереди с причиной (без причины — user) или задания (у задания причин нет)."""
        if job_id is None:
            reason = reason or "user"
            if reason not in CLIENT_PAUSE_REASONS:
                raise MTError(E.BAD_REQUEST, f"причина паузы — одна из {sorted(CLIENT_PAUSE_REASONS)}")
            self._set_pause(add={reason})
            return
        job = self._job(job_id)
        if job.state is S.PAUSED:
            return
        if job.state not in WORKING and job.state is not S.FAILED:
            raise MTError(E.BAD_REQUEST, f"задание в состоянии {job.state}: пауза невозможна")
        updated = self._move(job, S.PAUSED, pause_reason="user")
        run = self._running.get(job_id)
        if run:
            run.stop.set()
        self._job_changed(updated)

    def resume(self, job_id: int | None, reason: str | None = None) -> None:
        """Снять паузу: с причиной — только её, без причины — все (протокол, «Уточнения для клиентов»)."""
        if job_id is None:
            self._set_pause(remove={reason} if reason else self._pause_reasons())
            return
        job = self._job(job_id)
        if job.state is not S.PAUSED:
            raise MTError(E.BAD_REQUEST, f"задание в состоянии {job.state}, а не на паузе")
        self._job_changed(self._move(job, job.step, pause_reason=None, duplicate=None))

    async def cancel(self, job_id: int, delete_files: bool) -> None:
        job = self._job(job_id)
        if job.state is S.DONE:
            raise MTError(E.BAD_REQUEST, "готовое задание не отменить")
        if job.state is not S.CANCELLED:
            updated = self._move(job, S.CANCELLED)
            run = self._running.get(job_id)
            if run:
                run.stop.set()
            self._job_changed(updated)
        # Встречи отменённого задания — в корзину (страж качества не нужен: задание выбросил владелец), и до
        # удаления папки: `krisp.json` лежит в ней.
        if job_id in self._running:
            self._trash_after.add(job_id)  # шаг ещё пишет в папку и может загрузить встречу — позже, когда он вернётся
            if delete_files:
                self._delete_after.add(job_id)
        else:
            await self._after_cancel(job_id, delete_files)

    async def _after_cancel(self, job_id: int, delete_files: bool) -> None:
        err = await asyncio.to_thread(self._trash_meetings, job_id)
        self._space_changed()
        if err is not None:
            self._alert("warning", err.code, "Встречи отменённого задания остались в Krisp",
                        f"{err.message}. Уберу их сам через {int(DEAD_TRASH_AFTER // 86400)} дн.", job_id)  # fmt: skip
        if delete_files:
            await asyncio.to_thread(self._delete_job_dir, job_id)

    def _delete_job_dir(self, job_id: int) -> None:
        d = self.paths.job_dir(job_id)
        if _untrashed(d):
            # Встречи не убраны: оставляем `krisp.json` (и план кусков) для самоуборки, остальное — прочь.
            for p in d.iterdir():
                if p.name in _KEEP_FOR_TRASH:
                    continue
                shutil.rmtree(p, True) if p.is_dir() else p.unlink(missing_ok=True)
        else:
            shutil.rmtree(d, True)

    def _trash_meetings(self, job_id: int) -> MTError | None:
        """Неубранные встречи задания — в корзину, без стража качества. Отметка `trashed` — по одной встрече.
        Ошибка одной встречи не мешает остальным; возвращается первая (или None). Вызывать в потоке."""
        d = self.paths.job_dir(job_id)
        first: MTError | None = None
        if not (d / "krisp.json").is_file():
            return None
        meetings = _meetings(d)
        pieces = _pieces(d)
        for i, m in enumerate(meetings):
            if m.get("trashed"):
                continue
            ctx = _PieceCtx(_NoRun(), i, len(meetings), S.CLEANING)
            try:
                self.ports.cleaner.trash(str(m["meeting_id"]), _piece_seconds(d, pieces, int(m["n"])), ctx)
            except MTError as err:
                first = first or err
                continue
            except Exception as exc:  # ошибка адаптера без кода — временная: встреча остаётся, подберёт самоуборка
                first = first or MTError(E.INTERNAL, repr(exc)[:300])
                continue
            m["trashed"] = True
            _write_meetings(d, len(pieces), meetings)
        return first

    async def trash_stale(self) -> int | None:
        """Самоуборка: у dead и cancelled старше `DEAD_TRASH_AFTER` неубранные встречи — в корзину. Одно задание за
        вызов; номер обработанного (или None). Ошибка корзины не валит службу: alert и новая попытка через час."""
        now = self._clock()
        for job in self.store.in_states((S.DEAD, S.CANCELLED)):
            if now - _ts(job.updated) < DEAD_TRASH_AFTER or self._trash_retry_at.get(job.id, 0.0) > now:
                continue
            d = self.paths.job_dir(job.id)
            if not _untrashed(d):
                continue
            err = await asyncio.to_thread(self._trash_meetings, job.id)
            self._space_changed()
            if err is None:
                self._trash_retry_at.pop(job.id, None)
                if job.state is S.CANCELLED and {p.name for p in d.iterdir()} <= _KEEP_FOR_TRASH:
                    await asyncio.to_thread(shutil.rmtree, d, True)  # остаток отмены с удалением файлов
            else:
                self._trash_retry_at[job.id] = now + _TRASH_RETRY
                self._alert("warning", err.code, "Не убрал встречи старого задания из Krisp", err.message, job.id)
            return job.id
        return None

    async def forget(self, job_id: int) -> None:
        """Убирает завершённое задание (done, cancelled, dead) из списка и базы. Папка результата остаётся.
        Рабочая папка задания (`jobs/<id>`) уходит, если в ней нет неубранных встреч Krisp; с ними — отказ.
        Папку удаляет поток: в ней бывают гигабайты кадров, цикл службы ждать не должен."""
        job = self._job(job_id)
        if job.state not in (S.DONE, S.CANCELLED, S.DEAD) or job_id in self._running:
            raise MTError(
                E.BAD_REQUEST, f"убрать можно готовое, отменённое или неудавшееся задание, а это в {job.state}"
            )
        d = self.paths.job_dir(job_id)
        if _untrashed(d):
            raise MTError(E.BAD_REQUEST, "сначала уборка: встречи этого задания ещё лежат в Krisp")
        if not self.store.delete(job_id, job.state):
            raise MTError(E.INTERNAL, f"задание {job_id} изменилось одновременно с запросом, повторите")
        self._durations.pop(job_id, None)
        self._trash_retry_at.pop(job_id, None)
        await asyncio.to_thread(shutil.rmtree, d, True)
        self._emit("job.removed", {"id": job_id})
        self._emit("queue.updated", self.queue_view())

    def retry(self, job_id: int) -> None:
        job = self._job(job_id)
        if job.state not in (S.FAILED, S.DEAD):
            raise MTError(E.BAD_REQUEST, f"повторить можно failed или dead, а задание в {job.state}")
        self._job_changed(self._move(job, job.step, attempt=0, next_try_at=None, error_code=None, error_message=None))

    def open_path(self, job_id: int, what: str) -> str:
        job = self._job(job_id)
        folder = Path(job.result_dir) if job.result_dir else self.paths.job_dir(job_id)
        if what == "folder":
            path = folder
        elif what == "transcript":
            path = folder / "transcript.md"
        else:
            raise MTError(E.BAD_REQUEST, "what — transcript или folder")
        if not path.exists():
            raise MTError(E.NOT_FOUND, f"нет {path}")
        return str(path)

    def speakers(self, job_id: int, names: dict[str, str]) -> JSON:
        """Операция `speakers`: имена спикеров в `words.json` задания (папка задания и папка результата) и
        `transcript.md` заново. Ключ — как в подписи (`2`, у записи из кусков `1:2`); неизвестный — `BAD_REQUEST`
        со списком ключей, пустое имя — снова подпись по умолчанию. Без `names` ничего не пишет. Ответ — ключ →
        подпись по всем спикерам записи (`core/transcript.py`, «спикеры»)."""
        job = self._job(job_id)
        paths = [self.paths.job_dir(job_id) / "words.json"]
        if job.result_dir:
            paths.append(Path(job.result_dir) / "words.json")
        found = [p for p in paths if p.is_file()]
        if not found:
            raise MTError(E.NOT_FOUND, "слов ещё нет")
        lang = self._label_lang(job, found)
        labels: dict[str, str] = {}
        for i, p in enumerate(found):
            data = _read_json(p)
            if names:
                data = transcript.rename(data, names, lang)  # неизвестный ключ — ошибка до первой записи
                _write_json(p, data)
                if (p.parent / "transcript.md").is_file():
                    _write_text(p.parent / "transcript.md", transcript.markdown(data, lang))  # подписи с новыми именами
            if i == len(found) - 1:
                labels = transcript.speaker_labels(data, lang)
        if names:
            self._job_changed(job)
        return {"speakers": cast(JSON, labels)}

    def _label_lang(self, job: Job, words_files: list[Path]) -> str:
        """Язык подписей спикеров: язык задания (база, `meta.json` рядом с `words.json`)."""
        for p in words_files:
            meta = p.parent / "meta.json"
            if meta.is_file():
                return _job_lang(job, _read_json(meta))
        return _job_lang(job, {})

    # --- Krisp вне заданий ---

    def _space_cache(self) -> JSON | None:
        raw = self.store.queue_get(KRISP_SPACE_KEY)
        if not isinstance(raw, dict) or not isinstance(cast(JSON, raw).get("used_bytes"), int):
            return None
        out = dict(cast(JSON, raw))
        out.pop("limit_bytes", None)
        out["limit_bytes"] = self._krisp_limit()  # предел могли поменять после замера
        return out

    def _space_store(self, space: JSON) -> JSON:
        cached: JSON = {**space, "checked": self._iso()}
        self.store.queue_set(KRISP_SPACE_KEY, cached)
        return cached

    async def krisp_space(self, fresh: bool = False) -> JSON:
        """Операция `krisp_space`: занятое место в Krisp — из кэша любой давности (`checked` — когда замерено;
        план обновления — раз в `KRISP_SPACE_EVERY` и после своих загрузок и корзины). Идёт в Krisp сама, только
        если кэша нет (один замер на всех, кто спросил одновременно) или просят `fresh`: мост открывает окно в
        Chrome и отвечает около 10 с."""
        if self.ports.krisp is None:
            raise MTError(E.UNSUPPORTED, "место в Krisp: адаптер не подключён")
        cache = None if fresh else self._space_cache()
        if cache is not None:
            return cache
        return await self._space_refresh(only_missing=not fresh)

    async def _space_refresh(self, *, only_missing: bool = False) -> JSON:
        """Замер места в Krisp (в потоке) и запись кэша; ошибку отдаём вызывающему, старый кэш не трогаем.
        `only_missing` — замер, только если кэш так и не появился, пока ждали чужой замер."""
        ops = self.ports.krisp
        if ops is None:
            raise MTError(E.UNSUPPORTED, "место в Krisp: адаптер не подключён")
        if self._space_lock is None:
            self._space_lock = asyncio.Lock()
        async with self._space_lock:
            if only_missing and (cache := self._space_cache()) is not None:
                return cache
            self._space_attempt = self._clock()
            limit = self._krisp_limit()
            space = await asyncio.to_thread(ops.space, limit)
            cached = self._space_store(space)
        self._emit("queue.updated", self.queue_view())
        return self._space_cache() or cached

    def _space_due(self) -> float:
        """Сколько секунд до планового замера (0 — пора): кэш старше `KRISP_SPACE_EVERY` или его нет."""
        cache = self.store.queue_get(KRISP_SPACE_KEY)
        raw = cast(JSON, cache).get("checked") if isinstance(cache, dict) else None
        last = max(self._space_attempt, _ts(raw) if isinstance(raw, str) else 0.0)
        return max(0.0, last + KRISP_SPACE_EVERY - self._clock())

    def _space_changed(self) -> None:
        """В Krisp что-то загрузили или убрали: замер вне очереди, в фоне, без наложения друг на друга."""
        if self.ports.krisp is None:
            return
        if self._space_task is not None and not self._space_task.done():
            self._space_redo = True
            return
        self._space_task = asyncio.get_running_loop().create_task(self._space_background())

    async def _space_background(self) -> None:
        while True:
            self._space_redo = False
            with contextlib.suppress(Exception):  # не вышло — остаётся прежний кэш, следующий замер по расписанию
                await self._space_refresh()
            if not self._space_redo:
                return

    async def krisp_probe(self) -> JSON:
        """Ежедневная проба: `krisp.tree` тестовой встречи (настройка `krisp_probe_meeting`). Системная ошибка
        (`SHAPE`, `NOT_LOGGED_IN`, `NO_BRIDGE`) — пауза очереди и `alert`; удачная проба снимает паузу по этим
        кодам. Заодно место: свободно меньше 15 % — предупреждение. Сеть — в потоке, состояние — в цикле."""
        ops = self.ports.krisp
        meeting = self.store.setting(KRISP_PROBE_SETTING)
        if ops is None or not isinstance(meeting, str) or not meeting:
            state: JSON = {"ok": True, "last_probe": None, "skipped": "нет адаптера или тестовой встречи"}
            self.store.queue_set("krisp", state)
            return state
        limit = self._krisp_limit()

        def check() -> tuple[MTError | None, JSON | MTError | None]:
            try:
                ops.probe(meeting)
            except MTError as err:
                return err, None
            try:
                return None, ops.space(limit)
            except MTError as err:
                return None, err

        try:
            err, space = await asyncio.to_thread(check)
        except Exception as exc:  # ошибка адаптера без кода: временная, следующая проба через сутки
            err, space = MTError(E.INTERNAL, repr(exc)[:300]), None
        now = self._iso()
        if err is not None:
            state = {"ok": False, "last_probe": now, "meeting": meeting,
                     "error": {"code": err.code, "message": err.message}}  # fmt: skip
            self.store.queue_set("krisp", state)
            if err.code in retry.SYSTEM_CODES:
                self._set_pause(add={err.code})
                self._alert("critical", err.code, "Расшифровка на паузе: проба Krisp", err.message)
            else:
                self._alert("warning", err.code, "Проба Krisp не прошла", err.message)
                self._emit("queue.updated", self.queue_view())
            return state
        state = {"ok": True, "last_probe": now, "meeting": meeting}
        if isinstance(space, MTError):
            state["space_error"] = {"code": space.code, "message": space.message}
        elif space is not None:
            state["space"] = space
            self._space_store(space)
            self._space_attempt = self._clock()
            if krisp_space.low_free(space):
                self._alert("warning", E.KRISP_NO_SPACE, "В Krisp мало места", _space_text(space))
        self.store.queue_set("krisp", state)
        self._set_pause(remove=set(PROBE_CLEARS) & self._pause_reasons())
        return state

    # --- вход в YouTube ---

    def _youtube_store(self, logged_in: bool | None, reason: str | None) -> JSON:
        """Кэш входа в базу и `queue.updated`; зовётся только в потоке цикла."""
        state: JSON = {"logged_in": logged_in, "reason": reason, "checked": self._iso()}
        self._yt_attempt = self._clock()
        self.store.queue_set(YOUTUBE_KEY, state)
        self._emit("queue.updated", self.queue_view())
        return state

    def _youtube_seen(self, logged_in: bool) -> None:
        """Ответ моста о входе при заходе yt-dlp с cookies (поток шага): кэш обновляется в цикле."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._youtube_store, logged_in, None if logged_in else retry.YOUTUBE_NO_LOGIN)

    def _youtube_busy(self, busy: str | None) -> None:
        """Ход проверки входа для меню (`queue.youtube.busy`) и `queue.updated`; только в потоке цикла."""
        if busy != self._yt_busy:
            self._yt_busy = busy
            self._emit("queue.updated", self.queue_view())

    def _youtube_launching(self, launching: bool) -> None:
        """Служба открывает профиль youtube (`profile_wake`, поток проверки или шага): «Открываю профиль…» в меню."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        def apply() -> None:
            self._youtube_busy("launching" if launching else ("checking" if self._yt_checking else None))

        loop.call_soon_threadsafe(apply)

    async def youtube_login(self) -> JSON:
        """Операция `youtube_login`: `youtube.login` моста сразу, кэш входа обновляется. Ответ
        `{"logged_in": bool | null, "reason": str | null}`: сбой моста — `null` и понятная причина, не ошибка.
        Профиль youtube не запущен — адаптер сам открывает его (`profile_wake`); пока идёт проверка, в
        `queue.youtube.busy` — "checking", пока открывается профиль — "launching"."""
        ops = self.ports.youtube
        if ops is None:
            raise MTError(E.UNSUPPORTED, "вход в YouTube: адаптер не подключён")
        self._loop = asyncio.get_running_loop()
        self._yt_checking = True
        self._youtube_busy("checking")
        try:
            res = await asyncio.to_thread(ops.login)
        except MTError as err:
            if err.code == E.UNSUPPORTED:
                self._yt_checking = False
                self._youtube_busy(None)
                raise
            # своя причина запуска профиля (не открылся, недавно открывали) — как есть, остальное — по коду моста
            reason = err.message if isinstance(err, ProfileLaunchError) else retry.youtube_reason(err.code)
            logged_in: bool | None = None
        except Exception:  # сбой адаптера — тоже итог в строке меню, а не молчание
            reason = retry.youtube_reason(E.INTERNAL)
            logged_in = None
        else:
            logged_in = res.get("logged_in") is True
            reason = None if logged_in else retry.YOUTUBE_NO_LOGIN
        self._yt_checking = False
        self._yt_busy = None  # `queue.updated` уйдёт из `_youtube_store`
        state = self._youtube_store(logged_in, reason)
        return {"logged_in": state["logged_in"], "reason": state["reason"]}

    def _youtube_due(self) -> float:
        """Сколько секунд до планового запроса к мосту (0 — пора): кэша нет или он старше получаса."""
        cache = self.store.queue_get(YOUTUBE_KEY)
        raw = cast(JSON, cache).get("checked") if isinstance(cache, dict) else None
        last = max(self._yt_attempt, _ts(raw) if isinstance(raw, str) else 0.0)
        return max(0.0, last + YOUTUBE_EVERY - self._clock())

    def settings_get(self) -> JSON:
        """Операция `settings_get`: настройки из белого списка. `krisp_limit_bytes` — действующий предел
        (по умолчанию тариф Core), `extra_hosts` — список доменов."""
        return {
            EXTRA_HOSTS_SETTING: self._extra_hosts(),
            KRISP_LIMIT_SETTING: self._krisp_limit(),
            "krisp_limit_default_bytes": krisp_space.CORE_LIMIT_BYTES,
        }

    async def settings_set(self, key: str, value: object) -> JSON:
        """Операция `settings_set`: настройка из белого списка, значение проверяется по типу ключа (`null` — вернуть
        умолчание). Смена предела места сразу уходит в `queue.updated`."""
        if key not in CLIENT_SETTINGS:
            raise MTError(E.BAD_REQUEST, f"настройка {key} не меняется через settings_set")
        if key == EXTRA_HOSTS_SETTING:
            self.store.set_setting(key, _hosts_value(value) or None)
        elif key == KRISP_LIMIT_SETTING:
            self.store.set_setting(key, _limit_value(value))
            self._emit("queue.updated", self.queue_view())
        return {}

    def _extra_hosts(self) -> list[str]:
        raw = self.store.setting(EXTRA_HOSTS_SETTING)
        return [str(h) for h in cast(list[object], raw)] if isinstance(raw, list) else []

    async def krisp_probe_now(self, meeting: str | None) -> JSON:
        """Операция `krisp_probe`: задать тестовую встречу (`meeting`, 32 hex; пустая строка — убрать) и сразу
        провести пробу. Итог — `queue.krisp`."""
        if meeting is not None:
            meeting = meeting.strip().lower()
            if meeting and not krisp_tree.MEETING_ID.fullmatch(meeting):
                raise MTError(E.BAD_REQUEST, "id тестовой встречи Krisp — 32 шестнадцатеричных знака")
            self.store.set_setting(KRISP_PROBE_SETTING, meeting or None)
        state = await self.krisp_probe()
        self._emit("queue.updated", self.queue_view())
        return state

    def _krisp_limit(self) -> int:
        raw = self.store.setting(KRISP_LIMIT_SETTING)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
        return krisp_space.CORE_LIMIT_BYTES

    def _probe_due(self) -> float:
        """Сколько секунд до следующей пробы (0 — пора)."""
        raw = self.store.queue_get("krisp")
        last = cast(JSON, raw).get("last_probe") if isinstance(raw, dict) else None
        if not isinstance(last, str):
            return 0.0
        return max(0.0, _ts(last) + KRISP_PROBE_EVERY - self._clock())

    async def _prober(self) -> None:
        """Проба раз в сутки и самоуборка встреч старых заданий, пока служба работает (без адаптера — только уборка)."""
        self._loop = asyncio.get_running_loop()
        await self._guarded("проба", self._probe_once)

    async def _probe_once(self) -> None:
        """Один проход пробы вместе с ожиданием следующего."""
        try:
            await self.trash_stale()  # самоуборка dead и cancelled: одно задание за проход (раз в `_IDLE_WAKE` и реже)
        except Exception:  # уборка не держит пробу: следующая попытка — в следующий проход
            _log_crash("самоуборка встреч")
        if self.ports.youtube is not None and self._youtube_due() <= 0:
            with contextlib.suppress(Exception):  # `youtube_login` сам превращает сбой моста в `null` и причину
                await self.youtube_login()
        if self.ports.krisp is None:
            await asyncio.sleep(_IDLE_WAKE)
            return
        if self._space_due() <= 0:
            with contextlib.suppress(Exception):  # мост недоступен — кэш остаётся, следующая попытка по плану
                await self._space_refresh()
        wait = self._probe_due()
        if wait > 0:
            await asyncio.sleep(min(wait, _IDLE_WAKE))
            return
        state = await self.krisp_probe()
        if state.get("last_probe") is None:
            # Тестовой встречи нет: проба пропущена, `last_probe` пуст и «пора» осталось бы навсегда — без этой
            # паузы цикл крутился бы вхолостую. Задали встречу (`krisp_probe`) — проба идёт сразу там.
            await asyncio.sleep(_IDLE_WAKE)

    async def _guarded(self, name: str, once: Callable[[], Awaitable[None]]) -> None:
        """Бесконечный цикл `once`, который не умирает от сбоя: журнал, для «диск полон» — пауза очереди, затем
        пауза `_crash_pause`. Удачный проход обнуляет счёт; `_crash_limit` сбоев подряд — `ServiceBroken`."""
        fails = 0
        while True:
            try:
                await once()
            except Exception as exc:
                fails += 1
                _log_crash(f"{name}: сбой {fails} из {self._crash_limit} подряд")
                if _disk_full(exc):
                    self._pause_for(MTError(E.DISK_FULL, _short(exc)))
                if fails >= self._crash_limit:
                    raise ServiceBroken(f"{name}: {fails} сбоев подряд, последний — {_short(exc)}") from exc
                await asyncio.sleep(self._crash_pause)
            else:
                fails = 0

    # --- планировщик ---

    def recover(self) -> None:
        """После падения: незаконченные временные файлы шагов — в мусор; сами шаги начнутся заново."""
        for job in self.store.active():
            d = self.paths.job_dir(job.id)
            if not d.is_dir():
                continue
            for p in d.glob("*.part"):
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink(missing_ok=True)

    async def run(self, stop: asyncio.Event) -> None:
        """Рабочий режим: по исполнителю на ресурс, пока не придёт `stop`. Исполнитель или проба сдались
        (`ServiceBroken`) — остальные останавливаются, исключение уходит наружу: `serve` выходит с кодом 1."""
        self.recover()
        try:
            await self.sync_registry()
        except Exception:  # реестр не держит службу: без заполнения задним числом сверяются новые записи
            traceback.print_exc()
        # Один исполнитель на ресурс — это и есть «одно тяжёлое действие за раз» на каждом ресурсе.
        workers = [asyncio.create_task(self._worker(r)) for r in RESOURCES]
        workers.append(asyncio.create_task(self._prober()))
        stopped = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait([stopped, *workers], return_when=asyncio.FIRST_COMPLETED)
        finally:
            for run in self._running.values():
                run.stop.set()
            for t in (stopped, *workers):
                t.cancel()
            await asyncio.gather(stopped, *workers, return_exceptions=True)
        for w in workers:
            if not w.cancelled() and (exc := w.exception()) is not None:
                raise exc

    async def drain(self, max_steps: int | None = None) -> int:
        """Шаги по одному, пока есть что делать (или `max_steps`); для тестов и разового прогона."""
        self.recover()
        done = 0
        while max_steps is None or done < max_steps:
            picked = self._pick(None)
            if picked is None:
                wait = self._retry_wait()
                if wait is None:
                    return done
                await asyncio.sleep(wait)
                continue
            await self._execute(*picked)
            done += 1
        return done

    async def _worker(self, resource: str) -> None:
        await self._guarded(f"исполнитель {resource}", lambda: self._work_once(resource))

    async def _work_once(self, resource: str) -> None:
        """Один шаг ресурса или ожидание работы."""
        wake = self._wake_event()
        picked = self._pick(resource)
        if picked is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), self._retry_wait() or _IDLE_WAKE)
            return
        await self._execute(*picked)

    def _wake_event(self) -> asyncio.Event:
        if self._wake is None:
            self._wake = asyncio.Event()
        return self._wake

    def _notify(self) -> None:
        old, self._wake = self._wake, asyncio.Event() if self._wake is not None else None
        if old is not None:
            old.set()

    def _retry_wait(self) -> float | None:
        """Через сколько секунд созреет ближайший повтор (None — повторов не ждём)."""
        if self._pause_reasons():
            return None
        now = self._clock()
        times = [_ts(j.next_try_at) for j in self.store.active() if j.state is S.FAILED and j.next_try_at]
        return max(min(times) - now, 0.01) if times else None

    def _pick(self, resource: str | None) -> tuple[Job, State] | None:
        """Следующее задание для ресурса и сразу отметка «выполняется» (без await между ними — без гонок)."""
        if self._pause_reasons():
            return None
        now = self._clock()
        for job in self.store.active():  # срочные (now) первыми, затем по порядку добавления
            if job.id in self._running:
                continue
            if job.state is S.FAILED:
                if job.next_try_at and _ts(job.next_try_at) > now:
                    continue
                step = job.step
            elif job.state is S.QUEUED:
                step = S.PROBING
            else:
                step = job.state
            res = RESOURCE[step]
            if resource is not None and res != resource:
                continue
            started = self._move(job, step, next_try_at=None) if job.state is not step else job
            self._loop = asyncio.get_running_loop()  # из потоков шагов кэш входа в YouTube пишется через него
            self._running[job.id] = _Run(job.id, step, self._loop, self._on_progress)
            self._job_changed(started)
            return started, step
        return None

    def _on_progress(self, job_id: int, fraction: float | None, label: str | None) -> None:
        run = self._running.get(job_id)
        if run is None:
            return
        run.fraction = fraction
        fresh = bool(label) and label != run.label  # новая подпись — сразу
        if label:
            run.label = label
        now = time.monotonic()
        if not fresh and now - run.emitted < PROGRESS_EVERY:
            return
        run.emitted = now
        job = self.store.get(job_id)
        if job:
            self._emit("job.updated", self.job_view(job))

    async def _execute(self, job: Job, step: State) -> None:
        run = self._running[job.id]
        started = self._iso()
        try:
            outcome = await asyncio.to_thread(self._run_step, job, step, run)
        except Exception as exc:
            if run.stop.is_set():
                # Шаг остановлен паузой или отменой (`StepInterrupted` или своя ошибка адаптера, как у ffmpeg кадров):
                # ни попытки, ни перехода. После pause → resume задание снова в этом шаге, и CAS по шагу прошёл бы —
                # попытка засчитала бы прерванный шаг. `StepInterrupted` без паузы — сбой адаптера, ниже как INTERNAL.
                pass
            elif isinstance(exc, MTError):
                self._fail(job, step, started, exc, None)
            else:
                code = E.DISK_FULL if _disk_full(exc) else E.INTERNAL
                text = str(exc) if isinstance(exc, OSError) or code == E.DISK_FULL else repr(exc)
                self._fail(job, step, started, MTError(code, text), traceback.format_exc())
        else:
            self._succeed(job, step, started, outcome)
        finally:
            self._running.pop(job.id, None)
            if step in (S.UPLOADING, S.CLEANING):
                self._space_changed()  # встречу загрузили или убрали в корзину — место в Krisp изменилось
            if job.id in self._trash_after:
                self._trash_after.discard(job.id)
                delete = job.id in self._delete_after
                self._delete_after.discard(job.id)
                await self._after_cancel(job.id, delete)
            current = self.store.get(job.id)
            if current:
                self._job_changed(current)

    def _succeed(self, job: Job, step: State, started: str, outcome: _Outcome) -> None:
        fields: dict[str, object] = {"attempt": 0, "error_code": None, "error_message": None}
        if outcome.title:
            fields["title"] = outcome.title
        if outcome.result_dir:
            fields["result_dir"] = outcome.result_dir
        if outcome.lang and outcome.lang != job.lang:
            fields["lang"] = outcome.lang
        similar = self._similar(job) if step is S.PROBING and job.check_registry else None
        if similar is not None:
            # Похоже на уже расшифрованное: ждём решения владельца, шаг — следующий после сведений.
            fields.update(pause_reason=DUPLICATE_REASON, duplicate=similar)
            if self._apply(job, step, S.PAUSED, **fields, step=outcome.next):
                self._attempt(job, step, started, None)
                more = f" (и ещё {similar['count'] - 1})" if similar["count"] > 1 else ""
                body = f"{similar['title']}, {_day(str(similar['done_at']))}{more}"
                self._alert("warning", E.DUPLICATE, "Похоже, уже расшифровано", body, job.id)
            return
        # Паузу или отмену во время шага не перетираем: файл шага остался, шаг при возврате пропустится.
        done = self._apply(job, step, outcome.next, **fields, step=outcome.next)
        if done is None:
            return
        self._attempt(job, step, started, None)
        if done.state is S.DONE:
            self._record_done(job.id)

    def _fail(self, job: Job, step: State, started: str, err: MTError, output: str | None) -> None:
        """Ошибка шага. Попытка пишется только после удачной записи перехода: задание, которое за время шага
        поставили на паузу или отменили, попытку не получает."""
        attempt = job.attempt + 1
        kind = retry.classify(err.code)
        common: dict[str, object] = {"error_code": err.code, "error_message": err.message}
        if kind is retry.Kind.SYSTEM:
            # Шаг не засчитан: после снятия паузы задание продолжит этот же шаг.
            if self._apply(job, step, None, **common):
                self._attempt(job, step, started, err, output, attempt=attempt)
                self._pause_for(err, job.id)
            return
        if kind is retry.Kind.PERMANENT or retry.exhausted(attempt, self._policy.max_attempts):
            if self._apply(job, step, S.DEAD, **common, attempt=attempt):
                self._attempt(job, step, started, err, output, attempt=attempt)
                self._alert("warning", err.code, "Не получилось", f"{job.title}: {err.message}", job.id)
            return
        wait = retry.delay(attempt, self._rand, base=self._policy.base, cap=self._policy.cap)
        nxt = self._iso(self._clock() + wait)
        if self._apply(job, step, S.FAILED, **common, attempt=attempt, next_try_at=nxt):
            self._attempt(job, step, started, err, output, attempt=attempt)

    def _attempt(  # noqa: PLR0913 — поля строки попытки, номер — только по имени
        self, job: Job, step: State, started: str, err: MTError | None, output: str | None = None, *,
        attempt: int | None = None,
    ) -> None:  # fmt: skip
        """Строка попытки шага: удача (`err` None) или ошибка с выводом."""
        n = job.attempt + 1 if attempt is None else attempt
        code, message = (err.code, err.message) if err is not None else (None, None)
        self.store.add_attempt(Attempt(job.id, step, n, started, self._iso(), err is None, code, message, output))

    def _pause_for(self, err: MTError, job_id: int | None = None) -> None:
        """Системная ошибка: вся очередь на паузе с причиной — кодом ошибки — и `alert critical`."""
        self._set_pause(add={err.code})
        self._alert("critical", err.code, "Расшифровка на паузе", err.message, job_id)

    # --- шаги (в потоке) ---

    def _run_step(self, job: Job, step: State, run: _Run) -> _Outcome:
        d = self.paths.job_dir(job.id)
        d.mkdir(parents=True, exist_ok=True)
        steps: dict[State, Callable[[Job, Path, _Run], _Outcome | None]] = {
            S.PROBING: self._probing,
            S.SUBTITLES: self._subtitles,
            S.FETCHING: self._fetching,
            S.AUDIO: self._audio,
            S.FRAMES: self._frames,
            S.UPLOADING: self._uploading,
            S.TRANSCRIBING: self._transcribing,
            S.WORDS: self._words,
            S.VERIFYING: self._verifying,
            S.CLEANING: self._cleaning,
        }
        extra = steps[step](job, d, run)
        meta = _read_json(d / "meta.json") if (d / "meta.json").is_file() else {}
        words = d / "words.json"
        subs_found = words.is_file() and _read_json(words).get("engine") == "subtitles"
        frames_on = job.frames != "none" and bool(meta.get("has_video", True))
        nxt = next_state(
            step, subs_mode=job.subs, subs_found=subs_found, frames_on=frames_on, keep_media=job.keep_media
        )
        if extra is None:
            return _Outcome(nxt)
        return replace(extra, next=nxt)

    # Каждый шаг: есть файл-результат — ничего не делает; иначе порт пишет во временный путь, служба переименовывает.
    # Возвращает _Outcome только ради названия, языка или папки результата (поле next там не используется).

    def _probing(self, job: Job, d: Path, run: _Run) -> _Outcome:
        meta = d / "meta.json"
        if not meta.is_file():
            info = self.ports.fetcher.probe(job.source, run)
            # Язык расшифровки — здесь, один на задание (core/language.py): `language` — как сказала площадка,
            # `lang` — что уйдёт в Krisp. База узнаёт его из итога шага (пишет цикл службы, а не поток шага).
            lang = language.choose(job.lang, info.language)
            _write_json(meta, {"title": info.title, "duration": info.duration, "has_video": info.has_video,
                               "language": info.language, "lang": lang,
                               "upload_date": info.upload_date, "channel": info.channel})  # fmt: skip
        data = _read_json(meta)
        lang = _job_lang(job, data)
        if job.title != job.source:
            return _Outcome(S.PROBING, lang=lang)  # название дал владелец или это имя файла
        title = str(data.get("title") or "")
        return _Outcome(S.PROBING, title=title or None, lang=lang)

    def _subtitles(self, job: Job, d: Path, run: _Run) -> None:
        # Итог шага — subs.json и при «нет субтитров»: иначе после падения поиск пошёл бы заново.
        if not (d / "subs.json").is_file():
            found = self.ports.fetcher.subtitles(job.source, job.subs == "auto", run)
            if found is not None:
                _write_json(d / "words.json", {**found, "engine": "subtitles"})
            _write_json(d / "subs.json", {"found": found is not None, "auto": job.subs == "auto"})

    def _fetching(self, job: Job, d: Path, run: _Run) -> None:
        if _media(d) is not None:
            return
        tmp = _fresh_dir(d / "media.part")
        got = self.ports.fetcher.fetch(job.source, tmp, run, job.frames, job.keep_media)
        if got.parent != tmp or not got.is_file():
            raise MTError(E.INTERNAL, f"скачивание вернуло не файл в {tmp}: {got}")
        got.replace(d / f"media{got.suffix}")
        shutil.rmtree(tmp, ignore_errors=True)

    def _audio(self, job: Job, d: Path, run: _Run) -> None:
        if not (d / "audio.mp3").is_file():
            part = d / "audio.mp3.part"
            self.ports.audio.extract(_need_media(d), part, run)
            part.replace(d / "audio.mp3")
        if (d / "audio.json").is_file():
            return
        # План кусков и конец речи — из тишины в звуке (core/chunks.py); короткая запись — один кусок, сам audio.mp3.
        found = self.ports.audio.silences(d / "audio.mp3", run)
        pieces = chunks.pieces(found.duration, found.spans, self._krisp_chunk)
        if len(pieces) == 1:
            pieces[0]["file"] = "audio.mp3"
        for i, p in enumerate(pieces if len(pieces) > 1 else []):
            if p["silent"]:
                continue  # кусок без речи в Krisp не уходит: расшифровка пустой записи не появится
            name = f"audio_{p['n']}.mp3"
            if not (d / name).is_file():
                run.progress(i / len(pieces), f"Режу звук: кусок {p['n']} из {len(pieces)}")
                part = d / f"{name}.part"
                self.ports.audio.cut(d / "audio.mp3", p["start"], p["end"], part, run)
                part.replace(d / name)
            p["file"] = name
        speech = chunks.speech_end(found.spans, 0.0, found.duration)
        _write_json(d / "audio.json", {"duration": found.duration, "speech_end": speech,
                                       "limit": self._krisp_chunk, "pieces": pieces})  # fmt: skip

    def _frames(self, job: Job, d: Path, run: _Run) -> None:
        if not (d / "slides").is_dir():
            tmp = _fresh_dir(d / "slides.part")
            self.ports.frames.extract(_need_media(d), tmp, job.frames, job.every, run)
            tmp.replace(d / "slides")

    def _uploading(self, job: Job, d: Path, run: _Run) -> None:
        pieces = _pieces(d)
        live = [p for p in pieces if p.get("file")]
        meetings = _meetings(d)
        done = {int(m["n"]) for m in meetings}
        lang = _job_lang(job, _read_json(d / "meta.json") if (d / "meta.json").is_file() else {})
        for i, p in enumerate(live):
            n = int(p["n"])
            if n in done:
                continue  # кусок уже загружен: его встреча в krisp.json
            name = chunks.meeting_name(job.key, job.created[:10], n, len(pieces), job.id)
            ctx = _PieceCtx(run, i, len(live), S.UPLOADING)
            mid = self.ports.transcriber.upload(d / str(p["file"]), name, lang, ctx)
            meetings.append({"n": n, "start": p["start"], "meeting_id": mid, "trashed": False})
            _write_meetings(d, len(pieces), meetings)  # сразу: сбой на следующем куске этот не повторит
        if not meetings:
            raise MTError(E.INTERNAL, "в записи нет кусков с речью — загружать в Krisp нечего")

    def _transcribing(self, job: Job, d: Path, run: _Run) -> None:
        # Своего файла нет: ожидание идемпотентно, готовая встреча возвращается сразу.
        meetings = _meetings(d)
        for i, m in enumerate(meetings):
            self.ports.transcriber.wait(str(m["meeting_id"]), _PieceCtx(run, i, len(meetings), S.TRANSCRIBING))

    def _words(self, job: Job, d: Path, run: _Run) -> None:
        if (d / "words.json").is_file():
            return
        meetings = _meetings(d)
        total = len(_pieces(d))
        parts: list[tuple[int, float, JSON]] = []
        for i, m in enumerate(meetings):
            n = int(m["n"])
            cache = d / f"words_{n}.json"  # слова куска: повтор после сбоя на следующем не читает их заново
            if cache.is_file():
                data = _read_json(cache)
            else:
                ctx = _PieceCtx(run, i, len(meetings), S.WORDS)
                data = self.ports.transcriber.words(str(m["meeting_id"]), ctx)
                if total > 1:
                    _write_json(cache, data)
            parts.append((n, float(m.get("start") or 0.0), data))
        lang = _job_lang(job, _read_json(d / "meta.json") if (d / "meta.json").is_file() else {})
        _write_json(d / "words.json", chunks.merge(parts, total, lang))

    def _verifying(self, job: Job, d: Path, run: _Run) -> None:
        # Проверка качества (core/quality.py) — до уборки: в корзину Krisp встреча уходит только после неё.
        words = _read_json(d / "words.json")
        if not (d / "quality.json").is_file():
            # Длительность и конец речи — из audio.json (ffprobe и silencedetect звука); его нет (субтитры, старое
            # задание) — длительность из сведений о записи, конец речи — конец звука.
            plan = _read_json(d / "audio.json") if (d / "audio.json").is_file() else {}
            meta = _read_json(d / "meta.json") if (d / "meta.json").is_file() else {}
            seconds = _num(plan.get("duration")) or _num(meta.get("duration"))
            pieces = [
                quality.Piece(float(p["start"]), float(p["end"]), float(p["speech_end"]))
                for p in cast(list[JSON], plan.get("pieces") or [])
            ]
            _write_json(d / "quality.json", quality.check(words, seconds, _num(plan.get("speech_end")), pieces))
        if not (d / "transcript.md").is_file():
            meta = _read_json(d / "meta.json") if (d / "meta.json").is_file() else {}
            _write_text(d / "transcript.md", transcript.markdown(words, _job_lang(job, meta)))

    def _cleaning(self, job: Job, d: Path, run: _Run) -> _Outcome:
        return _Outcome(S.CLEANING, result_dir=str(self._clean(job, d, run)))

    def _clean(self, job: Job, d: Path, run: _Run) -> Path:
        if (d / "krisp.json").is_file():
            meetings = _meetings(d)
            pieces = _pieces(d)
            total = len(pieces)
            for i, m in enumerate(meetings):
                if m.get("trashed"):
                    continue
                _need_quality(d)  # страж: без пройденной проверки встречи не трогаем
                # Длина куска — для сверки длительности встречи перед корзиной (адаптер, krisp_tree.own_upload).
                seconds = _piece_seconds(d, pieces, int(m["n"]))
                ctx = _PieceCtx(run, i, len(meetings), S.CLEANING)
                self.ports.cleaner.trash(str(m["meeting_id"]), seconds, ctx)
                m["trashed"] = True
                _write_meetings(d, total, meetings)  # каждая встреча — сразу: повтор не зовёт корзину заново
        out = Path(job.out) if job.out else self._result_dir(job)
        out.mkdir(parents=True, exist_ok=True)
        # `meta.json` с ключом — сразу: папка занята этим заданием, повтор уборки после сбоя придёт в неё же, а не
        # в «(2)». Хеш оставленного файла — из прошлого прохода, пока файл не положен заново.
        kept_sha = _own_sha(out, job.key) if job.keep_media else None
        _write_json(out / "meta.json", _result_meta(job, d, kept_sha))
        for name in ("words.json", "transcript.md", "quality.json"):
            if (d / name).is_file():
                shutil.copy2(d / name, out / name)
        if job.keep_media:
            # Исходный файл записи — до удаления media.* ниже. Рабочего media.* уже нет, а в результате он есть
            # вместе с хешем — прошлый проход успел его положить и упал после удаления: копировать нечего.
            src = _media(d)
            if src is not None:
                # sha256 файла уже посчитан при add
                known = job.key.removeprefix("file:") if job.key.startswith("file:") else None
                kept_sha = _keep_media(src, out, known)
            elif kept_sha is None or not any(p.is_file() for p in out.glob("media.*")):
                raise MTError(E.INTERNAL, "нет скачанной записи media.*")
            _write_json(out / "meta.json", _result_meta(job, d, kept_sha))
        if (d / "slides").is_dir():
            shutil.copytree(d / "slides", out / "slides", dirs_exist_ok=True)
        # Медиа больше не нужно: качество проверено, результат скопирован (решение 29.11).
        for f in [*d.glob("media.*"), d / "audio.mp3", *d.glob("audio_*.mp3")]:
            if f.is_file():
                f.unlink()
        return out

    def _result_dir(self, job: Job) -> Path:
        """Папка результата `<out_root>/<дата>_<название>`. Занята другой записью (в `meta.json` другой ключ
        `source` или `meta.json` нет) — первое свободное имя с « (2)», « (3)»…; своя (тот же ключ, `again`) —
        она же, результат перезаписывается."""
        base = jobkey.result_folder_name(job.created[:10], job.title)
        n = 1
        while True:
            out = self.paths.out_root / (base if n == 1 else f"{base} ({n})")
            if not out.exists() or _folder_key(out) == job.key:
                return out
            n += 1

    # --- служебное ---

    def _job(self, job_id: int) -> Job:
        job = self.store.get(job_id)
        if job is None:
            raise MTError(E.NOT_FOUND, f"нет задания {job_id}")
        return job

    def _move(self, job: Job, dst: State, **fields: object) -> Job:
        """Переход команды клиента или планировщика: состояние и шаг (у рабочих состояний шаг = состояние).
        Задание успело измениться — `INTERNAL` «повторите»."""
        if dst not in (S.PAUSED, S.FAILED, S.DEAD) and dst not in FINAL:
            fields["step"] = dst
        updated = self._apply(job, job.state, dst, **fields)
        if updated is None:
            raise MTError(E.INTERNAL, f"задание {job.id} изменилось одновременно с запросом, повторите")
        return updated

    def _apply(self, job: Job, expect: State, dst: State | None, **fields: object) -> Job | None:
        """Единственное место, где меняется состояние задания: проверка перехода `expect → dst` по таблице
        (`core/states.py`, недопустимый — `TransitionError`) и запись с ожидаемым состоянием (CAS): задание уже не в
        `expect` — None, ничего не записано. `dst` None — только поля, состояние прежнее."""
        if dst is None:
            return self.store.update(job.id, expect, self._iso(), **fields)
        transition(expect, dst)
        return self.store.update(job.id, expect, self._iso(), **fields, state=dst)

    def _pause_reasons(self) -> set[str]:
        raw = self.store.queue_get("pause_reasons")
        stored: set[str] = {str(r) for r in cast(list[object], raw)} if isinstance(raw, list) else set()
        return stored | self._mem_pause

    def _set_pause(self, *, add: set[str] | None = None, remove: set[str] | None = None) -> None:
        """Причины паузы очереди. Не вышло записать в базу (диск полон) — причина держится в памяти службы."""
        before = self._pause_reasons()
        after = (before | (add or set())) - (remove or set())
        self._mem_pause -= remove or set()
        if after != before:
            try:
                self.store.queue_set("pause_reasons", sorted(after))
            except Exception:
                _log_crash("пауза очереди не записана в базу — держу её в памяти")
                self._mem_pause |= add or set()
        self._emit("queue.updated", self.queue_view())
        self._notify()

    def _iso(self, t: float | None = None) -> str:
        return datetime.fromtimestamp(self._clock() if t is None else t, UTC).isoformat(timespec="milliseconds")


def _check_options(o: Options) -> Options:
    if o.frames not in FRAME_MODES:
        raise MTError(E.BAD_REQUEST, f"frames — одно из {sorted(FRAME_MODES)}")
    if o.subs not in SUBS_MODES:
        raise MTError(E.BAD_REQUEST, f"subs — одно из {sorted(SUBS_MODES)}")
    if o.every is not None and o.every <= 0:
        raise MTError(E.BAD_REQUEST, "every — целое число секунд больше нуля")
    if o.every is not None and o.frames != "interval":
        raise MTError(E.BAD_REQUEST, "every — только для frames=interval")
    if o.out is not None and not Path(o.out).is_absolute():
        raise MTError(E.BAD_REQUEST, "out — полный путь")
    if o.lang is not None:
        o = replace(o, lang=language.check(o.lang))
    if o.frames == "interval" and o.every is None:
        return replace(o, every=DEFAULT_EVERY)
    return o


def _result_meta(job: Job, d: Path, media_sha256: str | None) -> JSON:
    """`meta.json` результата: сведения задания и блок `source` (площадка, id, ссылка, дата, канал), у записи
    с `keep_media` — `sha256` файла `media.*`. Вид ключа — `<площадка>:<id>` (`core/jobkey.py`)."""
    meta = _read_json(d / "meta.json") if (d / "meta.json").is_file() else {}
    kind, _, ident = job.key.partition(":")
    date, channel = meta.get("upload_date"), meta.get("channel")
    meta["source"] = {
        "kind": kind,
        "id": ident,
        "url": job.url,
        "upload_date": date if isinstance(date, str) and date else None,
        "channel": channel if isinstance(channel, str) and channel else None,
    }
    if media_sha256 is not None:
        meta["sha256"] = media_sha256
    return meta


def _waits_decision(job: Job) -> bool:
    """Задание на паузе из-за похожей записи в реестре: ждёт `decide`."""
    return job.state is S.PAUSED and job.pause_reason == DUPLICATE_REASON


def _dir_exists(path: str | None) -> bool:
    return path is not None and path != "" and Path(path).is_dir()


def _already_view(entry: RegistryEntry, match: str) -> JSON:
    """Запись реестра для клиента: ответ `add` (`already`) и поле `duplicate` задания."""
    return {
        "key": entry.key,
        "title": entry.title,
        "done_at": entry.done_at,
        "out_dir": entry.out_dir,
        "source_url": entry.source_url,
        "duration": entry.duration,
        "match": match,
    }


def _day(iso: str) -> str:
    """Дата для уведомления: «09.12.2026»; не дата — как есть."""
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d.%m.%Y")
    except ValueError:
        return iso


def _folder_entries(root: Path, known: set[str]) -> list[RegistryEntry]:
    """Строки реестра из папок результатов `root`, кроме уже известных (`known` — пути); вызывать в потоке."""
    folders = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    return [e for d in folders if str(d) not in known and (e := _folder_entry(d)) is not None]


def _folder_entry(d: Path) -> RegistryEntry | None:
    """Строка реестра из папки результата (`meta.json`): ключ — из блока `source`, без него — `legacy:<папка>`;
    дата — время `meta.json`. Нет `meta.json` или он не читается — None."""
    try:
        meta = _read_json(d / "meta.json")
        stamp = (d / "meta.json").stat().st_mtime
    except OSError, ValueError, MTError:
        return None
    raw = meta.get("source")
    source = cast(JSON, raw) if isinstance(raw, dict) else {}
    kind, ident, url = source.get("kind"), source.get("id"), source.get("url")
    has_key = isinstance(kind, str) and kind and isinstance(ident, str) and ident
    key = f"{kind}:{ident}" if has_key else registry.legacy_key(d.name)
    title = meta.get("title")
    title = title if isinstance(title, str) and title else d.name
    lang = meta.get("lang")
    return RegistryEntry(
        key=key,
        title=title,
        norm_title=registry.norm_title(title),
        duration=_num(meta.get("duration")),
        done_at=datetime.fromtimestamp(stamp, UTC).isoformat(timespec="milliseconds"),
        out_dir=str(d),
        source_url=url if isinstance(url, str) and url else None,
        lang=lang if isinstance(lang, str) and lang else None,
    )


def _folder_key(d: Path) -> str | None:
    """Ключ записи папки результата из блока `source` её `meta.json` (`<kind>:<id>`); нет или не читается — None."""
    try:
        meta = _read_json(d / "meta.json")
    except OSError, ValueError, MTError:
        return None
    raw = meta.get("source")
    source = cast(JSON, raw) if isinstance(raw, dict) else {}
    kind, ident = source.get("kind"), source.get("id")
    return f"{kind}:{ident}" if isinstance(kind, str) and kind and isinstance(ident, str) and ident else None


def _own_sha(out: Path, key: str) -> str | None:
    """`sha256` оставленного файла записи из `meta.json` папки результата, если папка этого же ключа."""
    if _folder_key(out) != key:
        return None
    try:
        sha = _read_json(out / "meta.json").get("sha256")
    except OSError, ValueError, MTError:
        return None
    return sha if isinstance(sha, str) and sha else None


def _keep_media(src: Path, out: Path, known_sha: str | None = None) -> str:
    """Кладёт исходный файл записи в `out/media<расширение>`: жёсткая ссылка, а на другом томе — копия. Возвращает
    sha256 файла: `known_sha` (ключ `file:<sha>` задания) — без чтения файла, иначе при ссылке — отдельным
    проходом, при копировании — за тот же. Запись через временное имя; старый `media.*` с другим
    расширением от прошлого результата в той же папке убирается."""
    dst = out / f"media{src.suffix}"
    part = out / f"{dst.name}.part"
    part.unlink(missing_ok=True)
    try:
        os.link(src, part)
        sha = known_sha or _sha256(part)
    except OSError:
        h = hashlib.sha256()
        with src.open("rb") as r, part.open("wb") as w:
            while chunk := r.read(1 << 20):
                h.update(chunk)
                w.write(chunk)
            w.flush()
            os.fsync(w.fileno())
        shutil.copystat(src, part)
        sha = h.hexdigest()
    part.replace(dst)
    for old in out.glob("media.*"):
        if old != dst and old.is_file():
            old.unlink()
    return sha


def _job_lang(job: Job, meta: JSON) -> str:
    """Язык расшифровки задания: из базы, иначе из `meta.json` (`lang`, затем `language` площадки), иначе `ru`.
    Задание до 05.12.2026 языка не хранит — для него тот же выбор по сведениям площадки."""
    lang = meta.get("lang")
    return job.lang or (lang if isinstance(lang, str) and lang else language.choose(None, meta.get("language")))


def _piece_seconds(d: Path, pieces: list[JSON], n: int) -> float | None:
    """Длина куска `n` звука, с: из плана `audio.json`; старое задание без плана — длительность звука или записи."""
    for p in pieces:
        if int(p["n"]) == n and _num(p.get("end")) is not None:
            return float(p["end"]) - float(p.get("start") or 0.0)
    for name in ("audio.json", "meta.json"):
        if (d / name).is_file() and (sec := _num(_read_json(d / name).get("duration"))):
            return sec
    return None


def _file_duration(d: Path) -> float | None:
    """Длительность записи из `audio.json` или `meta.json` папки; нет файлов или числа — `None`."""
    for name in ("audio.json", "meta.json"):
        if (d / name).is_file():
            try:
                sec = _num(_read_json(d / name).get("duration"))
            except OSError, ValueError:
                continue
            if sec:
                return sec
    return None


def _untrashed(d: Path) -> bool:
    """В папке есть `krisp.json` с неубранной встречей."""
    return (d / "krisp.json").is_file() and any(not m.get("trashed") for m in _meetings(d))


def _need_quality(d: Path) -> None:
    q = d / "quality.json"
    if not q.is_file() or _read_json(q).get("ok") is not True:
        raise MTError(E.QUALITY, "проверка качества не пройдена — встречу в Krisp не убираю")


def _space_text(space: JSON) -> str:
    used, limit = space.get("used_bytes"), space.get("limit_bytes")
    if isinstance(used, int) and isinstance(limit, int) and limit > 0:
        return f"Занято {used / 1e9:.1f} из {limit / 1e9:.0f} ГБ: уберите старые встречи из Krisp."
    return "Места почти нет: уберите старые встречи из Krisp."


def _expand_path(target: str) -> Path:
    """«~/Movies/лекция.mp4» — домашняя папка пользователя службы; «~имя» без такого пользователя — отказ."""
    try:
        return Path(target).expanduser()
    except RuntimeError as exc:
        raise MTError(E.BAD_REQUEST, f"не получилось раскрыть путь {target}: нет такой домашней папки") from exc


def _log_crash(what: str) -> None:
    """Сбой цикла службы — в журнал (`service.log` под launchd): что упало и полный след текущего исключения."""
    print(f"[{datetime.now().astimezone():%H:%M:%S}] сбой: {what}", flush=True)
    traceback.print_exc()


def _disk_full(exc: BaseException) -> bool:
    """Нет места на диске: `OSError` ENOSPC или SQLite «database or disk is full» (`SQLITE_FULL`). Без импорта
    sqlite3 — `app` с базой напрямую не работает: имя кода SQLite и текст есть у самого исключения."""
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return True
    name = getattr(exc, "sqlite_errorname", None)
    return name == "SQLITE_FULL" or "disk is full" in str(exc).lower()


def _short(exc: BaseException) -> str:
    """Короткий текст исключения для журнала и уведомления: класс и сообщение, до 300 знаков."""
    return f"{type(exc).__name__}: {exc}"[:300]


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _read_json(path: Path) -> JSON:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise MTError(E.INTERNAL, f"{path.name}: ждали объект JSON")
    return cast(JSON, data)


def _write_json(path: Path, data: JSON) -> None:
    """Атомарная запись: временный файл рядом → fsync → rename."""
    part = path.with_name(path.name + ".part")
    with part.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    part.replace(path)


def _write_text(path: Path, text: str) -> None:
    part = path.with_name(path.name + ".part")
    with part.open("w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    part.replace(path)


def _fresh_dir(path: Path) -> Path:
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    return path


def _media(d: Path) -> Path | None:
    files = sorted(p for p in d.glob("media.*") if p.is_file() and not p.name.endswith(".part"))
    return files[0] if files else None


def _need_media(d: Path) -> Path:
    m = _media(d)
    if m is None:
        raise MTError(E.INTERNAL, "нет скачанной записи media.*")
    return m


def _num(v: object) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


def _pieces(d: Path) -> list[JSON]:
    """Куски из `audio.json`; его нет (задание прошло шаг звука до кусков) — один кусок, весь `audio.mp3`."""
    if not (d / "audio.json").is_file():
        return [{"n": 1, "start": 0.0, "file": "audio.mp3"}]
    return cast(list[JSON], _read_json(d / "audio.json")["pieces"])


def _meetings(d: Path) -> list[JSON]:
    """Встречи кусков из `krisp.json` (`n`, `start`, `meeting_id`, `trashed`). Старый вид — одна встреча
    `{"meeting_id", "trashed"}` — читается как кусок 1."""
    if not (d / "krisp.json").is_file():
        return []
    data = _read_json(d / "krisp.json")
    if "meetings" not in data:
        return [{"n": 1, "start": 0.0, "meeting_id": data["meeting_id"], "trashed": bool(data.get("trashed"))}]
    return cast(list[JSON], data["meetings"])


def _write_meetings(d: Path, pieces: int, meetings: list[JSON]) -> None:
    _write_json(d / "krisp.json", {"pieces": pieces, "meetings": meetings})


class _NoRun:
    """Ход вне шага (отмена, самоуборка): прогресса нет, остановки нет."""

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        pass

    def cancelled(self) -> bool:
        return False


@dataclass(slots=True)
class _PieceCtx:
    """Ход шага по кускам: доля шага = (готовые куски + доля текущего) / всего; в подписи — номер куска."""

    run: _Run | _NoRun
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
