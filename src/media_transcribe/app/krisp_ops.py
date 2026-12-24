"""Krisp вне шагов задания: место в хранилище (кэш), ежедневная проба моста, корзина встреч отменённых и старых
заданий (docs/architecture.md, «Krisp»). Часть фасада `Service`: состояние очереди и события — через `Host`.

Адаптера Krisp нет (`ports.krisp is None`) — место отвечает `UNSUPPORTED`, проба пишет «пропущена»; проверка
этого — только здесь.
"""

import asyncio
import contextlib
import shutil
from pathlib import Path
from typing import cast

from ..core import errors as E
from ..core import krisp_space, krisp_tree, retry
from ..core.errors import MTError
from ..core.jobs import JSON
from ..core.states import State
from . import jobfiles as F
from .host import Host
from .ports import KrispOps as KrispPort
from .steps import NoRun, PieceCtx

S = State

# Проба Krisp — раз в сутки: тестовая встреча из настройки `krisp_probe_meeting`.
KRISP_PROBE_EVERY = 24 * 3600.0
KRISP_PROBE_SETTING = "krisp_probe_meeting"
KRISP_LIMIT_SETTING = "krisp_limit_bytes"
# Место в Krisp — кэш в `queue.krisp_space`: мост открывает в Chrome окно и отвечает около 10 с, поэтому в Krisp
# ходим по плану раз в 2 часа, как к YouTube (владелец, 10.12), и вне плана — после пробы, корзины и выгрузки.
# Операция `krisp_space` без `fresh` отдаёт кэш любой давности и в Krisp не ходит.
KRISP_SPACE_KEY = "krisp_space"
KRISP_SPACE_EVERY = 2 * 60 * 60.0
# Встречи заданий dead и cancelled остаются в Krisp на разбор столько, потом самоуборка (docs/architecture.md).
DEAD_TRASH_AFTER = 7 * 86400.0
# Не вышло убрать встречи задания в самоуборке — это задание не трогаем столько секунд, чтобы оно не держало очередь.
TRASH_RETRY = 3600.0
# Что остаётся в папке отменённого задания, если встречи не ушли в корзину: по `krisp.json` их подберёт самоуборка.
KEEP_FOR_TRASH = frozenset({"krisp.json", "audio.json"})


def _fell_back(d: Path) -> bool:
    """Задание расшифровано на Mac после отказа Krisp (`engine_fallback` в `meta.json`)."""
    return isinstance(F.read_json_or_empty(d / "meta.json").get("engine_fallback"), dict)


# Удачная проба снимает паузу только по кодам, которые проба и проверяет (мост, вход, форма ответа).
PROBE_CLEARS = frozenset({E.SHAPE, E.NOT_LOGGED_IN, E.NO_BRIDGE, *retry.BRIDGE_PROFILE_CODES})
_NO_ADAPTER = "место в Krisp: адаптер не подключён"


