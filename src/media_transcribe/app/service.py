"""Служба: очередь, планировщик шагов, повторы, пауза, восстановление (docs/architecture.md, «Задание», «Нагрузка»).

`Service` — фасад: команды клиентов (сокет, CLI), виды для протокола, планировщик и единственное место смены
состояния задания (`_apply`). Остальное — в частях рядом:

- `steps.py` — шаги конвейера в потоке шага (файлы папки задания, порты), связь шага со службой (`Run`);
- `krisp_ops.py` — место в Krisp, ежедневная проба, корзина встреч отменённых и старых заданий;
- `youtube_ops.py` — вход в YouTube через мост и его кэш;
- `registry_ops.py` — реестр «уже расшифровывали»;
- `result.py` — папка готового результата; `jobfiles.py` — файлы папки задания; `options.py` — проверка ввода.

Части получают фасад как `host.Host`: часы, хранилище, порты и события у службы одни.

Устройство:
- Состояние задания в базе — шаг, который оно делает или сделает следующим. Что выполняется прямо сейчас, знает
  только память службы (`_running`), поэтому после падения задание просто начинает свой шаг заново.
- Шаг идемпотентен: результат — файл в папке задания; есть файл — шаг пропускается. Переход состояния в базе —
  после файла, последней записью, с ожидаемой версией строки (`Job.rev`, CAS).
- Ресурсы: сеть (сведения, субтитры, скачивание), ffmpeg (звук, кадры), Krisp (загрузка, ожидание, слова, уборка),
  местный (проверка), расшифровка на Mac (`asr`). На каждом ресурсе в каждый момент — не больше одного шага.
- Движок расшифровки (ADR 0009, `core/engine.py`): настройки `engine`, `krisp_failure`, `local_model` — снимок в
  памяти (`engine_conf`), шаг звука выбирает движок задания. Отказ Krisp системной ошибкой в режиме `auto` с
  `krisp_failure` = `local` уводит задание в расшифровку на Mac (`_fall_back`) вместо паузы очереди: пометка
  `engine_fallback` в `meta.json`, `alert warning`, Krisp — «недоступен» на `engine.KRISP_DOWN_HOLD`.
- Кадры рядом с Krisp (`_side`): пока задание в шагах Krisp (`ALONGSIDE`), кадры идут фоновой частью на ресурсе
  ffmpeg; `verifying` ждёт их (`_frames_wait`). Своего перехода у части нет: упала — `_fail` с шагом `frames`.
  Пауза, отмена и `dead` задания останавливают обе части (`_stop_job`).
- Пауза по питанию и нагреву (`HEAVY_PAUSE_REASONS`) останавливает идущие шаги ffmpeg, расшифровку на Mac и кадры
  (`_stop_heavy`).
- Ошибка шага: временная → `failed` и повтор через `core.retry.delay`, после потолка — `dead`; системная → шаг
  остаётся, вся очередь на паузе с причиной — кодом ошибки — и событие `alert`; постоянная → сразу `dead`.
- Вся работа с базой и событиями — в потоке цикла asyncio; сами шаги — в потоках (`asyncio.to_thread`).
"""

import asyncio
import contextlib
import errno
import random
import shutil
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Unpack, cast

from ..core import chunks, cooldown, engine, jobkey, krisp_space, protocol, quality, retry, transcript
from ..core import errors as E
from ..core.errors import MTError, RateLimited
from ..core.jobs import JSON, Attempt, Job, JobChanges, NewJob, Options
from ..core.states import ALONGSIDE, FINAL, FRAMES_JOIN, KRISP_STEPS, WORKING, State, transition
from . import jobfiles as F
from . import kept_audio, show_ops
from .krisp_ops import (
    DEAD_TRASH_AFTER,
    KRISP_LIMIT_SETTING,
    KRISP_PROBE_EVERY,
    KRISP_PROBE_SETTING,
    KRISP_SPACE_EVERY,
    KRISP_SPACE_KEY,
    PROBE_CLEARS,
    KrispOps,
)
from .options import FRAME_MODES, SUBS_MODES, check_options, hosts_value, limit_value
from .paths import Paths
from .ports import Ports, Store
from .registry_ops import DUPLICATE_LABEL, DUPLICATE_REASON, AlreadyDone, Registry, already_view, day, waits_decision
from .steps import ASR, FFMPEG, LABELS, RESOURCE, RESOURCES, Outcome, Steps
from .steps import Run as _Run
from .update_ops import UPDATE_CHECK_SETTING, UPDATE_KEY, UPDATE_PAUSE, UpdateOps
from .youtube_ops import YOUTUBE_EVERY, YOUTUBE_KEY, YoutubeOps

__all__ = [
    "CLIENT_PAUSE_REASONS",
    "CLIENT_SETTINGS",
    "DEAD_TRASH_AFTER",
    "DUPLICATE_LABEL",
    "DUPLICATE_REASON",
    "FRAME_MODES",
    "HEAVY_PAUSE_REASONS",
    "KRISP_PROBE_EVERY",
    "KRISP_PROBE_SETTING",
    "KRISP_SPACE_EVERY",
    "KRISP_SPACE_KEY",
    "LABELS",
    "PROBE_CLEARS",
    "RESOURCES",
    "SUBS_MODES",
    "UPDATE_CHECK_SETTING",
    "UPDATE_KEY",
    "UPDATE_PAUSE",
    "YOUTUBE_EVERY",
    "YOUTUBE_KEY",
    "AlreadyDone",
    "RetryPolicy",
    "Service",
    "ServiceBroken",
]

S = State

# Причины паузы очереди — множество: эти четыре ставят клиенты, системная ошибка ставит свой код (SHAPE, …).
# `update` ставит `media-transcribe update`: новые шаги не начинаются, идущий доделывается.
CLIENT_PAUSE_REASONS = frozenset({"user", "power", "thermal", UPDATE_PAUSE})
# Энергосбережение и нагрев: эти причины не только не дают начать шаг, но и останавливают идущие тяжёлые шаги
# (ресурс ffmpeg: звук, кадры; расшифровка на Mac) — так же, как ручная пауза задания, без засчёта попытки.
# Ожидание Krisp и сеть идут.
HEAVY_PAUSE_REASONS = frozenset({"power", "thermal"})
RECENT = 50

