"""Надёжность службы (ревизия 10.12.2026): исполнители переживают сбой, диск полон в базе, один путь смены
состояния, прерванный шаг не в счёт, папка результата не перетирает чужую, keep_media после падения в уборке.
Подделки — tests/fakes.py, записи синтетические."""

import ast
import asyncio
import json
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import FakeFetcher, Fakes, wait_for
from test_service import MAIN_STEPS, URL, Crash, CrashingStore, Env

from media_transcribe import cli
from media_transcribe.app import service as service_mod
from media_transcribe.app.paths import Paths
from media_transcribe.app.ports import Options, StepContext
from media_transcribe.app.service import ServiceBroken
from media_transcribe.app.steps import Outcome
from media_transcribe.core import errors as E
from media_transcribe.core import jobkey
from media_transcribe.core.errors import StepInterrupted
from media_transcribe.core.states import State

S = State
SERVICE_PY = Path(service_mod.__file__)
# Служба разложена по модулям `app/` (фасад service.py и его части): смена состояния ищется во всех.
APP_PY = sorted(SERVICE_PY.parent.glob("*.py"))


def _fast(env: Env) -> Env:
    env.service._crash_pause = 0.001  # pyright: ignore[reportPrivateUsage]
    return env


async def _run_for(env: Env, seconds: float) -> None:
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(seconds, stop.set)
    await env.service.run(stop)


# --- исполнители переживают сбой ---


def test_worker_survives_exception_and_finishes_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой вне шага (выбор задания) не убивает исполнителя: журнал, пауза, следующий проход делает работу."""
    env = _fast(Env(tmp_path))
    job = env.add(frames="none")
    real_pick = env.service._pick  # pyright: ignore[reportPrivateUsage]
    fails = {"left": 3}

    def pick(resource: str | None) -> object:
        if resource == "net" and fails["left"]:
            fails["left"] -= 1
            raise RuntimeError("синтетический сбой выбора")
        return real_pick(resource)

    monkeypatch.setattr(env.service, "_pick", pick)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(env.service.run(stop))
        await wait_for(lambda: env.job(job.id).state is S.DONE)
        stop.set()
        await task

    asyncio.run(go())
    assert fails["left"] == 0
    assert env.job(job.id).state is S.DONE


def test_worker_gives_up_after_five_failures_in_a_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """5 сбоев подряд — `ServiceBroken` из `run`: процесс выходит с кодом 1, launchd его перезапустит."""
    env = _fast(Env(tmp_path))
    calls = {"n": 0}

    def pick(resource: str | None) -> object:
        if resource == "krisp":
            calls["n"] += 1
            raise RuntimeError("синтетический сбой")
        return None

    monkeypatch.setattr(env.service, "_pick", pick)
    with pytest.raises(ServiceBroken) as e:
        asyncio.run(_run_for(env, 5.0))
    assert calls["n"] == 5
    assert "krisp" in str(e.value)


def test_success_resets_failure_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбои вперемешку с удачными проходами не копятся: служба не выходит."""
    env = _fast(Env(tmp_path))
    seq = {"n": 0}

    def pick(resource: str | None) -> object:
        if resource == "net":
            seq["n"] += 1
            if seq["n"] % 4:  # три сбоя, удача, три сбоя…
                raise RuntimeError("синтетический сбой")
            env.service._notify()  # pyright: ignore[reportPrivateUsage] — разбудить сразу, без ожидания 5 мин
        return None

    monkeypatch.setattr(env.service, "_pick", pick)
    asyncio.run(_run_for(env, 0.3))
    assert seq["n"] > 8


def test_serve_exits_with_code_1_when_service_broken(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_a: object) -> None:
        raise ServiceBroken("исполнитель net: 5 сбоев подряд")

    monkeypatch.setattr(cli, "serve", broken)
    paths = Paths(home=tmp_path / "home", out_root=tmp_path / "out")
    assert cli.run_serve(paths, Fakes().ports) == cli.EXIT_ERROR == 1