class KrispOps:
    def __init__(self, host: Host) -> None:
        self._host = host
        self._space_attempt = 0.0  # когда в последний раз ходили в Krisp за местом (удачно или нет)
        self._space_lock: asyncio.Lock | None = None
        self._space_task: asyncio.Task[None] | None = None
        self._space_redo = False
        self._trash_retry_at: dict[int, float] = {}

    @property
    def available(self) -> bool:
        return self._host.ports.krisp is not None

    # --- место ---

    def limit(self) -> int:
        raw = self._host.store.setting(KRISP_LIMIT_SETTING)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
        return krisp_space.CORE_LIMIT_BYTES

    def space_cache(self) -> JSON | None:
        raw = self._host.store.queue_get(KRISP_SPACE_KEY)
        if not isinstance(raw, dict) or not isinstance(cast(JSON, raw).get("used_bytes"), int):
            return None
        out = dict(cast(JSON, raw))
        out.pop("limit_bytes", None)
        out["limit_bytes"] = self.limit()  # предел могли поменять после замера
        return out

    def _space_store(self, space: JSON) -> JSON:
        cached: JSON = {**space, "checked": self._host.iso()}
        self._host.store.queue_set(KRISP_SPACE_KEY, cached)
        return cached

    async def space(self, fresh: bool = False) -> JSON:
        """Операция `krisp_space`: занятое место в Krisp — из кэша любой давности (`checked` — когда замерено;
        план обновления — раз в `KRISP_SPACE_EVERY` и после своих загрузок и корзины). Идёт в Krisp сама, только
        если кэша нет (один замер на всех, кто спросил одновременно) или просят `fresh`: мост открывает окно в
        Chrome и отвечает около 10 с."""
        if self._host.ports.krisp is None:
            raise MTError(E.UNSUPPORTED, _NO_ADAPTER)
        cache = None if fresh else self.space_cache()
        if cache is not None:
            return cache
        return await self.refresh(only_missing=not fresh)

    async def refresh(self, *, only_missing: bool = False) -> JSON:
        """Замер места в Krisp (в потоке) и запись кэша; ошибку отдаём вызывающему, старый кэш не трогаем.
        `only_missing` — замер, только если кэш так и не появился, пока ждали чужой замер."""
        ops = self._host.ports.krisp
        if ops is None:
            raise MTError(E.UNSUPPORTED, _NO_ADAPTER)
        if self._space_lock is None:
            self._space_lock = asyncio.Lock()
        async with self._space_lock:
            if only_missing and (cache := self.space_cache()) is not None:
                return cache
            self._space_attempt = self._host.now()
            limit = self.limit()
            space = await asyncio.to_thread(ops.space, limit)
            cached = self._space_store(space)
        self._host.queue_changed()
        return self.space_cache() or cached

    def space_due(self) -> float:
        """Сколько секунд до планового замера (0 — пора): кэш старше `KRISP_SPACE_EVERY` или его нет."""
        cache = self._host.store.queue_get(KRISP_SPACE_KEY)
        raw = cast(JSON, cache).get("checked") if isinstance(cache, dict) else None
        last = max(self._space_attempt, F.ts(raw) if isinstance(raw, str) else 0.0)
        return max(0.0, last + KRISP_SPACE_EVERY - self._host.now())

    def space_changed(self) -> None:
        """В Krisp что-то загрузили или убрали: замер вне очереди, в фоне, без наложения друг на друга."""
        if self._host.ports.krisp is None:
            return
        if self._space_task is not None and not self._space_task.done():
            self._space_redo = True
            return
        self._space_task = asyncio.get_running_loop().create_task(self._space_background())

    async def _space_background(self) -> None:
        while True:
            self._space_redo = False
            with contextlib.suppress(Exception):  # не вышло — остаётся прежний кэш, следующий замер по расписанию
                await self.refresh()
            if not self._space_redo:
                return

    # --- проба ---

    def set_probe_meeting(self, meeting: str) -> None:
        """Тестовая встреча пробы (32 hex); пустая строка — убрать."""
        meeting = meeting.strip().lower()
        if meeting and not krisp_tree.MEETING_ID.fullmatch(meeting):
            raise MTError(E.BAD_REQUEST, "id тестовой встречи Krisp — 32 шестнадцатеричных знака")
        self._host.store.set_setting(KRISP_PROBE_SETTING, meeting or None)

    async def probe(self) -> JSON:
        """Ежедневная проба: `krisp.tree` тестовой встречи (настройка `krisp_probe_meeting`). Системная ошибка
        (`SHAPE`, `NOT_LOGGED_IN`, `NO_BRIDGE`) — пауза очереди и `alert`; удачная проба снимает паузу по этим
        кодам. Заодно место: свободно меньше 15 % — предупреждение. Сеть — в потоке, состояние — в цикле."""
        host = self._host
        ops = host.ports.krisp
        meeting = host.store.setting(KRISP_PROBE_SETTING)
        if ops is None or not isinstance(meeting, str) or not meeting:
            state: JSON = {"ok": True, "last_probe": None, "skipped": "нет адаптера или тестовой встречи"}
            host.store.queue_set("krisp", state)
            return state
        limit = self.limit()
        err, space = await _probe_and_measure(ops, meeting, limit)
        now = host.iso()
        if err is not None:
            state = {"ok": False, "last_probe": now, "meeting": meeting,
                     "error": {"code": err.code, "message": err.message}}  # fmt: skip
            host.store.queue_set("krisp", state)
            if err.code in retry.SYSTEM_CODES and host.krisp_failed(err):
                # Режим `auto` (ADR 0009): без Krisp задания идут на Mac — очередь не встаёт.
                host.alert("warning", err.code, "Krisp недоступен: расшифровываю на Mac", err.message)
                host.queue_changed()
            elif err.code in retry.SYSTEM_CODES:
                host.set_pause(add={err.code})
                host.alert("critical", err.code, "Расшифровка на паузе: проба Krisp", err.message)
            else:
                host.alert("warning", err.code, "Проба Krisp не прошла", err.message)
                host.queue_changed()
            return state
        state = {"ok": True, "last_probe": now, "meeting": meeting}
        if isinstance(space, MTError):
            state["space_error"] = {"code": space.code, "message": space.message}
        elif space is not None:
            state["space"] = space
            self._space_store(space)
            self._space_attempt = host.now()
            if krisp_space.low_free(space):
                host.alert("warning", E.KRISP_NO_SPACE, "В Krisp мало места", space_text(space))
        host.store.queue_set("krisp", state)
        host.krisp_ok()
        host.set_pause(remove=set(PROBE_CLEARS) & host.pause_reasons())
        return state

    def probe_due(self) -> float:
        """Сколько секунд до следующей пробы (0 — пора)."""
        raw = self._host.store.queue_get("krisp")
        last = cast(JSON, raw).get("last_probe") if isinstance(raw, dict) else None
        if not isinstance(last, str):
            return 0.0
        return max(0.0, F.ts(last) + KRISP_PROBE_EVERY - self._host.now())

    # --- корзина встреч ---

    def trash_meetings(self, job_id: int) -> MTError | None:
        """Неубранные встречи задания — в корзину, без стража качества. Отметка `trashed` — по одной встрече.
        Ошибка одной встречи не мешает остальным; возвращается первая (или None). Вызывать в потоке."""
        d = self._host.paths.job_dir(job_id)
        first: MTError | None = None
        if not (d / "krisp.json").is_file():
            return None
        meetings = F.meetings(d)
        plan = F.pieces(d)
        for i, m in enumerate(meetings):
            if m.get("trashed"):
                continue
            ctx = PieceCtx(NoRun(), i, len(meetings), S.CLEANING)
            try:
                self._host.ports.cleaner.trash(str(m["meeting_id"]), F.piece_seconds(d, plan, int(m["n"])), ctx)
            except MTError as err:
                first = first or err
                continue
            except Exception as exc:  # ошибка адаптера без кода — временная: встреча остаётся, подберёт самоуборка
                first = first or MTError(E.INTERNAL, repr(exc)[:300])
                continue
            m["trashed"] = True
            F.write_meetings(d, len(plan), meetings)
        return first

    async def after_cancel(self, job_id: int, delete_files: bool) -> None:
        """Отменённое задание: встречи — в корзину (страж качества не нужен: задание выбросил владелец), затем,
        если просили, папка задания."""
        err = await asyncio.to_thread(self.trash_meetings, job_id)
        self.space_changed()
        if err is not None:
            body = f"{err.message}. Уберу их сам через {int(DEAD_TRASH_AFTER // 86400)} дн."
            self._host.alert("warning", err.code, "Встречи отменённого задания остались в Krisp", body, job_id)
        if delete_files:
            await asyncio.to_thread(self._delete_job_dir, job_id)

    def _delete_job_dir(self, job_id: int) -> None:
        d = self._host.paths.job_dir(job_id)
        if F.untrashed(d):
            # Встречи не убраны: оставляем `krisp.json` (и план кусков) для самоуборки, остальное — прочь.
            for p in d.iterdir():
                if p.name in KEEP_FOR_TRASH:
                    continue
                shutil.rmtree(p, True) if p.is_dir() else p.unlink(missing_ok=True)
        else:
            shutil.rmtree(d, True)

    async def trash_stale(self) -> int | None:
        """Самоуборка: у dead и cancelled старше `DEAD_TRASH_AFTER` неубранные встречи — в корзину. У done — сразу,
        но только после отката на Mac (ADR 0009, `engine_fallback` в `meta.json`): корзина Krisp не ответила на
        уборке, а качество расшифровки уже проверено. Прочие done не трогаются. Одно задание за вызов; номер
        обработанного (или None). Ошибка корзины не валит службу: alert и новая попытка через час."""
        host = self._host
        now = host.now()
        for job in host.store.in_states((S.DEAD, S.CANCELLED, S.DONE)):
            young = job.state is not S.DONE and now - F.ts(job.updated) < DEAD_TRASH_AFTER
            if young or self._trash_retry_at.get(job.id, 0.0) > now:
                continue
            d = host.paths.job_dir(job.id)
            if not F.untrashed(d) or (job.state is S.DONE and not _fell_back(d)):
                continue
            err = await asyncio.to_thread(self.trash_meetings, job.id)
            self.space_changed()
            if err is None:
                self._trash_retry_at.pop(job.id, None)
                if job.state is S.CANCELLED and {p.name for p in d.iterdir()} <= KEEP_FOR_TRASH:
                    await asyncio.to_thread(shutil.rmtree, d, True)  # остаток отмены с удалением файлов
            else:
                self._trash_retry_at[job.id] = now + TRASH_RETRY
                host.alert("warning", err.code, "Не убрал встречи старого задания из Krisp", err.message, job.id)
            return job.id
        return None

    def forget(self, job_id: int) -> None:
        """Задание убрано из базы: его отсрочка самоуборки больше не нужна."""
        self._trash_retry_at.pop(job_id, None)


async def _probe_and_measure(ops: KrispPort, meeting: str, limit: int) -> tuple[MTError | None, JSON | MTError | None]:
    """Проба встречи и замер места — в потоке. Ошибка пробы — первым; ошибка замера при удачной пробе — вторым."""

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
        return await asyncio.to_thread(check)
    except Exception as exc:  # ошибка адаптера без кода: временная, следующая проба через сутки
        return MTError(E.INTERNAL, repr(exc)[:300]), None


def space_text(space: JSON) -> str:
    used, limit = space.get("used_bytes"), space.get("limit_bytes")
    if isinstance(used, int) and isinstance(limit, int) and limit > 0:
        return f"Занято {used / 1e9:.1f} из {limit / 1e9:.0f} ГБ: уберите старые встречи из Krisp."
    return "Места почти нет: уберите старые встречи из Krisp."
