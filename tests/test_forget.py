"""`forget`: убрать завершённое задание из списка и базы; папка результата и встречи Krisp не страдают."""

import asyncio
import json
from pathlib import Path

import pytest
from fakes import Fakes
from test_service import Env
from test_trash_dead import _dead, _krisp  # pyright: ignore[reportPrivateUsage]

from media_transcribe.app.ports import Attempt, Options
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError
from media_transcribe.core.states import State

S = State


def _done(env: Env) -> int:
    job = env.add()
    env.drain()
    assert env.job(job.id).state is S.DONE
    return job.id


def test_forget_done_keeps_result_folder_and_removes_from_list_and_base(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job_id = _done(env)
    result = Path(env.job(job_id).result_dir or "")
    assert (result / "transcript.md").is_file() and env.store.attempts(job_id)
    asyncio.run(env.service.forget(job_id))
    assert env.store.get(job_id) is None
    assert env.store.attempts(job_id) == []  # попытки уходят каскадом
    assert job_id not in [j["id"] for j in env.service.status()["jobs"]]  # type: ignore[union-attr]
    assert (result / "transcript.md").is_file() and (result / "meta.json").is_file()  # результат цел
    assert not env.paths.job_dir(job_id).exists()  # рабочая папка службы убрана
    assert ("job.removed", {"id": job_id}) in env.events


def test_forget_done_after_trash_is_allowed_with_krisp_json_trashed(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job_id = _done(env)
    flags = json.loads((env.paths.job_dir(job_id) / "krisp.json").read_text(encoding="utf-8"))["meetings"]
    assert [m["trashed"] for m in flags] == [True]
    asyncio.run(env.service.forget(job_id))
    assert env.store.get(job_id) is None


@pytest.mark.parametrize("state", [S.DEAD, S.CANCELLED])
def test_forget_dead_and_cancelled_without_meetings(tmp_path: Path, state: State) -> None:
    env = Env(tmp_path)
    job = _dead(env, ("m1",), state=state)
    d = env.paths.job_dir(job.id)
    (d / "krisp.json").write_text(
        json.dumps({"pieces": 1, "meetings": [{"n": 1, "start": 0.0, "meeting_id": "m1", "trashed": True}]}),
        encoding="utf-8",
    )
    asyncio.run(env.service.forget(job.id))
    assert env.store.get(job.id) is None and not d.exists()


@pytest.mark.parametrize("state", [S.DEAD, S.CANCELLED])
def test_forget_refuses_when_meetings_not_trashed_yet(tmp_path: Path, state: State) -> None:
    env = Env(tmp_path)
    job = _dead(env, ("m1", "m2"), state=state)
    with pytest.raises(MTError) as e:
        asyncio.run(env.service.forget(job.id))
    assert e.value.code == E.BAD_REQUEST and "сначала уборка" in e.value.message
    assert env.job(job.id).state is state  # задание и папка на месте
    assert (env.paths.job_dir(job.id) / "krisp.json").is_file()
    assert env.fakes.trashed == []  # forget сам в корзину не ходит


def test_forget_refuses_partly_trashed(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = env.add()
    env.store.update(job.id, S.QUEUED, "2026-12-01T00:00:00+00:00", state=S.DEAD)
    _krisp(env, job, ("m1", "m2"), trashed=(True, False))
    with pytest.raises(MTError) as e:
        asyncio.run(env.service.forget(job.id))
    assert e.value.code == E.BAD_REQUEST


def test_forget_refuses_queued_running_paused_failed(tmp_path: Path) -> None:
    env = Env(tmp_path)
    for state in (S.QUEUED, S.PAUSED, S.FAILED, S.FETCHING):
        job = env.add(f"https://www.youtube.com/watch?v=AbCdEfGh{len(env.store.recent(99)):03d}")
        if state is not S.QUEUED:
            env.store.update(job.id, S.QUEUED, "2026-12-01T00:00:00+00:00", state=state)
        with pytest.raises(MTError) as e:
            asyncio.run(env.service.forget(job.id))
        assert e.value.code == E.BAD_REQUEST, state
        assert env.job(job.id).state is state


def test_forget_refuses_job_still_running(tmp_path: Path) -> None:
    """Отменённое на ходу задание, пока шаг не остановился, ещё в `_running`: убирать рано."""
    env = Env(tmp_path)
    job = env.add()
    env.store.update(job.id, S.QUEUED, "2026-12-01T00:00:00+00:00", state=S.CANCELLED)
    env.service._running[job.id] = object()  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    with pytest.raises(MTError) as e:
        asyncio.run(env.service.forget(job.id))
    assert e.value.code == E.BAD_REQUEST
    assert env.store.get(job.id) is not None


def test_forget_unknown_job_is_not_found(tmp_path: Path) -> None:
    with pytest.raises(MTError) as e:
        asyncio.run(Env(tmp_path).service.forget(999))
    assert e.value.code == E.NOT_FOUND


def test_forgotten_key_can_be_added_again_with_new_number(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job_id = _done(env)
    asyncio.run(env.service.forget(job_id))
    again, existing = asyncio.run(env.service.add("https://youtu.be/AbCdEfGhI_-", Options()))
    # Ключ (тот же URL) свободен, а номер удалённого задания заново не выдаётся.
    assert not existing and again.state is S.QUEUED
    assert again.id > job_id


def test_store_delete_is_guarded_by_state(tmp_path: Path) -> None:
    env = Env(tmp_path, Fakes())
    job = env.add()
    env.store.add_attempt(Attempt(job.id, S.PROBING, 1, "a", "b", True, None, None, None))
    assert env.store.delete(job.id, S.DONE) is False  # состояние другое — ничего не удалено
    assert env.store.get(job.id) is not None and len(env.store.attempts(job.id)) == 1
    assert env.store.delete(job.id, S.QUEUED) is True
    assert env.store.get(job.id) is None and env.store.attempts(job.id) == []


def test_job_view_duration_for_done_comes_from_job_files(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job_id = _done(env)
    view = env.service.job_view(env.job(job_id))
    assert view["duration"] == 3.0  # длительность, что вернул probe, из audio.json/meta.json задания


def test_job_view_duration_falls_back_to_result_meta_and_none_otherwise(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job_id = _done(env)
    d = env.paths.job_dir(job_id)
    for name in ("audio.json", "meta.json"):
        (d / name).unlink()
    env.service._durations.clear()  # pyright: ignore[reportPrivateUsage]
    assert env.service.job_view(env.job(job_id))["duration"] == 3.0  # из meta.json папки результата
    queued = env.add("https://youtu.be/ZzZzZzZzZzZ")
    assert env.service.job_view(queued)["duration"] is None
    (Path(env.job(job_id).result_dir or "") / "meta.json").write_text("{}", encoding="utf-8")
    env.service._durations.clear()  # pyright: ignore[reportPrivateUsage]
    assert env.service.job_view(env.job(job_id))["duration"] is None