def test_prober_survives_trash_stale_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Самоуборка упала — проба живёт дальше (ждёт свой срок), служба не сдаётся."""
    env = _fast(Env(tmp_path))
    calls = {"n": 0}

    async def boom() -> int | None:
        calls["n"] += 1
        raise RuntimeError("синтетический сбой корзины")

    monkeypatch.setattr(env.service, "trash_stale", boom)
    asyncio.run(_run_for(env, 0.3))
    assert calls["n"] == 1  # после сбоя — обычный сон пробы, а не повтор каждые 2 с


# --- диск полон в базе ---


DB_FULL = "database or disk is full"


def test_sqlite_full_outside_step_pauses_queue_disk_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SQLite «disk is full» в цикле исполнителя — пауза очереди DISK_FULL и alert; причину паузы база не принимает
    (тот же диск) — она держится в памяти службы, исполнитель больше не сбоит и не выходит."""
    env = _fast(Env(tmp_path))
    job = env.add()
    real_pick = env.service._pick  # pyright: ignore[reportPrivateUsage]
    fired = {"n": 0}

    def pick(resource: str | None) -> object:
        if resource == "net" and not fired["n"]:
            fired["n"] += 1
            raise sqlite3.OperationalError(DB_FULL)
        return real_pick(resource)

    def queue_set(key: str, value: object) -> None:
        raise sqlite3.OperationalError(DB_FULL)

    monkeypatch.setattr(env.service, "_pick", pick)
    monkeypatch.setattr(env.store, "queue_set", queue_set)
    asyncio.run(_run_for(env, 0.3))
    assert env.service.queue_view()["pause_reasons"] == ["DISK_FULL"]
    assert [(a["level"], a["code"]) for a in env.alerts()] == [("critical", "DISK_FULL")]
    assert env.job(job.id).state is S.QUEUED  # очередь стоит
    env.service.resume(None)  # место освободили — снятие паузы снимает и причину в памяти
    assert env.service.queue_view()["pause_reasons"] == []