# Сколько ждать, если будить некому: страховка, а не опрос.
_IDLE_WAKE = 300.0
_COOLDOWN_KEY = "youtube_cooldown"  # queue_state: перерыв в обращениях к YouTube (core/cooldown.py)
_STARTS_KEY = "youtube_starts"  # queue_state: начала роликов YouTube за последний час — бюджет (core/cooldown.py)
_SOURCE_STEPS = frozenset({S.PROBING, S.SUBTITLES, S.FETCHING})  # шаги, которые ходят к площадке
PROGRESS_EVERY = 1.0  # с: доля шага с прежней подписью рассылается подписчикам не чаще, чем раз в секунду на задание
EXTRA_HOSTS_SETTING = "extra_hosts"
# Какие настройки приложение и CLI читают и меняют операциями `settings_get` и `settings_set`.
ENGINE_SETTINGS = frozenset(
    {engine.ENGINE_SETTING, engine.FAILURE_SETTING, engine.MODEL_SETTING, engine.VOCABULARY_SETTING}
)
CLIENT_SETTINGS = frozenset(
    {EXTRA_HOSTS_SETTING, KRISP_LIMIT_SETTING, UPDATE_CHECK_SETTING, engine.HOTWORDS_SETTING, *ENGINE_SETTINGS}
)
_KRISP_DOWN_KEY = "krisp_down"  # queue_state: Krisp отказал — до какого времени `auto` его не выбирает
# Исполнитель ресурса и проба не умирают от сбоя (база, файлы, ошибка в коде службы): запись в журнал и пауза
# `CRASH_PAUSE`; `CRASH_LIMIT` сбоев подряд — служба выходит с кодом 1, launchd её перезапустит (ServiceBroken).
CRASH_PAUSE = 2.0
CRASH_LIMIT = 5

type Listener = Callable[[str, JSON], None]


