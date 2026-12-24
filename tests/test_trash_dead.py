"""Корзина встреч заданий, что не дошли до done: отмена — сразу, dead и cancelled — через 7 дней (самоуборка)."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes import Fakes, wait_for
from test_service import STEPS, Env

from media_transcribe.app.ports import Job
from media_transcribe.app.service import DEAD_TRASH_AFTER
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError
from media_transcribe.core.states import State

S = State
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat()


def _krisp(env: Env, job: Job, ids: tuple[str, ...], trashed: tuple[bool, ...] | None = None) -> Path:
    d = env.paths.job_dir(job.id)
    d.mkdir(parents=True, exist_ok=True)
    flags = trashed or tuple(False for _ in ids)
    meetings = [
        {"n": i + 1, "start": 0.0, "meeting_id": m, "trashed": t}
        for i, (m, t) in enumerate(zip(ids, flags, strict=True))
    ]
    (d / "krisp.json").write_text(json.dumps({"pieces": len(ids), "meetings": meetings}), encoding="utf-8")
    (d / "audio.mp3").write_bytes(b"x")
    return d


def _flags(env: Env, job: Job) -> list[bool]:
    data = json.loads((env.paths.job_dir(job.id) / "krisp.json").read_text(encoding="utf-8"))
    return [m["trashed"] for m in data["meetings"]]


def _dead(env: Env, ids: tuple[str, ...], days_ago: float = 0.0, state: State = S.DEAD) -> Job:
    job = env.add(f"https://www.youtube.com/watch?v=AbCdEfGhI{len(env.store.recent(99)):02d}")
    env.store.update(job.id, S.QUEUED, _iso(days_ago), state=state)
    _krisp(env, job, ids)
    env.service._clock = NOW.timestamp  # pyright: ignore[reportPrivateUsage]
    return env.job(job.id)


def test_cancel_dead_trashes_all_meetings_without_quality(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = _dead(env, ("m1", "m2"))  # quality.json нет — страж качества здесь не нужен
    asyncio.run(env.service.cancel(job.id, delete_files=False))
    assert env.job(job.id).state is S.CANCELLED
    assert env.fakes.trashed == ["m1", "m2"]
    assert _flags(env, job) == [True, True]


def test_cancel_with_files_trashes_before_deleting_folder(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = _dead(env, ("m1",))
    asyncio.run(env.service.cancel(job.id, delete_files=True))
    assert env.fakes.trashed == ["m1"]
    assert not env.paths.job_dir(job.id).exists()


def test_cancel_trash_error_keeps_job_cancelled_and_meeting_untrashed(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = _dead(env, ("m1", "m2"))
    env.fakes.fail["trash"] = [MTError(E.NO_BRIDGE, "моста нет"), None]
    asyncio.run(env.service.cancel(job.id, delete_files=False))
    assert env.job(job.id).state is S.CANCELLED
    assert env.fakes.trashed == ["m2"]  # ошибка одной встречи не мешает другой
    assert _flags(env, job) == [False, True]
    assert [a["code"] for a in env.alerts()] == [E.NO_BRIDGE]


def test_cancel_with_files_and_trash_error_keeps_krisp_json_then_selfclean_removes_folder(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = _dead(env, ("m1",))
    env.fakes.fail["trash"] = [MTError(E.NO_BRIDGE, "моста нет")]
    asyncio.run(env.service.cancel(job.id, delete_files=True))
    d = env.paths.job_dir(job.id)
    assert (d / "krisp.json").is_file() and not (d / "audio.mp3").exists()
    env.store.update(job.id, S.CANCELLED, _iso(8))
    assert asyncio.run(env.service.trash_stale()) == job.id
    assert env.fakes.trashed == ["m1"]
    assert not d.exists()  # остаток отмены с удалением файлов убран после корзины


def test_cancel_running_job_trashes_after_step_stops(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = env.add()
    order: list[str] = []
    ports = env.fakes.ports
    real_upload = ports.transcriber.upload

    async def go() -> None:
        loop = asyncio.get_running_loop()

        class Hooked:
            def upload(self, audio: Path, name: str, language: str, ctx: object) -> str:
                mid = real_upload(audio, name, language, ctx)  # pyright: ignore[reportArgumentType]
                asyncio.run_coroutine_threadsafe(env.service.cancel(job.id, delete_files=False), loop).result()
                order.append("cancelled")
                assert env.fakes.trashed == []  # шаг ещё идёт — корзины нет
                return mid

            configured = ports.transcriber.configured
            wait = ports.transcriber.wait
            words = ports.transcriber.words

        env.service.ports = replace(ports, transcriber=Hooked())
        await env.service.drain(max_steps=STEPS.index(S.UPLOADING) + 1)

    asyncio.run(go())
    assert order == ["cancelled"]
    assert env.job(job.id).state is S.CANCELLED
    assert env.fakes.trashed == ["meeting-1"]
    assert _flags(env, job) == [True]


@pytest.mark.parametrize(("days", "expected"), [(8, ["m1"]), (6, [])])
def test_selfclean_waits_seven_days(tmp_path: Path, days: int, expected: list[str]) -> None:
    env = Env(tmp_path)
    job = _dead(env, ("m1",), days_ago=days)
    assert asyncio.run(env.service.trash_stale()) == (job.id if expected else None)
    assert env.fakes.trashed == expected
    assert DEAD_TRASH_AFTER == 7 * 86400


def test_selfclean_cancelled_old_and_skips_done_and_trashed(tmp_path: Path) -> None:
    env = Env(tmp_path)
    cancelled = _dead(env, ("c1",), days_ago=9, state=S.CANCELLED)
    done = _dead(env, ("d1",), days_ago=30, state=S.DONE)
    trashed = _dead(env, ("t1",), days_ago=30)
    _krisp(env, trashed, ("t1",), (True,))
    assert asyncio.run(env.service.trash_stale()) == cancelled.id
    assert asyncio.run(env.service.trash_stale()) is None  # done и уже убранное не трогаются
    assert env.fakes.trashed == ["c1"]
    assert _flags(env, done) == [False]
    assert (env.paths.job_dir(cancelled.id) / "krisp.json").is_file()  # не отменяли с удалением — папка цела


def test_selfclean_dead_without_krisp_json_does_nothing(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = _dead(env, ("m1",), days_ago=10)
    (env.paths.job_dir(job.id) / "krisp.json").unlink()
    assert asyncio.run(env.service.trash_stale()) is None
    assert env.fakes.trashed == []


def test_selfclean_error_does_not_raise_and_retries_later(tmp_path: Path) -> None:
    env = Env(tmp_path)
    first = _dead(env, ("m1",), days_ago=10)
    second = _dead(env, ("m2",), days_ago=9)
    env.fakes.fail["trash"] = [MTError(E.NO_BRIDGE, "моста нет")]
    assert asyncio.run(env.service.trash_stale()) == first.id
    assert _flags(env, first) == [False]
    assert [a["code"] for a in env.alerts()] == [E.NO_BRIDGE]
    assert asyncio.run(env.service.trash_stale()) == second.id  # упавшее ждёт час, очередь не стоит
    assert env.fakes.trashed == ["m2"]
    env.service._clock = lambda: NOW.timestamp() + 3601  # pyright: ignore[reportPrivateUsage]
    assert asyncio.run(env.service.trash_stale()) == first.id
    assert _flags(env, first) == [True]


def test_selfclean_runs_in_prober_loop(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = _dead(env, ("m1",), days_ago=10)

    async def go() -> None:
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.3, stop.set)
        await env.service.run(stop)

    asyncio.run(go())
    assert _flags(env, job) == [True]


def test_quality_guard_still_holds_on_done_path(tmp_path: Path) -> None:
    env = Env(tmp_path, Fakes())
    job = env.add()
    env.drain(max_steps=len(STEPS) - 2)  # без шага transcribing_local
    d = env.paths.job_dir(job.id)
    (d / "quality.json").write_text(json.dumps({"ok": False}), encoding="utf-8")
    env.drain()
    assert env.job(job.id).error_code == E.QUALITY
    assert env.fakes.trashed == []


class _SpaceOps:
    def __init__(self) -> None:
        self.calls = 0

    def probe(self, meeting_id: str) -> dict[str, object]:
        return {"ok": True}

    def space(self, limit_bytes: int | None) -> dict[str, object]:
        self.calls += 1
        return {"used_bytes": 1, "meetings": 1}


def test_cancel_and_selfclean_refresh_krisp_space(tmp_path: Path) -> None:
    """После корзины место в Krisp замеряется вне очереди (кэш `krisp_space`)."""
    ops = _SpaceOps()
    env = Env(tmp_path, Fakes(krisp=ops))  # pyright: ignore[reportArgumentType]
    job = _dead(env, ("m1",))

    async def cancel() -> None:
        await env.service.cancel(job.id, delete_files=False)
        await wait_for(lambda: ops.calls == 1)

    asyncio.run(cancel())
    assert ops.calls == 1
    old = _dead(env, ("m2",), days_ago=10)

    async def clean() -> None:
        assert await env.service.trash_stale() == old.id
        await wait_for(lambda: ops.calls == 2)

    asyncio.run(clean())
    assert ops.calls == 2
