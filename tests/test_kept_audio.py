"""Звук заданий с пометкой «проверьте»: хранение 30 дней и удаление (app/kept_audio.py, ADR 0011, дополнение)."""

import asyncio
import contextlib
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from fakes import Fakes
from test_quality_gaps import LAST_FIVE, said
from test_service import Env

from media_transcribe.app import kept_audio
from media_transcribe.cli import format_show
from media_transcribe.core.states import State

DAY = 86400.0


def make(tmp_path: Path, *, warned: bool = True, frames: str = "slides") -> tuple[Env, int, list[float]]:
    """Готовое задание с пропуском речи (или без) и часы службы, которые двигает тест."""
    words = LAST_FIVE if warned else said((0, 25))
    fakes = Fakes(words={"language": "ru", "speakers": {}, **words}, audio_seconds=25.0, speech=[(0.0, 25.0)])
    env = Env(tmp_path, fakes)
    now = [1_800_000_000.0]
    env.service._clock = lambda: now[0]  # pyright: ignore[reportPrivateUsage]
    job = env.add(frames=frames)
    env.drain()
    assert env.job(job.id).state is State.DONE
    return env, job.id, now


def kept(env: Env, job_id: int) -> dict[str, Any] | None:
    return cast("dict[str, Any] | None", env.service.job_view(env.job(job_id))["kept_audio"])


def test_warned_job_keeps_audio_and_shows_until(tmp_path: Path) -> None:
    env, job_id, now = make(tmp_path)
    d = env.paths.job_dir(job_id)
    assert (d / "audio.mp3").is_file() and not list(d.glob("media.*"))
    view = kept(env, job_id)
    assert view is not None
    assert view == {"path": str(d / "audio.mp3"), "until": env.service.iso(now[0] + 30 * DAY)}
    shown = asyncio.run(env.service.show(job_id, None))
    assert shown["job"]["kept_audio"] == view
    until = datetime.fromisoformat(view["until"]).astimezone().strftime("%d.%m.%Y")
    assert f"звук сохранён до {until}: {view['path']}" in format_show(shown)


def test_job_without_warnings_deletes_audio_at_once(tmp_path: Path) -> None:
    env, job_id, _ = make(tmp_path, warned=False)
    d = env.paths.job_dir(job_id)
    assert not (d / "audio.mp3").exists() and not (d / kept_audio.MARK).exists()
    assert kept(env, job_id) is None
    assert "звук сохранён" not in format_show(asyncio.run(env.service.show(job_id, None)))


def test_audio_is_purged_after_30_days(tmp_path: Path) -> None:
    env, job_id, now = make(tmp_path)
    d = env.paths.job_dir(job_id)
    now[0] += 30 * DAY - 1
    env.service.purge_audio()
    assert (d / "audio.mp3").is_file() and kept(env, job_id) is not None
    now[0] += 2
    env.events.clear()
    env.service.purge_audio()
    assert not (d / "audio.mp3").exists() and not (d / kept_audio.MARK).exists()
    assert kept(env, job_id) is None and (d / "words.json").is_file()
    assert [e for e, data in env.events if data.get("id") == job_id] == ["job.updated"]


def test_service_purges_on_start(tmp_path: Path) -> None:
    env, job_id, now = make(tmp_path)
    audio = env.paths.job_dir(job_id) / "audio.mp3"
    now[0] += 31 * DAY

    async def start() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(env.service.run(stop))
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(5):
                while audio.exists():  # noqa: ASYNC110 — служба события об уборке здесь не даёт: ждём файл
                    await asyncio.sleep(0.01)
        stop.set()
        await task

    asyncio.run(start())
    assert not audio.exists()


def test_again_reuses_kept_audio_without_download(tmp_path: Path) -> None:
    env, old, now = make(tmp_path, frames="none")
    assert env.fakes.calls["fetch"] == 1
    new = env.add(frames="none", again=True)
    env.drain()
    assert new.id != old and env.job(new.id).state is State.DONE
    assert env.fakes.calls["fetch"] == 1 and env.fakes.calls["audio"] == 1
    assert kept(env, old) is not None and kept(env, new.id) is not None  # прежний — до своего срока
    now[0] += 31 * DAY
    env.service.purge_audio()
    env.add(frames="none", again=True)
    env.drain()
    assert env.fakes.calls["fetch"] == 2  # срок вышел — запись скачивается заново


def test_again_downloads_when_frames_are_needed(tmp_path: Path) -> None:
    env, _, _ = make(tmp_path)
    env.add(again=True)
    env.drain()
    assert env.fakes.calls["fetch"] == 2


def test_forget_removes_kept_audio(tmp_path: Path) -> None:
    env, job_id, _ = make(tmp_path)
    asyncio.run(env.service.forget(job_id))
    assert not env.paths.job_dir(job_id).exists()
