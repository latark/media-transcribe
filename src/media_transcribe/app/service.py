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
"""

import asyncio
import contextlib
import errno
import hashlib
import json
import os
import random
import shutil
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from ..core import errors as E
from ..core import jobkey, krisp_space, krisp_tree, quality, retry, transcript
from ..core.errors import MTError
from ..core.states import FINAL, WORKING, State, next_state, transition
from .paths import Paths
from .ports import JSON, Attempt, Job, NewJob, Options, Ports, Store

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
# Проба Krisp — раз в сутки (docs/architecture.md, «Krisp»): тестовая встреча из настройки `krisp_probe_meeting`.
KRISP_PROBE_EVERY = 24 * 3600.0
KRISP_PROBE_SETTING = "krisp_probe_meeting"
KRISP_LIMIT_SETTING = "krisp_limit_bytes"
# Удачная проба снимает паузу только по кодам, которые проба и проверяет (мост, вход, форма ответа).
PROBE_CLEARS = frozenset({E.SHAPE, E.NOT_LOGGED_IN, E.NO_BRIDGE})

type Listener = Callable[[str, JSON], None]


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
    ) -> None:
        self.store = store
        self.ports = ports
        self.paths = paths
        self._clock = clock
        self._rand = rand
        self._policy = policy or RetryPolicy()
        self._running: dict[int, _Run] = {}
        self._delete_after: set[int] = set()
        self._listeners: list[Listener] = []
        self._wake: asyncio.Event | None = None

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
        error = {"code": job.error_code, "message": job.error_message or ""} if job.error_code else None
        return {
            "id": job.id,
            "key": job.key,
            "title": job.title,
            "url": job.url,
            "state": str(job.state),
            "step": str(job.step),
            "step_progress": run.fraction if run else None,
            "step_label": label,
            "frames": job.frames,
            "attempt": job.attempt,
            "error": error,
            "now": job.now,
            "created": job.created,
            "updated": job.updated,
            "out_dir": job.result_dir or job.out,
        }

    def queue_view(self) -> JSON:
        reasons = self._pause_reasons()
        active = self.store.active()
        krisp = self.store.queue_get("krisp")
        youtube = self.store.queue_get("youtube")
        return {
            "paused": bool(reasons),
            "pause_reasons": sorted(reasons),
            "running": len(self._running),
            "queued": sum(1 for j in active if j.id not in self._running),
            "krisp": krisp if isinstance(krisp, dict) else {"ok": True, "last_probe": None},
            "youtube": youtube if isinstance(youtube, dict) else {"logged_in": None},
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
            extra = self.store.setting("extra_hosts")
            hosts = [str(h) for h in cast(list[object], extra)] if isinstance(extra, list) else []
            link = jobkey.parse(target, hosts)
            new = NewJob(key=link.key, source=link.url, url=link.url, title=opts.title or link.url, options=opts)
        else:
            path = Path(target)
            if not path.is_absolute():
                raise MTError(E.BAD_REQUEST, "путь к файлу должен быть полным")
            if not path.is_file():
                raise MTError(E.NOT_FOUND, f"нет файла {path}")
            sha = await asyncio.to_thread(_sha256, path)
            new = NewJob(key=jobkey.file_key(sha), source=str(path), url=None, title=opts.title or path.name,
                         options=opts)  # fmt: skip
        job, existing = self.store.add(new, self._iso())
        if not existing:
            self._job_changed(job)
        return job, existing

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
        self._job_changed(self._move(job, job.step, pause_reason=None))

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
        if delete_files:
            if job_id in self._running:
                self._delete_after.add(job_id)  # шаг ещё пишет в папку — удалим, когда он вернётся
            else:
                await asyncio.to_thread(shutil.rmtree, self.paths.job_dir(job_id), True)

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

    def speakers(self, job_id: int, names: dict[str, str]) -> None:
        job = self._job(job_id)
        paths = [self.paths.job_dir(job_id) / "words.json"]
        if job.result_dir:
            paths.append(Path(job.result_dir) / "words.json")
        found = [p for p in paths if p.is_file()]
        if not found:
            raise MTError(E.NOT_FOUND, "слов ещё нет")
        for p in found:
            data = _read_json(p)
            spk = data.get("speakers")
            merged: dict[str, Any] = dict(cast(dict[str, Any], spk)) if isinstance(spk, dict) else {}
            merged.update(names)
            data["speakers"] = merged
            _write_json(p, data)
            if (p.parent / "transcript.md").is_file():
                _write_text(p.parent / "transcript.md", transcript.markdown(data))  # подписи с новыми именами
        self._job_changed(job)

    # --- Krisp вне заданий ---

    async def krisp_space(self) -> JSON:
        """Операция `krisp_space`: занятое место в хранилище Krisp (сумма размеров встреч)."""
        ops = self.ports.krisp
        if ops is None:
            raise MTError(E.UNSUPPORTED, "место в Krisp: адаптер не подключён")
        return await asyncio.to_thread(ops.space, self._krisp_limit())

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
            state = {"ok": False, "last_probe": now, "error": {"code": err.code, "message": err.message}}
            self.store.queue_set("krisp", state)
            if err.code in retry.SYSTEM_CODES:
                self._set_pause(add={err.code})
                self._alert("critical", err.code, "Очередь на паузе: проба Krisp", err.message)
            else:
                self._alert("warning", err.code, "Проба Krisp не прошла", err.message)
                self._emit("queue.updated", self.queue_view())
            return state
        state = {"ok": True, "last_probe": now}
        if isinstance(space, MTError):
            state["space_error"] = {"code": space.code, "message": space.message}
        elif space is not None:
            state["space"] = space
            if krisp_space.low_free(space):
                self._alert("warning", E.KRISP_NO_SPACE, "В Krisp мало места", _space_text(space))
        self.store.queue_set("krisp", state)
        self._set_pause(remove=set(PROBE_CLEARS) & self._pause_reasons())
        return state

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
        """Проба раз в сутки, пока служба работает (без адаптера — не начинается)."""
        if self.ports.krisp is None:
            return
        while True:
            wait = self._probe_due()
            if wait > 0:
                await asyncio.sleep(min(wait, _IDLE_WAKE))
                continue
            state = await self.krisp_probe()
            if state.get("last_probe") is None:
                # Тестовой встречи нет: проба пропущена, `last_probe` пуст и «пора» осталось бы навсегда — без этой
                # паузы цикл крутился бы вхолостую. Задали встречу (`krisp_probe`) — проба идёт сразу там.
                await asyncio.sleep(_IDLE_WAKE)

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
        """Рабочий режим: по исполнителю на ресурс, пока не придёт `stop`."""
        self.recover()
        # Один исполнитель на ресурс — это и есть «одно тяжёлое действие за раз» на каждом ресурсе.
        workers = [asyncio.create_task(self._worker(r)) for r in RESOURCES]
        workers.append(asyncio.create_task(self._prober()))
        try:
            await stop.wait()
        finally:
            for run in self._running.values():
                run.stop.set()
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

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
        while True:
            wake = self._wake_event()
            picked = self._pick(resource)
            if picked is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), self._retry_wait() or _IDLE_WAKE)
                continue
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
            self._running[job.id] = _Run(job.id, step, asyncio.get_running_loop(), self._on_progress)
            self._job_changed(started)
            return started, step
        return None

    def _on_progress(self, job_id: int, fraction: float | None, label: str | None) -> None:
        run = self._running.get(job_id)
        if run is None:
            return
        run.fraction = fraction
        if label:
            run.label = label
        job = self.store.get(job_id)
        if job:
            self._emit("job.updated", self.job_view(job))

    async def _execute(self, job: Job, step: State) -> None:
        run = self._running[job.id]
        started = self._iso()
        try:
            outcome = await asyncio.to_thread(self._run_step, job, step, run)
        except MTError as err:
            self._fail(job, step, started, err, None)
        except OSError as exc:
            code = E.DISK_FULL if exc.errno == errno.ENOSPC else E.INTERNAL
            self._fail(job, step, started, MTError(code, str(exc)), traceback.format_exc())
        except Exception as exc:
            self._fail(job, step, started, MTError(E.INTERNAL, repr(exc)), traceback.format_exc())
        else:
            self._succeed(job, step, started, outcome)
        finally:
            self._running.pop(job.id, None)
            if job.id in self._delete_after:
                self._delete_after.discard(job.id)
                await asyncio.to_thread(shutil.rmtree, self.paths.job_dir(job.id), True)
            current = self.store.get(job.id)
            if current:
                self._job_changed(current)

    def _succeed(self, job: Job, step: State, started: str, outcome: _Outcome) -> None:
        self.store.add_attempt(Attempt(job.id, step, job.attempt + 1, started, self._iso(), True, None, None, None))
        fields: dict[str, object] = {"attempt": 0, "error_code": None, "error_message": None}
        if outcome.title:
            fields["title"] = outcome.title
        if outcome.result_dir:
            fields["result_dir"] = outcome.result_dir
        # Паузу или отмену во время шага не перетираем: файл шага остался, шаг при возврате пропустится.
        self.store.update(job.id, step, self._iso(), **fields, step=outcome.next, state=outcome.next)

    def _fail(self, job: Job, step: State, started: str, err: MTError, output: str | None) -> None:
        attempt = job.attempt + 1
        self.store.add_attempt(
            Attempt(job.id, step, attempt, started, self._iso(), False, err.code, err.message, output)
        )
        kind = retry.classify(err.code)
        common: dict[str, object] = {"error_code": err.code, "error_message": err.message}
        if kind is retry.Kind.SYSTEM:
            # Шаг не засчитан: после снятия паузы задание продолжит этот же шаг.
            if self.store.update(job.id, step, self._iso(), **common):
                self._set_pause(add={err.code})
                self._alert("critical", err.code, "Очередь на паузе", err.message, job.id)
            return
        if kind is retry.Kind.PERMANENT or retry.exhausted(attempt, self._policy.max_attempts):
            if self.store.update(job.id, step, self._iso(), **common, attempt=attempt, state=S.DEAD):
                self._alert("warning", err.code, "Не получилось", f"{job.title}: {err.message}", job.id)
            return
        wait = retry.delay(attempt, self._rand, base=self._policy.base, cap=self._policy.cap)
        self.store.update(
            job.id, step, self._iso(), **common, attempt=attempt, next_try_at=self._iso(self._clock() + wait),
            state=S.FAILED,
        )  # fmt: skip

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
        nxt = next_state(step, subs_mode=job.subs, subs_found=subs_found, frames_on=frames_on)
        return _Outcome(nxt, extra.title if extra else None, extra.result_dir if extra else None)

    # Каждый шаг: есть файл-результат — ничего не делает; иначе порт пишет во временный путь, служба переименовывает.
    # Возвращает _Outcome только ради названия или папки результата (поле next там не используется).

    def _probing(self, job: Job, d: Path, run: _Run) -> _Outcome | None:
        meta = d / "meta.json"
        if not meta.is_file():
            info = self.ports.fetcher.probe(job.source, run)
            _write_json(meta, {"title": info.title, "duration": info.duration, "has_video": info.has_video})
        if job.title != job.source:
            return None  # название дал владелец или это имя файла
        title = str(_read_json(meta).get("title") or "")
        return _Outcome(S.PROBING, title=title or None)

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
        got = self.ports.fetcher.fetch(job.source, tmp, run)
        if got.parent != tmp or not got.is_file():
            raise MTError(E.INTERNAL, f"скачивание вернуло не файл в {tmp}: {got}")
        got.replace(d / f"media{got.suffix}")
        shutil.rmtree(tmp, ignore_errors=True)

    def _audio(self, job: Job, d: Path, run: _Run) -> None:
        if not (d / "audio.mp3").is_file():
            part = d / "audio.mp3.part"
            self.ports.audio.extract(_need_media(d), part, run)
            part.replace(d / "audio.mp3")

    def _frames(self, job: Job, d: Path, run: _Run) -> None:
        if not (d / "slides").is_dir():
            tmp = _fresh_dir(d / "slides.part")
            self.ports.frames.extract(_need_media(d), tmp, job.frames, job.every, run)
            tmp.replace(d / "slides")

    def _uploading(self, job: Job, d: Path, run: _Run) -> None:
        if not (d / "krisp.json").is_file():
            name = f"mt: {job.key} ({job.created[:10]})"
            mid = self.ports.transcriber.upload(d / "audio.mp3", name, run)
            _write_json(d / "krisp.json", {"meeting_id": mid, "trashed": False})

    def _transcribing(self, job: Job, d: Path, run: _Run) -> None:
        # Своего файла нет: ожидание идемпотентно, готовая встреча возвращается сразу.
        self.ports.transcriber.wait(_meeting(d), run)

    def _words(self, job: Job, d: Path, run: _Run) -> None:
        if not (d / "words.json").is_file():
            _write_json(d / "words.json", {**self.ports.transcriber.words(_meeting(d), run), "engine": "krisp"})

    def _verifying(self, job: Job, d: Path, run: _Run) -> None:
        # Проверка качества (core/quality.py) — до уборки: в корзину Krisp встреча уходит только после неё.
        words = _read_json(d / "words.json")
        if not (d / "quality.json").is_file():
            meta = _read_json(d / "meta.json") if (d / "meta.json").is_file() else {}
            audio = meta.get("duration")
            seconds = float(audio) if isinstance(audio, (int, float)) and not isinstance(audio, bool) else None
            _write_json(d / "quality.json", quality.check(words, seconds))
        if not (d / "transcript.md").is_file():
            _write_text(d / "transcript.md", transcript.markdown(words))

    def _cleaning(self, job: Job, d: Path, run: _Run) -> _Outcome:
        return _Outcome(S.CLEANING, result_dir=str(self._clean(job, d, run)))

    def _clean(self, job: Job, d: Path, run: _Run) -> Path:
        krisp = d / "krisp.json"
        if krisp.is_file():
            data = _read_json(krisp)
            if not data.get("trashed"):
                _need_quality(d)  # страж: без пройденной проверки встречу не трогаем
                self.ports.cleaner.trash(str(data["meeting_id"]), run)
                _write_json(krisp, {**data, "trashed": True})
        out = Path(job.out) if job.out else self.paths.out_root / jobkey.result_folder_name(job.created[:10], job.title)
        out.mkdir(parents=True, exist_ok=True)
        for name in ("words.json", "transcript.md", "meta.json", "quality.json"):
            if (d / name).is_file():
                shutil.copy2(d / name, out / name)
        if (d / "slides").is_dir():
            shutil.copytree(d / "slides", out / "slides", dirs_exist_ok=True)
        # Медиа больше не нужно: качество проверено, результат скопирован (решение 29.11).
        for f in [*d.glob("media.*"), d / "audio.mp3"]:
            if f.is_file():
                f.unlink()
        return out

    # --- служебное ---

    def _job(self, job_id: int) -> Job:
        job = self.store.get(job_id)
        if job is None:
            raise MTError(E.NOT_FOUND, f"нет задания {job_id}")
        return job

    def _move(self, job: Job, dst: State, **fields: object) -> Job:
        """Переход по таблице: состояние и шаг (у рабочих состояний шаг = состояние)."""
        transition(job.state, dst)
        if dst not in (S.PAUSED, S.FAILED, S.DEAD) and dst not in FINAL:
            fields["step"] = dst
        updated = self.store.update(job.id, job.state, self._iso(), **fields, state=dst)
        if updated is None:
            raise MTError(E.INTERNAL, f"задание {job.id} изменилось одновременно с запросом, повторите")
        return updated

    def _pause_reasons(self) -> set[str]:
        raw = self.store.queue_get("pause_reasons")
        return {str(r) for r in cast(list[object], raw)} if isinstance(raw, list) else set()

    def _set_pause(self, *, add: set[str] | None = None, remove: set[str] | None = None) -> None:
        before = self._pause_reasons()
        after = (before | (add or set())) - (remove or set())
        if after != before:
            self.store.queue_set("pause_reasons", sorted(after))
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
    if o.frames == "interval" and o.every is None:
        return Options(o.frames, DEFAULT_EVERY, o.subs, o.title, o.out, o.now)
    return o


def _need_quality(d: Path) -> None:
    q = d / "quality.json"
    if not q.is_file() or _read_json(q).get("ok") is not True:
        raise MTError(E.QUALITY, "проверка качества не пройдена — встречу в Krisp не убираю")


def _space_text(space: JSON) -> str:
    used, limit = space.get("used_bytes"), space.get("limit_bytes")
    if isinstance(used, int) and isinstance(limit, int) and limit > 0:
        return f"Занято {used / 1e9:.1f} из {limit / 1e9:.0f} ГБ: уберите старые встречи из Krisp."
    return "Места почти нет: уберите старые встречи из Krisp."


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


def _meeting(d: Path) -> str:
    return str(_read_json(d / "krisp.json")["meeting_id"])