def test_sqlite_full_inside_step_is_disk_full(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.fakes.fail["audio"] = [sqlite3.OperationalError(DB_FULL)]
    job = env.add()
    env.drain()
    assert env.service.queue_view()["pause_reasons"] == ["DISK_FULL"]
    assert env.job(job.id).error_code == E.DISK_FULL


# --- один путь смены состояния ---


def test_state_changes_only_in_apply() -> None:
    """`state=` в службе (все модули `app/`) — только в `_apply`: все переходы проверяются таблицей `core/states.py`
    и пишутся CAS."""
    trees = [ast.parse(p.read_text(encoding="utf-8")) for p in APP_PY]
    owners: list[str] = []
    for fn in (node for tree in trees for node in ast.walk(tree)):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and any(k.arg == "state" for k in node.keywords):
                owners.append(fn.name)  # noqa: PERF401 — вложенный обход, список по условию
    assert owners == ["_apply"]


def test_redo_of_done_goes_through_transition_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`add --again` переводит готовое в cancelled через `transition()`, а не мимо таблицы."""
    env = Env(tmp_path)
    first = env.add()
    env.drain()
    seen: list[tuple[State, State]] = []
    real = service_mod.transition

    def spy(src: State, dst: State) -> State:
        seen.append((src, dst))
        return real(src, dst)

    monkeypatch.setattr(service_mod, "transition", spy)
    again, existing = asyncio.run(env.service.add(URL, Options(again=True)))
    assert not existing and again.id != first.id
    assert seen == [(S.DONE, S.CANCELLED)]


# --- прерванный шаг ---


class _PausableFetcher(FakeFetcher):
    """Первое скачивание ждёт, пока тест поставит задание на паузу и снимет её, и выходит как `proc.run`:
    увидел `ctx.cancelled()` — `StepInterrupted`."""

    def __init__(self, f: Fakes) -> None:
        super().__init__(f)
        self.entered = threading.Event()
        self.release = threading.Event()
        self.first = True

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path:
        if self.first:
            self.first = False
            self.entered.set()
            assert self.release.wait(10)
            if ctx.cancelled():
                raise StepInterrupted("синтетический yt-dlp: шаг прерван")
        return super().fetch(source, dest_dir, ctx, frames, keep_media)


def test_pause_resume_during_step_does_not_count_attempt(tmp_path: Path) -> None:
    """Пауза → снятие во время шага: шаг прерван, но не засчитан — ни попытки, ни FAILED; потом проходит заново."""
    env = Env(tmp_path)
    fetcher = _PausableFetcher(env.fakes)
    env.service.ports = replace(env.fakes.ports, fetcher=fetcher)

    async def go() -> int:
        job, _ = await env.service.add(URL, Options(frames="none"))
        task = asyncio.create_task(env.service.drain())
        await wait_for(fetcher.entered.is_set)
        env.service.pause(job.id)
        env.service.resume(job.id)
        assert env.job(job.id).state is S.FETCHING
        fetcher.release.set()
        await task
        return job.id

    job_id = asyncio.run(go())
    done = env.job(job_id)
    assert done.state is S.DONE, (done.error_code, done.error_message)
    attempts = env.store.attempts(job_id)
    assert all(a.ok for a in attempts), [(a.step, a.code) for a in attempts]
    assert [a.step for a in attempts].count(S.FETCHING) == 1


def test_step_result_after_pause_resume_is_not_written(tmp_path: Path) -> None:
    """Пауза → снятие, пока шаг шёл, и шаг всё-таки удался: состояние то же, а версия строки (`rev`) другая — итог
    шага не пишется, попытки нет. Файл шага остался: шаг пройдёт заново и пропустится."""
    env = Env(tmp_path)
    job = env.add(frames="none")

    async def go() -> None:
        picked = env.service._pick(None)  # pyright: ignore[reportPrivateUsage]
        assert picked is not None
        started, step = picked
        env.service.pause(job.id)
        env.service.resume(job.id)
        assert env.job(job.id).state is step is S.PROBING
        env.service._running.pop(job.id)  # pyright: ignore[reportPrivateUsage]
        env.service._succeed(started, step, env.service.iso(), Outcome(S.SUBTITLES))  # pyright: ignore[reportPrivateUsage]

    asyncio.run(go())
    assert env.job(job.id).state is S.PROBING
    assert env.store.attempts(job.id) == []
    env.drain()
    assert env.job(job.id).state is S.DONE


def test_interrupt_without_pause_is_internal_failure(tmp_path: Path) -> None:
    """`StepInterrupted` без паузы и отмены — ошибка адаптера: INTERNAL с повтором, а не вечный круг того же шага."""
    env = Env(tmp_path)
    env.fakes.fail["probe"] = [StepInterrupted("ложное прерывание")]
    job = env.add()
    env.drain()
    assert env.job(job.id).state is S.DONE
    [failed] = [a for a in env.store.attempts(job.id) if not a.ok]
    assert failed.code == E.INTERNAL


def test_attempt_written_only_after_transition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Задание ушло из шага, пока он шёл (CAS не прошёл), — строки попытки нет: ни удачной, ни с ошибкой."""
    env = Env(tmp_path)
    job = env.add()
    real_update = env.store.update

    def update(job_id: int, expect: State, now: str, *, rev: int | None = None, **fields: object) -> object:
        if expect is S.PROBING:
            return None  # как будто задание отменили между концом шага и записью
        return real_update(job_id, expect, now, rev=rev, **fields)

    monkeypatch.setattr(env.store, "update", update)
    env.drain(max_steps=1)
    assert env.store.attempts(job.id) == []
    env.fakes.fail["probe"] = [RuntimeError("сбой")]
    env.drain(max_steps=1)
    assert env.store.attempts(job.id) == []


# --- папка результата ---


def _out(env: Env, job_id: int) -> Path:
    done = env.job(job_id)
    assert done.state is S.DONE, (done.error_code, done.error_message)
    assert done.result_dir
    return Path(done.result_dir)


def test_same_title_other_record_gets_numbered_folder(tmp_path: Path) -> None:
    """Две разные записи с одним названием в один день — две папки: «… (2)», а не перезапись чужого результата."""
    env = Env(tmp_path)
    a = env.add(frames="none")
    env.drain()
    b = env.add("https://youtu.be/ZZZZZZZZZZZ", frames="none")
    env.drain()
    out_a, out_b = _out(env, a.id), _out(env, b.id)
    assert out_b == out_a.with_name(f"{out_a.name} (2)")
    assert json.loads((out_a / "meta.json").read_text(encoding="utf-8"))["source"]["id"] == "AbCdEfGhI_-"
    assert json.loads((out_b / "meta.json").read_text(encoding="utf-8"))["source"]["id"] == "ZZZZZZZZZZZ"


def test_same_record_again_overwrites_own_folder(tmp_path: Path) -> None:
    env = Env(tmp_path)
    a = env.add(frames="none")
    env.drain()
    first = _out(env, a.id)
    again, _ = asyncio.run(env.service.add(URL, Options(again=True, frames="none")))
    env.drain()
    assert _out(env, again.id) == first
    assert len(list(env.paths.out_root.iterdir())) == 1


def test_folder_without_meta_is_not_ours(tmp_path: Path) -> None:
    """Папка с тем же именем, но без meta.json (владелец сделал сам) — не трогаем, берём «(2)»."""
    env = Env(tmp_path)
    job = env.add(frames="none")
    name = jobkey.result_folder_name(job.created[:10], "Синтетическая лекция")
    mine = env.paths.out_root / name
    mine.mkdir(parents=True)
    (mine / "заметки.txt").write_text("своё", encoding="utf-8")
    env.drain()
    assert _out(env, job.id) == mine.with_name(f"{name} (2)")
    assert (mine / "заметки.txt").read_text(encoding="utf-8") == "своё"
    assert not (mine / "meta.json").exists()


# --- keep_media: падение в уборке после удаления медиа ---


def test_keep_media_crash_after_media_deleted_still_done(tmp_path: Path) -> None:
    """Уборка положила запись в результат, удалила рабочие media.* и упала до записи done: повтор уборки не
    уходит в dead из-за «нет media.*» — запись уже в результате, хеш из её meta.json."""
    first = Env(tmp_path, store=CrashingStore(Paths(tmp_path / "home", tmp_path / "out").db, len(MAIN_STEPS)))
    job = first.add(keep_media=True)
    with pytest.raises(Crash):
        first.drain()
    assert first.job(job.id).state is S.CLEANING
    assert not list(first.paths.job_dir(job.id).glob("media.*"))  # рабочее медиа уже удалено
    first.store.close()
    second = Env(tmp_path)
    second.drain()
    out = _out(second, job.id)
    assert (out / "media.mp4").read_bytes() == b"synthetic media"
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    assert isinstance(meta.get("sha256"), str) and meta["sha256"]
    assert len(list(second.paths.out_root.iterdir())) == 1  # своя папка, а не «(2)»


def test_keep_media_without_any_media_is_internal(tmp_path: Path) -> None:
    """Медиа нет ни в работе, ни в результате — честная ошибка, а не пустой результат."""
    env = Env(tmp_path, store=CrashingStore(Paths(tmp_path / "home", tmp_path / "out").db, len(MAIN_STEPS)))
    job = env.add(keep_media=True)
    with pytest.raises(Crash):
        env.drain()
    out = env.paths.out_root
    for f in out.rglob("media.*"):
        f.unlink()
    env.store.close()
    second = Env(tmp_path)
    second.drain()
    failed = second.job(job.id)
    assert failed.state is not S.DONE
    assert failed.error_code == E.INTERNAL