class ServiceBroken(RuntimeError):
    """Исполнитель или проба упали `CRASH_LIMIT` раз подряд: служба останавливается, `serve` выходит с кодом 1."""


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    base: float = retry.BASE_SECONDS
    cap: float = retry.CAP_SECONDS
    max_attempts: int = retry.MAX_ATTEMPTS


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
        self._running: dict[int, _Run] = {}  # шаг основной линии задания (его состояние)
        self._side: dict[int, _Run] = {}  # фоновая часть задания: кадры рядом с Krisp (`core.states.ALONGSIDE`)
        self._delete_after: set[int] = set()
        self._trash_after: set[int] = set()  # отменено на ходу: встречи — в корзину, когда шаг остановится
        self._durations: dict[int, float | None] = {}  # длительность записи готовых заданий: файлы читаем один раз
        self._engines: dict[int, tuple[int, JSON]] = {}  # движок задания из meta.json: (версия строки, вид)
        self._listeners: list[Listener] = []
        self._wake: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._crash_pause = CRASH_PAUSE  # тесты ставят меньше
        self._crash_limit = CRASH_LIMIT
        # Причины паузы, которые не удалось записать в базу (диск полон): действуют до перезапуска или `resume`.
        self._mem_pause: set[str] = set()
        self._cooldown: cooldown.State | None = None  # перерыв YouTube; None — ещё не читали из базы
        self._starts: list[float] | None = None  # начала роликов YouTube за час; None — ещё не читали из базы
        self._engine: engine.Conf | None = None  # настройки движка; None — ещё не читали из базы
        self._steps = Steps(self, krisp_chunk)
        self._krisp = KrispOps(self)
        self._youtube = YoutubeOps(self)
        self._updates = UpdateOps(self)
        self._registry = Registry(self)

    # --- перерыв в обращениях к YouTube (core/cooldown.py) ---

    def _cool(self) -> cooldown.State:
        # В памяти службы: шаги (потоки) читают его без базы — соединение SQLite привязано к потоку службы.
        if self._cooldown is None:
            self._cooldown = cooldown.parse(self.store.queue_get(_COOLDOWN_KEY))
        return self._cooldown

    def _cool_save(self, state: cooldown.State) -> None:
        self._cooldown = state
        try:
            self.store.queue_set(_COOLDOWN_KEY, state)
        except Exception:
            _log_crash("перерыв YouTube не записан в базу")

    def youtube_cooling(self, scope: str) -> bool:
        """Идёт перерыв `scope` (для шагов: субтитры YouTube не просить). Зовут из потока шага: только память —
        `_pick` уже прочитал состояние из базы до запуска шага."""
        state = self._cooldown or {}
        return cooldown.until(state, scope, self._clock()) is not None

    def _cool_hit(self, scope: str, job: Job) -> float:
        """Отказ YouTube по частоте запросов: перерыв (или идущий — как есть), предупреждение. Вернёт его конец."""
        now = self._clock()
        before = self._cool()
        after = cooldown.hit(before, scope, now)
        if after != before:
            self._cool_save(after)
            what = "субтитры не прошу, расшифровка — по звуку" if scope == cooldown.SUBS else "задания YouTube ждут"
            end = datetime.fromtimestamp(after[scope]["until"], UTC).astimezone().strftime("%H:%M")
            self.alert("warning", E.NETWORK, "YouTube: слишком много запросов", f"Перерыв до {end}: {what}", job.id)
        return cooldown.until(after, scope, now) or now

    def _yt_starts(self) -> list[float]:
        if self._starts is None:
            raw = self.store.queue_get(_STARTS_KEY)
            items = cast(list[object], raw) if isinstance(raw, list) else []
            self._starts = [float(t) for t in items if isinstance(t, int | float)]
        return self._starts

    def _yt_started(self, now: float) -> None:
        """Ролик YouTube начат (шаг `probing`): в бюджет часа."""
        self._starts = [*cooldown.recent(self._yt_starts(), now), now]
        try:
            self.store.queue_set(_STARTS_KEY, self._starts)
        except Exception:
            _log_crash("бюджет YouTube не записан в базу")

    def _cool_clear(self, scope: str) -> None:
        before = self._cool()
        if scope in before and before[scope]["until"] <= self._clock():
            self._cool_save(cooldown.clear(before, scope))

    # --- движок расшифровки (core/engine.py, ADR 0009) ---

    def engine_conf(self) -> engine.Conf:
        """Снимок настроек движка. Потоки шагов читают только память: `_pick` прочитал базу до запуска шага.
        Снимка нет (база не прочиталась) — `INTERNAL` с повтором шага, а не умолчание `auto`: при настройке
        «только Mac» задание не должно уйти в Krisp."""
        conf = self._engine
        if conf is None:
            raise MTError(E.INTERNAL, "настройки движка расшифровки не прочитаны из базы")
        return conf

    def _engine_read(self) -> engine.Conf:
        """Настройки движка из базы — целым новым снимком (присваивают его одним действием)."""
        down = self.store.queue_get(_KRISP_DOWN_KEY)
        until = F.num(cast(JSON, down).get("until")) if isinstance(down, dict) else None
        old = self._engine
        if old is not None and old.krisp_down_until is not None:
            until = old.krisp_down_until  # отказ Krisp в памяти, даже если запись в базу не удалась
        return engine.Conf(
            mode=engine.value(engine.ENGINE_SETTING, self.store.setting(engine.ENGINE_SETTING)),
            on_failure=engine.value(engine.FAILURE_SETTING, self.store.setting(engine.FAILURE_SETTING)),
            model=engine.value(engine.MODEL_SETTING, self.store.setting(engine.MODEL_SETTING)),
            krisp_down_until=until,
            hotwords=tuple(self._hotwords()),
            vocabulary=engine.value(engine.VOCABULARY_SETTING, self.store.setting(engine.VOCABULARY_SETTING)),
        )

    def _engine_load(self) -> engine.Conf:
        conf = self._engine
        if conf is None:
            conf = self._engine = self._engine_read()
        return conf

    def krisp_failed(self, err: MTError) -> bool:
        """Krisp отказал системной ошибкой (шаг задания или проба). Режим `auto` с `krisp_failure` = `local`: Krisp
        «недоступен» на `engine.KRISP_DOWN_HOLD`, новые задания идут на Mac — вернёт True, пауза не нужна."""
        conf = self._engine_load()
        if not engine.falls_back(conf.mode, conf.on_failure, err.code) or self._local_hint():
            return False  # модель на Mac не готова — вместо отказа каждого задания пауза, как до ADR 0009
        until = self._clock() + engine.KRISP_DOWN_HOLD
        self._engine = replace(conf, krisp_down_until=until)
        try:
            self.store.queue_set(_KRISP_DOWN_KEY, {"until": until, "code": err.code, "message": err.message})
        except Exception:
            _log_crash("отказ Krisp не записан в базу")
        return True

    def krisp_ok(self) -> None:
        """Проба Krisp прошла: `auto` снова выбирает его."""
        conf = self._engine_load()
        if conf.krisp_down_until is not None:
            self._engine = replace(conf, krisp_down_until=None)
            self.store.queue_set(_KRISP_DOWN_KEY, None)

    def _engine_view(self) -> JSON:
        conf = self._engine_load()
        down = conf.krisp_down(self._clock())
        return {
            "mode": conf.mode,
            "krisp_failure": conf.on_failure,
            "model": conf.model,
            "krisp_down_until": self.iso(conf.krisp_down_until) if down and conf.krisp_down_until else None,
        }

    def _local_hint(self) -> str:
        """Пусто — расшифровка на Mac готова; иначе что сделать (`media-transcribe setup`)."""
        local = self.ports.local
        if local is None:
            return "в этой службе нет расшифровки на Mac"
        why = [local.ready(m) for m in engine.candidates(self._engine_load().model)]
        return "" if None in why else str(why[0])  # у `auto` хватит любой готовой модели

    def _fall_back(self, job: Job, step: State, started: str, err: MTError, output: str | None) -> bool:
        """Отказ Krisp на шаге задания → это задание расшифровывается на Mac (режим `auto`, `krisp_failure` =
        `local`). Пометка — в `meta.json` (`engine_fallback`), её видят `show`, результат и уведомление."""
        if step not in KRISP_STEPS or self.ports.local is None:
            return False
        d = self.paths.job_dir(job.id)
        meta = F.read_json_or_empty(d / "meta.json")
        conf = self._engine_load()
        mode = str(meta.get("engine_mode") or job.engine or conf.mode)
        if not engine.falls_back(mode, conf.on_failure, err.code) or self._local_hint():
            return False
        moved = self._apply(job, S.TRANSCRIBING_LOCAL, step=S.TRANSCRIBING_LOCAL, error_code=None, error_message=None)
        if moved is None:
            return False
        self._attempt(job, step, started, err, output, attempt=job.attempt + 1)
        # Встречи уже загруженных кусков остаются в `krisp.json`: уборка уберёт их после проверки качества
        # расшифровки на Mac, а если Krisp так и не отвечает — самоуборка (`KrispOps.trash_stale`). До того
        # `forget` отказывает, как у обычного задания.
        left = sum(1 for m in F.meetings(d) if not m.get("trashed"))
        fallback: JSON = {"from": engine.KRISP, "reason": err.code, "message": err.message, "step": str(step),
                          "at": self.iso(), **({"meetings_left": left} if left else {})}  # fmt: skip
        model = {} if meta.get("model") else engine.model_meta(conf.model, F.job_lang(job, meta))
        F.write_json(d / "meta.json", {**meta, "engine": engine.LOCAL, **model, "engine_fallback": fallback})
        self.krisp_failed(err)
        self.alert(
            "warning", err.code, "Krisp не ответил — расшифровываю на Mac", f"{job.title}: {err.message}", job.id
        )
        return True

    # --- для частей службы (host.Host) ---

    def now(self) -> float:
        return self._clock()

    def iso(self, t: float | None = None) -> str:
        return datetime.fromtimestamp(self._clock() if t is None else t, UTC).isoformat(timespec="milliseconds")

    def event_loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    def queue_changed(self) -> None:
        self.emit("queue.updated", self.queue_view())

    # --- события ---

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def emit(self, event: str, data: JSON) -> None:
        for listener in list(self._listeners):
            listener(event, data)

    def _job_changed(self, job: Job) -> None:
        self.emit("job.updated", self.job_view(job))
        self.queue_changed()
        self._notify()

    def alert(self, level: str, code: str, title: str, body: str, job: int | None = None) -> None:
        data: JSON = {"level": level, "code": code, "title": title, "body": body}
        if job is not None:
            data["job"] = job
        self.emit("alert", data)

    # --- представления для протокола ---

    def job_view(self, job: Job) -> JSON:
        run = self._running.get(job.id)
        side = self._side.get(job.id)
        side_view: JSON | None = None
        if side is not None:
            side_view = {"step": str(S.FRAMES), "progress": side.fraction, "label": side.label or LABELS[S.FRAMES]}
            if run is None:
                run = side  # основной шаг ждёт кадров (проверка качества): строка показывает их ход
        label = (run.label if run and run.label else None) or LABELS[job.state]
        duplicate = job.duplicate if waits_decision(job) else None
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
            "hotwords": list(job.hotwords),
            "attempt": job.attempt,
            "error": error,
            "now": job.now,
            "created": job.created,
            "updated": job.updated,
            "out_dir": job.result_dir or job.out,
            "duration": self.duration(job),
            "pause_reason": job.pause_reason if job.state is S.PAUSED else None,
            "duplicate": duplicate,
            "side": side_view,
            "kept_audio": self._kept_audio(job),
            **self._job_engine(job),
        }

    def _job_engine(self, job: Job) -> JSON:
        """Движок задания для строки меню: `engine` (`krisp`, `local`; None — ещё не выбран или субтитры),
        `model`, `engine_fallback` и `model_fallback` из `meta.json`. Файл читается раз на версию строки задания."""
        cached = self._engines.get(job.id)
        if cached is not None and cached[0] == job.rev:
            return cached[1]
        dirs = [self.paths.job_dir(job.id)] + ([Path(job.result_dir)] if job.result_dir else [])
        empty: JSON = {}
        meta = next((m for d in dirs if (m := F.read_json_or_empty(d / "meta.json"))), empty)
        eng = meta.get("engine")
        fallback = meta.get("engine_fallback")
        model_fallback = meta.get("model_fallback")
        report = next((q for d in dirs if (q := F.read_json_or_empty(d / "quality.json"))), empty)
        view: JSON = {
            "warnings": quality.warnings_of(report),
            "engine": eng if eng in (engine.KRISP, engine.LOCAL) else None,
            "model": meta.get("model") if eng == engine.LOCAL else None,
            "engine_fallback": fallback if isinstance(fallback, dict) else None,
            "model_fallback": model_fallback if eng == engine.LOCAL and isinstance(model_fallback, dict) else None,
        }
        self._engines[job.id] = (job.rev, view)
        return view

    def _kept_audio(self, job: Job) -> JSON | None:
        """Сохранённый звук задания с предупреждениями (`kept_audio`): у готового и у заменённого через `again`."""
        return kept_audio.view(self.paths.job_dir(job.id), self._clock()) if job.state in FINAL else None

    def duration(self, job: Job) -> float | None:
        """Длительность записи, с: у готового задания из `audio.json`/`meta.json` его папки, иначе из `meta.json`
        результата. У остальных — `None`."""
        if job.state is not S.DONE:
            return None
        if job.id not in self._durations:
            dirs = [self.paths.job_dir(job.id)] + ([Path(job.result_dir)] if job.result_dir else [])
            self._durations[job.id] = next((sec for d in dirs if (sec := F.file_duration(d))), None)
        return self._durations[job.id]

    def queue_view(self) -> JSON:
        reasons = self.pause_reasons()
        active = self.store.active()
        krisp = self.store.queue_get("krisp")
        return {
            "paused": bool(reasons),
            "pause_reasons": sorted(reasons),
            "running": len(self._running.keys() | self._side.keys()),
            "queued": sum(1 for j in active if not self._busy(j.id)),
            "krisp": krisp if isinstance(krisp, dict) else {"ok": True, "last_probe": None},
            "engine": self._engine_view(),
            "youtube": self._youtube.view(),
            "update": self._updates.view(),
            "out_dir": str(self.paths.out_root),
        }

    def status(self) -> JSON:
        return {
            "contract": protocol.CONTRACT,
            "queue": self.queue_view(),
            "jobs": [self.job_view(j) for j in self.store.recent(RECENT)],
        }

    async def show(self, job_id: int | None, target: str | None) -> JSON:
        """Операция `show`: задание (по номеру или по ссылке/файлу) и/или запись реестра с тем же ключом, плюс то,
        что лежит в папке результата. Ничего не меняет и в сеть не ходит. Нет ни задания, ни записи — `NOT_FOUND`."""
        if (job_id is None) == (not target):
            raise MTError(E.BAD_REQUEST, "нужен ровно один из job и target")
        if job_id is not None:
            job: Job | None = self._job(job_id)
            key = job.key
        else:
            key = await self._key_of(cast(str, target).strip())
            job = self.store.live(key)
            if job is None:  # готовое задание, которое потом пересчитали заново, лежит в cancelled: берём последнее
                job = next((j for j in self.store.recent(RECENT) if j.key == key), None)
        entry = self.store.registry_get(key)
        registry = already_view(entry, "key") if entry is not None else None
        folder = job.result_dir if job is not None and job.result_dir else (entry.out_dir if entry else None)
        if job is None and entry is None:
            raise MTError(E.NOT_FOUND, f"{target}: такой записи нет ни среди заданий, ни в реестре")
        lang = job.lang if job is not None else None
        result = await asyncio.to_thread(show_ops.result_view, Path(folder), lang) if folder else None
        return {"key": key, "job": self.job_view(job) if job else None, "registry": registry, "result": result}

    async def _key_of(self, target: str) -> str:
        """Ключ записи по ссылке или полному пути к файлу (как в `add`, но без постановки)."""
        if not target:
            raise MTError(E.BAD_REQUEST, "пустая ссылка")
        if jobkey.is_url(target):
            return jobkey.parse(target, self._extra_hosts()).key
        path = await asyncio.to_thread(_expand_path, target)
        if not path.is_absolute():
            raise MTError(E.BAD_REQUEST, f"{target} — не ссылка и не полный путь к файлу. Начните путь с / или ~")
        if not path.is_file():
            raise MTError(E.NOT_FOUND, f"нет файла {path}")
        return jobkey.file_key(await asyncio.to_thread(F.sha256, path))

    # --- команды клиентов (вызываются в потоке цикла) ---

    async def add(self, target: str, options: Options) -> tuple[Job, bool]:
        opts = check_options(options)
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
            sha = await asyncio.to_thread(F.sha256, path)
            new = NewJob(key=jobkey.file_key(sha), source=str(path), url=None, title=opts.title or path.name,
                         options=opts)  # fmt: skip
        if opts.check and not opts.again:
            # Реестр — до постановки, без сети: ключ уже известен. Незаконченное задание с тем же ключом важнее
            # реестра (его вернёт store.add как есть); готовое с папкой на месте — «уже расшифровано».
            live = self.store.live(new.key)
            if live is None or live.state is S.DONE:
                view = self._registry.already(new.key, live)
                if view is not None:
                    raise AlreadyDone(view)
        job, existing = self.store.add(new, self.iso())
        # Заново: готовое задание уходит в cancelled (результат в папке вывода остаётся), ключ свободен.
        # Так же по `again` — dead: оно само уже не продолжится. Остальное незаконченное не трогаем. Переход в
        # cancelled — по таблице (`_apply`), запись — с ожидаемой версией.
        # С `check` готовое задание дошло сюда, только если его папки результата уже нет: делаем заново без флага.
        redo = opts.again or opts.check
        stale = job.state is S.DONE or (opts.again and job.state is S.DEAD)
        if existing and redo and stale and (gone := self._apply(job, S.CANCELLED)):
            self._job_changed(gone)
            job, existing = self.store.add(new, self.iso())
        if not existing:
            self._job_changed(job)
        return job, existing

    async def sync_registry(self) -> int:
        """Заполнение реестра задним числом при старте службы (`registry_ops.Registry.sync`)."""
        return await self._registry.sync()

    async def decide(self, job_id: int, action: str) -> None:
        """Операция `decide`: решение по заданию, которое ждёт из-за похожей записи. `continue` — дальше с того же
        шага (в реестре сверки больше нет), `cancel` — отмена с удалением рабочих файлов."""
        job = self._job(job_id)
        if not waits_decision(job):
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
            self.set_pause(add={reason})
            return
        job = self._job(job_id)
        if job.state is S.PAUSED:
            return
        if job.state not in WORKING and job.state is not S.FAILED:
            raise MTError(E.BAD_REQUEST, f"задание в состоянии {job.state}: пауза невозможна")
        updated = self._move(job, S.PAUSED, pause_reason="user")
        self._stop_job(job_id)
        self._job_changed(updated)

    def resume(self, job_id: int | None, reason: str | None = None) -> None:
        """Снять паузу: с причиной — только её, без причины — все (протокол, «Уточнения для клиентов»)."""
        if job_id is None:
            self.set_pause(remove={reason} if reason else self.pause_reasons())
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
            self._stop_job(job_id)
            self._job_changed(updated)
        # Встречи отменённого задания — в корзину, и до удаления папки: `krisp.json` лежит в ней.
        if self._busy(job_id):
            self._trash_after.add(job_id)  # шаг ещё пишет в папку и может загрузить встречу — позже, когда он вернётся
            if delete_files:
                self._delete_after.add(job_id)
        else:
            await self._krisp.after_cancel(job_id, delete_files)

    async def trash_stale(self) -> int | None:
        """Самоуборка встреч dead и cancelled (`krisp_ops.KrispOps.trash_stale`)."""
        return await self._krisp.trash_stale()

    def purge_audio(self) -> None:
        """Уборка звука, срок хранения которого вышел (`kept_audio.purge`): при старте службы и в цикле пробы."""
        for job_id in kept_audio.purge(self.paths.jobs, self._clock()):
            if job := self.store.get(job_id):
                self.emit("job.updated", self.job_view(job))

    async def forget(self, job_id: int) -> None:
        """Убирает завершённое задание (done, cancelled, dead) из списка и базы. Папка результата остаётся.
        Рабочая папка задания (`jobs/<id>`) уходит, если в ней нет неубранных встреч Krisp; с ними — отказ.
        Папку удаляет поток: в ней бывают гигабайты кадров, цикл службы ждать не должен."""
        job = self._job(job_id)
        if job.state not in (S.DONE, S.CANCELLED, S.DEAD) or self._busy(job_id):
            raise MTError(
                E.BAD_REQUEST, f"убрать можно готовое, отменённое или неудавшееся задание, а это в {job.state}"
            )
        d = self.paths.job_dir(job_id)
        if F.untrashed(d):
            raise MTError(E.BAD_REQUEST, "сначала уборка: встречи этого задания ещё лежат в Krisp")
        if not self.store.delete(job_id, job.state):
            raise MTError(E.INTERNAL, f"задание {job_id} изменилось одновременно с запросом, повторите")
        self._durations.pop(job_id, None)
        self._krisp.forget(job_id)
        await asyncio.to_thread(shutil.rmtree, d, True)
        self.emit("job.removed", {"id": job_id})
        self.queue_changed()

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
        lang = _label_lang(job, found)
        labels: dict[str, str] = {}
        for i, p in enumerate(found):
            data = F.read_json(p)
            if names:
                data = transcript.rename(data, names, lang)  # неизвестный ключ — ошибка до первой записи
                F.write_json(p, data)
                if (p.parent / "transcript.md").is_file():
                    F.write_text(
                        p.parent / "transcript.md", transcript.markdown(data, lang)
                    )  # подписи с новыми именами
            if i == len(found) - 1:
                labels = transcript.speaker_labels(data, lang)
        if names:
            self._job_changed(job)
        return {"speakers": cast(JSON, labels)}

    # --- Krisp и YouTube вне заданий (krisp_ops, youtube_ops) ---

    async def krisp_space(self, fresh: bool = False) -> JSON:
        """Операция `krisp_space` (`krisp_ops.KrispOps.space`)."""
        return await self._krisp.space(fresh)

    async def krisp_probe(self) -> JSON:
        """Ежедневная проба Krisp (`krisp_ops.KrispOps.probe`)."""
        return await self._krisp.probe()

    async def krisp_probe_now(self, meeting: str | None) -> JSON:
        """Операция `krisp_probe`: задать тестовую встречу (`meeting`, 32 hex; пустая строка — убрать) и сразу
        провести пробу. Итог — `queue.krisp`."""
        if meeting is not None:
            self._krisp.set_probe_meeting(meeting)
        state = await self.krisp_probe()
        self.queue_changed()
        return state

    def _probe_due(self) -> float:
        return self._krisp.probe_due()

    async def youtube_login(self) -> JSON:
        """Операция `youtube_login` (`youtube_ops.YoutubeOps.login`)."""
        if self._youtube.available:
            self._loop = asyncio.get_running_loop()  # из потоков моста кэш входа пишется через него
        return await self._youtube.login()

    def _youtube_due(self) -> float:
        return self._youtube.due()

    async def update_check(self) -> JSON:
        """Операция `update_check` (`update_ops.UpdateOps.check`)."""
        return await self._updates.check()

    async def update_start(self) -> JSON:
        """Операция `update` (`update_ops.UpdateOps.start`)."""
        return await self._updates.start()

    async def _watch_update(self) -> None:
        await asyncio.sleep(self._updates.watch_once())

    def settings_get(self) -> JSON:
        """Операция `settings_get`: настройки из белого списка. `krisp_limit_bytes` — действующий предел
        (по умолчанию тариф Core), `extra_hosts` — список доменов, `known_sites` — известные площадки
        (`site`, `title`, `domains`) в порядке белого списка."""
        return {
            EXTRA_HOSTS_SETTING: self._extra_hosts(),
            KRISP_LIMIT_SETTING: self._krisp.limit(),
            "krisp_limit_default_bytes": krisp_space.CORE_LIMIT_BYTES,
            engine.ENGINE_SETTING: self._engine_load().mode,
            engine.FAILURE_SETTING: self._engine_load().on_failure,
            engine.MODEL_SETTING: self._engine_load().model,
            engine.HOTWORDS_SETTING: list(self._engine_load().hotwords),
            engine.VOCABULARY_SETTING: self._engine_load().vocabulary,
            "local_hint": self._local_hint(),
            UPDATE_CHECK_SETTING: self._updates.enabled(),
            "known_sites": [
                {"site": site, "title": jobkey.SITE_TITLES[site], "domains": list(domains)}
                for site, domains in jobkey.SITES.items()
            ],
        }

    async def settings_set(self, key: str, value: object) -> JSON:
        """Операция `settings_set`: настройка из белого списка, значение проверяется по типу ключа (`null` — вернуть
        умолчание). Смена предела места сразу уходит в `queue.updated`."""
        if key not in CLIENT_SETTINGS:
            raise MTError(E.BAD_REQUEST, f"настройка {key} не меняется через settings_set")
        if key == EXTRA_HOSTS_SETTING:
            self.store.set_setting(key, hosts_value(value) or None)
        elif key == UPDATE_CHECK_SETTING:
            if value is not None and not isinstance(value, bool):
                raise MTError(E.BAD_REQUEST, f"{key} — true, false или null")
            self.store.set_setting(key, value)
        elif key == KRISP_LIMIT_SETTING:
            self.store.set_setting(key, limit_value(value))
            self.queue_changed()
        else:
            if key == engine.HOTWORDS_SETTING:
                self.store.set_setting(key, engine.hotwords_value(value) or None)
            else:
                self.store.set_setting(key, engine.check(key, value))
            # Новый снимок целиком и одним присваиванием: шаг в потоке видит старый или новый, но не «пусто».
            # Чтение не удалось — остаётся прежний; следующий `_pick` его не перечитывает, поэтому ошибка — клиенту.
            self._engine = self._engine_read()
            self.queue_changed()
        return {}

    def _hotwords(self) -> list[str]:
        """Общие термины из базы; запись не список строк (правили руками) — пусто, а не отказ службы."""
        try:
            return engine.hotwords_value(self.store.setting(engine.HOTWORDS_SETTING))
        except MTError:
            return []

    def _extra_hosts(self) -> list[str]:
        raw = self.store.setting(EXTRA_HOSTS_SETTING)
        return [str(h) for h in cast(list[object], raw)] if isinstance(raw, list) else []

    async def _prober(self) -> None:
        """Проба раз в сутки, самоуборка встреч старых заданий и сохранённого звука, пока служба работает (без
        адаптера — только уборка)."""
        self._loop = asyncio.get_running_loop()
        await self._guarded("проба", self._probe_once)

    async def _probe_once(self) -> None:
        """Один проход пробы вместе с ожиданием следующего."""
        try:
            self.purge_audio()
        except Exception:  # уборка не держит пробу
            _log_crash("уборка сохранённого звука")
        try:
            await self.trash_stale()  # самоуборка dead и cancelled: одно задание за проход (раз в `_IDLE_WAKE` и реже)
        except Exception:  # уборка не держит пробу: следующая попытка — в следующий проход
            _log_crash("самоуборка встреч")
        if self._youtube.available and self._youtube_due() <= 0:
            with contextlib.suppress(Exception):  # `youtube_login` сам превращает сбой моста в `null` и причину
                await self.youtube_login()
        if self._updates.due() == 0:
            with contextlib.suppress(Exception):  # сбой сети уже в `queue.update.error`
                await self._updates.check()
        if not self._krisp.available:
            await asyncio.sleep(_IDLE_WAKE)
            return
        if self._krisp.space_due() <= 0:
            with contextlib.suppress(Exception):  # мост недоступен — кэш остаётся, следующая попытка по плану
                await self._krisp.refresh()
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
        if self._updates.available:
            workers.append(asyncio.create_task(self._guarded("обновление", self._watch_update)))
        stopped = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait([stopped, *workers], return_when=asyncio.FIRST_COMPLETED)
        finally:
            for run in (*self._running.values(), *self._side.values()):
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
            side = self._pick_side(None) if picked is None else None
            if picked is None and side is None:
                wait = self._retry_wait()
                if wait is None:
                    return done
                await asyncio.sleep(wait)
                continue
            if picked is not None:
                await self._execute(*picked)
            elif side is not None:
                await self._execute_side(*side)
            done += 1
        return done

    async def _worker(self, resource: str) -> None:
        await self._guarded(f"исполнитель {resource}", lambda: self._work_once(resource))

    async def _work_once(self, resource: str) -> None:
        """Один шаг ресурса или ожидание работы."""
        wake = self._wake_event()
        picked = self._pick(resource)
        if picked is not None:
            await self._execute(*picked)
            return
        side = self._pick_side(resource)
        if side is not None:
            await self._execute_side(*side)
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(wake.wait(), self._retry_wait() or _IDLE_WAKE)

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
        if self.pause_reasons():
            return None
        now = self._clock()
        times: list[float] = []
        for j in self.store.active():
            due = F.ts(j.next_try_at) if j.state is S.FAILED and j.next_try_at else None
            held = self._held_until(j, now)  # задание YouTube ждёт конца перерыва: раньше его будить незачем
            if held is not None:
                times.append(max(held, due or held))
            elif due is not None:
                times.append(due)
        return max(min(times) - now, 0.01) if times else None

    def _held_until(self, job: Job, now: float) -> float | None:
        """Конец перерыва YouTube, который держит задание (его следующий шаг идёт к площадке); None — не держит."""
        if not _youtube(job):
            return None
        step = job.step if job.state is S.FAILED else S.PROBING if job.state is S.QUEUED else job.state
        if step not in _SOURCE_STEPS:
            return None
        ends = [cooldown.until(self._cool(), cooldown.ALL, now)]
        if step is S.PROBING:  # новый ролик — только в пределах бюджета часа; начатые доделываются
            ends.append(cooldown.budget_until(self._yt_starts(), now))
        known = [e for e in ends if e is not None]
        return max(known) if known else None

    def _pick(self, resource: str | None) -> tuple[Job, State] | None:
        """Следующее задание для ресурса и сразу отметка «выполняется» (без await между ними — без гонок)."""
        if self.pause_reasons():
            return None
        self._engine_load()  # снимок настроек движка для шагов (поток шага базу не читает)
        now = self._clock()
        for job in self.store.active():  # срочные (now) первыми, затем по порядку добавления
            if job.id in self._running:
                continue
            if job.state is S.FAILED:
                if job.next_try_at and F.ts(job.next_try_at) > now:
                    continue
                step = job.step
            elif job.state is S.QUEUED:
                step = S.PROBING
            else:
                step = job.state
            res = self._resource(job, step)
            if resource is not None and res != resource:
                continue
            if self._held_until(job, now) is not None:
                continue  # перерыв YouTube: к площадке не ходим, задание ждёт его конца (`_retry_wait`)
            if step is FRAMES_JOIN and self._frames_wait(job):
                # Проверка качества ждёт кадров (фоновая часть): шаг не начинаем. Задание из `failed` встаёт в шаг
                # без запуска — иначе фоновая часть не началась бы (она идёт только в шагах `ALONGSIDE`).
                if job.state is S.FAILED:
                    self._job_changed(self._move(job, step, next_try_at=None))
                continue
            if step is S.PROBING and _youtube(job):
                self._yt_started(now)
            started = self._move(job, step, next_try_at=None) if job.state is not step else job
            self._loop = asyncio.get_running_loop()  # из потоков шагов кэш входа в YouTube пишется через него
            own = res if res != RESOURCE[step] else ""
            self._running[job.id] = _Run(job.id, step, self._loop, self._on_progress, resource=own)
            self._job_changed(started)
            return started, step
        return None

    def _resource(self, job: Job, step: State) -> str:
        """Ресурс шага. Проверка качества с запланированной дорасшифровкой пропуска идёт на ресурсе модели."""
        if step is S.VERIFYING and F.refill_pending(self.paths.job_dir(job.id)):
            return ASR
        return RESOURCE[step]

    def _frames_wait(self, job: Job) -> bool:
        """Кадры задания ещё идут фоновой частью или не начаты (нужны, а `slides/` нет)."""
        return job.id in self._side or F.frames_pending(job, self.paths.job_dir(job.id))

    def _pick_side(self, resource: str | None) -> tuple[Job, _Run] | None:
        """Фоновая часть для ресурса ffmpeg: кадры задания, которое сейчас в шагах Krisp (`ALONGSIDE`), когда
        `slides/` ещё нет. Её состояние в базе не пишется: готовность — папка `slides/` (идемпотентно по файлу)."""
        if self.pause_reasons() or resource not in (None, FFMPEG):
            return None
        for job in self.store.active():
            if job.id in self._side or job.state not in ALONGSIDE:
                continue
            if not F.frames_pending(job, self.paths.job_dir(job.id)):
                continue
            self._loop = asyncio.get_running_loop()
            run = _Run(job.id, S.FRAMES, self._loop, self._on_side_progress)
            self._side[job.id] = run
            self._job_changed(job)
            return job, run
        return None

    def _on_side_progress(self, job_id: int, fraction: float | None, label: str | None) -> None:
        self._progress(self._side.get(job_id), job_id, fraction, label)

    def _on_progress(self, job_id: int, fraction: float | None, label: str | None) -> None:
        self._progress(self._running.get(job_id), job_id, fraction, label)

    def _progress(self, run: _Run | None, job_id: int, fraction: float | None, label: str | None) -> None:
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
            self.emit("job.updated", self.job_view(job))

    async def _execute(self, job: Job, step: State) -> None:
        run = self._running[job.id]
        started = self.iso()
        try:
            outcome = await asyncio.to_thread(self._steps.run, job, step, run)
        except Exception as exc:
            if run.stop.is_set():
                # Шаг остановлен паузой или отменой (`StepInterrupted` или своя ошибка адаптера, как у ffmpeg кадров):
                # ни попытки, ни перехода. `StepInterrupted` без паузы — сбой адаптера, ниже как INTERNAL.
                pass
            else:
                self._fail(job, step, started, *_step_error(exc))
        else:
            self._succeed(job, step, started, outcome)
        finally:
            self._running.pop(job.id, None)
            if step in (S.UPLOADING, S.CLEANING):
                self._krisp.space_changed()  # встречу загрузили или убрали в корзину — место в Krisp изменилось
            current = self.store.get(job.id)
            side = self._side.get(job.id)
            if side and (current is None or (current.state not in ALONGSIDE and current.state is not S.FAILED)):
                side.stop.set()  # задание ушло из шагов Krisp не к повтору (dead, пауза, отмена): кадры не нужны
            await self._after_part(job.id)
            if current:
                self._job_changed(current)

    async def _execute_side(self, job: Job, run: _Run) -> None:
        """Кадры фоновой частью. Удача — папка `slides/` и строка попытки, без перехода. Ошибка, пока задание в шагах
        Krisp, — как ошибка шага `frames` (`_fail`): задание уходит в повтор с этого шага, его основной шаг
        останавливается; задание уже не в них (ждёт повтора, на паузе) — ничего: кадры начнутся, когда вернётся."""
        started = self.iso()
        try:
            await asyncio.to_thread(self._steps.side_frames, job, run)
        except Exception as exc:
            if not run.stop.is_set():
                self._side_failed(job.id, started, *_step_error(exc))
        else:
            current = self.store.get(job.id)
            if current is not None and current.state in ALONGSIDE | {S.FAILED}:
                self._attempt(current, S.FRAMES, started, None)
        finally:
            self._side.pop(job.id, None)
            await self._after_part(job.id)
            current = self.store.get(job.id)
            if current:
                self._job_changed(current)  # и будит проверку качества, которая ждала кадров

    def _side_failed(self, job_id: int, started: str, err: MTError, output: str | None) -> None:
        job = self.store.get(job_id)
        if job is None or job.state not in ALONGSIDE:
            return
        self._fail(job, S.FRAMES, started, err, output)
        after = self.store.get(job_id)
        main = self._running.get(job_id)
        if main is not None and (after is None or after.state is not job.state):
            main.stop.set()  # задание ушло в повтор кадров или в dead: шаг Krisp прерван, он пройдёт заново

    async def _after_part(self, job_id: int) -> None:
        """Отменено на ходу: встречи — в корзину (и папку — удалить), когда остановились обе части задания."""
        if job_id not in self._trash_after or self._busy(job_id):
            return
        self._trash_after.discard(job_id)
        delete = job_id in self._delete_after
        self._delete_after.discard(job_id)
        await self._krisp.after_cancel(job_id, delete)

    def _busy(self, job_id: int) -> bool:
        """У задания идёт шаг или фоновая часть."""
        return job_id in self._running or job_id in self._side

    def _stop_job(self, job_id: int) -> None:
        """Пауза или отмена задания: останавливаются его шаг и фоновая часть."""
        for runs in (self._running, self._side):
            if (run := runs.get(job_id)) is not None:
                run.stop.set()

    def _stop_heavy(self) -> None:
        """Пауза по питанию или нагреву: стоп тяжёлым шагам (ресурс ffmpeg) и всем фоновым кадрам. Шаг слышит
        отмену (`StepInterrupted`, ffmpeg — своя ошибка при `stop`) и не засчитывается; состояние задания то же —
        после снятия паузы шаг начнётся заново."""
        for run in self._running.values():
            if (run.resource or RESOURCE[run.step]) in (FFMPEG, ASR):
                run.stop.set()
        for run in self._side.values():
            run.stop.set()

    def _succeed(self, job: Job, step: State, started: str, outcome: Outcome) -> None:
        """Шаг удался: переход к следующему с ожидаемой версией строки. Задание за время шага меняли (пауза или
        отмена, даже снятая) — ничего не пишется: файл шага остался, шаг при возврате пропустится."""
        if outcome.again:
            return  # шаг продолжится на другом ресурсе (`_resource`); состояние то же
        if step in _SOURCE_STEPS and _youtube(job):
            if outcome.rate_limited:
                self._cool_hit(cooldown.SUBS, job)
            elif step is S.SUBTITLES:
                self._cool_clear(cooldown.SUBS)
            else:
                self._cool_clear(cooldown.ALL)
        fields: JobChanges = {"attempt": 0, "error_code": None, "error_message": None, "step": outcome.next}
        if outcome.title:
            fields["title"] = outcome.title
        if outcome.result_dir:
            fields["result_dir"] = outcome.result_dir
        if outcome.lang and outcome.lang != job.lang:
            fields["lang"] = outcome.lang
        similar = self._registry.similar(job) if step is S.PROBING and job.check_registry else None
        if similar is not None:
            # Похоже на уже расшифрованное: ждём решения владельца, шаг — следующий после сведений.
            fields.update(pause_reason=DUPLICATE_REASON, duplicate=similar)
            if self._apply(job, S.PAUSED, **fields):
                self._attempt(job, step, started, None)
                more = f" (и ещё {similar['count'] - 1})" if similar["count"] > 1 else ""
                body = f"{similar['title']}, {day(str(similar['done_at']))}{more}"
                self.alert("warning", E.DUPLICATE, "Похоже, уже расшифровано", body, job.id)
            return
        done = self._apply(job, outcome.next, **fields)
        if done is None:
            return
        self._attempt(job, step, started, None)
        if done.state is S.DONE:
            self._registry.record_done(job.id)

    def _fail(self, job: Job, step: State, started: str, err: MTError, output: str | None) -> None:
        """Ошибка шага. Попытка пишется только после удачной записи перехода: задание, которое за время шага
        поставили на паузу или отменили, попытку не получает."""
        attempt = job.attempt + 1
        limited = isinstance(err, RateLimited) and _youtube(job)
        if limited:
            # Отказ YouTube по частоте запросов — не сбой задания: попытку не засчитываем, ждём конца перерыва.
            nxt = self.iso(max(self._cool_hit(cooldown.ALL, job), self._clock() + 1.0))
            if self._apply(job, S.FAILED, error_code=err.code, error_message=err.message, next_try_at=nxt, step=step):
                self._attempt(job, step, started, err, output, attempt=attempt)
            return
        if self._fall_back(job, step, started, err, output):
            return
        kind = retry.classify(err.code)
        if kind is retry.Kind.SYSTEM:
            # Шаг не засчитан: после снятия паузы задание продолжит этот же шаг.
            if self._apply(job, None, error_code=err.code, error_message=err.message):
                self._attempt(job, step, started, err, output, attempt=attempt)
                self._pause_for(err, job.id)
            return
        if kind is retry.Kind.PERMANENT or retry.exhausted(attempt, self._policy.max_attempts):
            # `step` — шаг ошибки: у фоновых кадров он не состояние задания, повтор начнётся с них.
            if self._apply(job, S.DEAD, error_code=err.code, error_message=err.message, attempt=attempt, step=step):
                self._attempt(job, step, started, err, output, attempt=attempt)
                self.alert("warning", err.code, "Не получилось", f"{job.title}: {err.message}", job.id)
            return
        wait = retry.delay(attempt, self._rand, base=self._policy.base, cap=self._policy.cap)
        nxt = self.iso(self._clock() + wait)
        if self._apply(job, S.FAILED, error_code=err.code, error_message=err.message, attempt=attempt,
                       next_try_at=nxt, step=step):  # fmt: skip
            self._attempt(job, step, started, err, output, attempt=attempt)

    def _attempt(  # noqa: PLR0913 — поля строки попытки, номер — только по имени
        self, job: Job, step: State, started: str, err: MTError | None, output: str | None = None, *,
        attempt: int | None = None,
    ) -> None:  # fmt: skip
        """Строка попытки шага: удача (`err` None) или ошибка с выводом."""
        n = job.attempt + 1 if attempt is None else attempt
        code, message = (err.code, err.message) if err is not None else (None, None)
        self.store.add_attempt(Attempt(job.id, step, n, started, self.iso(), err is None, code, message, output))

    def _pause_for(self, err: MTError, job_id: int | None = None) -> None:
        """Системная ошибка: вся очередь на паузе с причиной — кодом ошибки — и `alert critical`."""
        self.set_pause(add={err.code})
        self.alert("critical", err.code, "Расшифровка на паузе", err.message, job_id)

    # --- служебное ---

    def _job(self, job_id: int) -> Job:
        job = self.store.get(job_id)
        if job is None:
            raise MTError(E.NOT_FOUND, f"нет задания {job_id}")
        return job

    def _move(self, job: Job, dst: State, **fields: Unpack[JobChanges]) -> Job:
        """Переход команды клиента или планировщика: состояние и шаг (у рабочих состояний шаг = состояние).
        Задание успело измениться — `INTERNAL` «повторите»."""
        if dst not in (S.PAUSED, S.FAILED, S.DEAD) and dst not in FINAL:
            fields["step"] = dst
        updated = self._apply(job, dst, **fields)
        if updated is None:
            raise MTError(E.INTERNAL, f"задание {job.id} изменилось одновременно с запросом, повторите")
        return updated

    def _apply(self, job: Job, dst: State | None, **fields: Unpack[JobChanges]) -> Job | None:
        """Единственное место, где меняется состояние задания: проверка перехода `job.state → dst` по таблице
        (`core/states.py`, недопустимый — `TransitionError`) и запись с ожидаемыми состоянием и версией строки
        `job.rev` (CAS): задание с тех пор меняли — None, ничего не записано. `dst` None — только поля."""
        if dst is None:
            return self.store.update(job.id, job.state, self.iso(), rev=job.rev, **fields)
        transition(job.state, dst)
        return self.store.update(job.id, job.state, self.iso(), rev=job.rev, **fields, state=dst)

    def pause_reasons(self) -> set[str]:
        raw = self.store.queue_get("pause_reasons")
        stored: set[str] = {str(r) for r in cast(list[object], raw)} if isinstance(raw, list) else set()
        return stored | self._mem_pause

    def set_pause(self, *, add: set[str] | None = None, remove: set[str] | None = None) -> None:
        """Причины паузы очереди. Не вышло записать в базу (диск полон) — причина держится в памяти службы."""
        before = self.pause_reasons()
        after = (before | (add or set())) - (remove or set())
        self._mem_pause -= remove or set()
        if (add or set()) & HEAVY_PAUSE_REASONS:
            self._stop_heavy()
        if after != before:
            try:
                self.store.queue_set("pause_reasons", sorted(after))
            except Exception:
                _log_crash("пауза очереди не записана в базу — держу её в памяти")
                self._mem_pause |= add or set()
        self.queue_changed()
        self._notify()


def _youtube(job: Job) -> bool:
    return job.key.startswith("youtube:")


def _step_error(exc: Exception) -> tuple[MTError, str | None]:
    """Ошибка шага для `_fail`: `MTError` как есть; «нет места» — `DISK_FULL`; прочее — `INTERNAL` со следом."""
    if isinstance(exc, MTError):
        return exc, None
    code = E.DISK_FULL if _disk_full(exc) else E.INTERNAL
    text = str(exc) if isinstance(exc, OSError) or code == E.DISK_FULL else repr(exc)
    return MTError(code, text), traceback.format_exc()


def _label_lang(job: Job, words_files: list[Path]) -> str:
    """Язык подписей спикеров: язык задания (база, `meta.json` рядом с `words.json`)."""
    for p in words_files:
        meta = p.parent / "meta.json"
        if meta.is_file():
            return F.job_lang(job, F.read_json(meta))
    return F.job_lang(job, {})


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
