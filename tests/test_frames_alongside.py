"""Кадры рядом с Krisp и пауза по питанию/нагреву (ревью 10.12, группа Д; docs/architecture.md, «Кадры рядом с
Krisp», «Нагрузка»). Подделки — tests/fakes.py, записи синтетические."""

import asyncio
import threading
from dataclasses import replace
from pathlib import Path

from fakes import FakeAudio, FakeFrames, Fakes, FakeTranscriber, wait_for
from test_service import URL, Env

from media_transcribe.app.ports import Options, StepContext
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError, StepInterrupted
from media_transcribe.core.states import State

S = State


class Gate:
    """Шаг подделки, который ждёт `release` и слышит отмену: вход и выход — с отметкой времени."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.stopped = threading.Event()
        self.inside = 0
        self.lock = threading.Lock()

    def hold(self, ctx: StepContext) -> None:
        with self.lock:
            self.inside += 1
        self.entered.set()
        try:
            while not self.release.wait(0.005):
                if ctx.cancelled():
                    self.stopped.set()
                    raise StepInterrupted("синтетический шаг: прерван")
        finally:
            with self.lock:
                self.inside -= 1


class GatedFrames(FakeFrames):
    def __init__(self, f: Fakes, gate: Gate) -> None:
        super().__init__(f)
        self.gate = gate

    def extract(self, media: Path, dest_dir: Path, mode: str, every: int | None, ctx: StepContext) -> None:
        ctx.progress(0.25, "Кадры: нарезаю")
        self.gate.hold(ctx)
        super().extract(media, dest_dir, mode, every, ctx)


class GatedWait(FakeTranscriber):
    def __init__(self, f: Fakes, gate: Gate) -> None:
        super().__init__(f)
        self.gate = gate

    def wait(self, meeting_id: str, ctx: StepContext) -> None:
        self.gate.hold(ctx)
        super().wait(meeting_id, ctx)


class GatedAudio(FakeAudio):
    def __init__(self, f: Fakes, gate: Gate) -> None:
        super().__init__(f)
        self.gate = gate

    def extract(self, media: Path, dest: Path, ctx: StepContext) -> None:
        self.gate.hold(ctx)
        super().extract(media, dest, ctx)


def _gated(tmp_path: Path) -> tuple[Env, Gate, Gate]:
    env = Env(tmp_path)
    frames, krisp = Gate(), Gate()
    env.service.ports = replace(
        env.fakes.ports, frames=GatedFrames(env.fakes, frames), transcriber=GatedWait(env.fakes, krisp)
    )
    return env, frames, krisp


async def _start(env: Env) -> tuple[int, asyncio.Event, asyncio.Task[None]]:
    job, _ = await env.service.add(URL, Options())
    stop = asyncio.Event()
    return job.id, stop, asyncio.create_task(env.service.run(stop))


def _view(env: Env, job_id: int) -> dict[str, object]:
    return env.service.job_view(env.job(job_id))


def test_frames_overlap_krisp_wait_and_verifying_waits(tmp_path: Path) -> None:
    """Кадры идут, пока Krisp расшифровывает: обе части внутри одновременно. Krisp кончил раньше — проверка
    качества ждёт кадров, строка задания показывает их ход; кадры готовы — задание доходит до done."""
    env, frames, krisp = _gated(tmp_path)

    async def go() -> int:
        job_id, stop, task = await _start(env)
        await wait_for(lambda: frames.inside == 1 and krisp.inside == 1)  # перекрытие по времени
        view = _view(env, job_id)
        assert view["state"] == "transcribing"
        assert view["side"] == {"step": "frames", "progress": 0.25, "label": "Кадры: нарезаю"}
        assert env.service.queue_view()["running"] == 1  # одно задание, хоть частей и две
        krisp.release.set()
        await wait_for(lambda: env.job(job_id).state is S.VERIFYING)
        await asyncio.sleep(0.05)
        assert env.job(job_id).state is S.VERIFYING  # проверка качества не идёт без кадров
        waiting = _view(env, job_id)
        assert (waiting["step_label"], waiting["step_progress"]) == ("Кадры: нарезаю", 0.25)
        frames.release.set()
        await wait_for(lambda: env.job(job_id).state is S.DONE)
        assert _view(env, job_id)["side"] is None
        stop.set()
        await task
        return job_id

    job_id = asyncio.run(go())
    done = env.job(job_id)
    assert done.result_dir and (Path(done.result_dir) / "slides" / "slide_000010.jpg").is_file()
    assert env.fakes.calls["frames"] == 1 and env.fakes.calls["wait"] == 1
    attempts = env.store.attempts(job_id)
    assert all(a.ok for a in attempts) and [a.step for a in attempts].count(S.FRAMES) == 1


def test_cancel_during_overlap_stops_both_parts(tmp_path: Path) -> None:
    env, frames, krisp = _gated(tmp_path)

    async def go() -> int:
        job_id, stop, task = await _start(env)
        await wait_for(lambda: frames.inside == 1 and krisp.inside == 1)
        await env.service.cancel(job_id, delete_files=False)
        await wait_for(lambda: frames.stopped.is_set() and krisp.stopped.is_set())
        await wait_for(lambda: not env.service._busy(job_id))  # pyright: ignore[reportPrivateUsage]
        stop.set()
        await task
        return job_id

    job_id = asyncio.run(go())
    assert env.job(job_id).state is S.CANCELLED
    assert not env.paths.job_dir(job_id).joinpath("slides").exists()
    assert all(a.ok for a in env.store.attempts(job_id))  # прерванное не в счёт


def test_cancel_while_verifying_waits_stops_frames(tmp_path: Path) -> None:
    """Krisp кончил, идут только кадры (`verifying` ждёт): отмена останавливает их сама, без основного шага."""
    env, frames, krisp = _gated(tmp_path)

    async def go() -> int:
        job_id, stop, task = await _start(env)
        krisp.release.set()
        await wait_for(lambda: env.job(job_id).state is S.VERIFYING and frames.inside == 1)
        await env.service.cancel(job_id, delete_files=False)
        await wait_for(frames.stopped.is_set)
        await wait_for(lambda: not env.service._busy(job_id))  # pyright: ignore[reportPrivateUsage]
        stop.set()
        await task
        return job_id

    job_id = asyncio.run(go())
    assert env.job(job_id).state is S.CANCELLED


def test_job_pause_during_overlap_stops_both_and_resume_continues(tmp_path: Path) -> None:
    env, frames, krisp = _gated(tmp_path)

    async def go() -> int:
        job_id, stop, task = await _start(env)
        await wait_for(lambda: frames.inside == 1 and krisp.inside == 1)
        env.service.pause(job_id)
        await wait_for(lambda: frames.stopped.is_set() and krisp.stopped.is_set())
        await wait_for(lambda: not env.service._busy(job_id))  # pyright: ignore[reportPrivateUsage]
        frames.release.set()
        krisp.release.set()
        env.service.resume(job_id)
        await wait_for(lambda: env.job(job_id).state is S.DONE)
        stop.set()
        await task
        return job_id

    job_id = asyncio.run(go())
    assert env.fakes.calls["frames"] == 1  # прерванный вызов подделка не считает: дошёл до конца только второй
    assert all(a.ok for a in env.store.attempts(job_id))


def test_side_failure_retries_from_frames_and_skips_done_krisp(tmp_path: Path) -> None:
    """Кадры упали с временной ошибкой, пока задание в шагах Krisp: задание — failed с шагом `frames`; повтор
    делает кадры и проходит загрузку и слова по готовым файлам (встреча та же, загрузки второй нет)."""
    env = Env(tmp_path)
    env.fakes.fail["frames"] = [MTError(E.NETWORK, "синтетический сбой кадров")]
    job = env.add()
    env.drain()
    done = env.job(job.id)
    assert done.state is S.DONE, (done.error_code, done.error_message)
    assert env.fakes.calls["frames"] == 2
    assert env.fakes.calls["upload"] == 1 and env.fakes.calls["words"] == 1
    [failed] = [a for a in env.store.attempts(job.id) if not a.ok]
    assert (failed.step, failed.code) == (S.FRAMES, E.NETWORK)


def test_side_permanent_failure_is_dead_with_frames_step(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.fakes.fail["frames"] = [MTError(E.BAD_REQUEST, "синтетический отказ режима")]
    job = env.add()
    env.drain()
    dead = env.job(job.id)
    assert (dead.state, dead.step, dead.error_code) == (S.DEAD, S.FRAMES, E.BAD_REQUEST)


def test_side_failure_stops_running_krisp_step(tmp_path: Path) -> None:
    """Кадры упали, пока шёл шаг Krisp: задание ушло в повтор кадров, шаг Krisp прерван и не засчитан."""
    env = Env(tmp_path)
    krisp = Gate()
    env.service.ports = replace(env.fakes.ports, transcriber=GatedWait(env.fakes, krisp))
    real = env.fakes.ports.frames
    entered = threading.Event()

    class FailingFrames:
        def extract(self, media: Path, dest_dir: Path, mode: str, every: int | None, ctx: StepContext) -> None:
            if entered.is_set():
                real.extract(media, dest_dir, mode, every, ctx)  # повтор — удачный
                return
            assert krisp.entered.wait(5)
            entered.set()
            raise MTError(E.NETWORK, "синтетический сбой кадров")

        def text(self, slides: Path) -> str:
            return ""

    env.service.ports = replace(env.service.ports, frames=FailingFrames())

    async def go() -> int:
        job_id, stop, task = await _start(env)
        await wait_for(krisp.stopped.is_set)
        assert entered.is_set()
        # Повтор (FAST — миллисекунды) уже мог начаться: задание снова в шагах Krisp; сбой — в строке попытки ниже.
        krisp.release.set()
        await wait_for(lambda: env.job(job_id).state is S.DONE)
        stop.set()
        await task
        return job_id

    job_id = asyncio.run(go())
    bad = [a for a in env.store.attempts(job_id) if not a.ok]
    assert [(a.step, a.code) for a in bad] == [(S.FRAMES, E.NETWORK)]  # прерванное ожидание Krisp не в счёт


def test_restart_during_side_frames_redoes_only_frames(tmp_path: Path) -> None:
    """Служба упала, пока шли кадры: `slides.part` убирается при старте, новая служба делает кадры заново, Krisp —
    по готовым файлам (без второй загрузки)."""

    class Boom(BaseException):
        pass

    first = Env(tmp_path)
    first.fakes.fail["frames"] = [Boom()]
    job = first.add()
    try:
        first.drain()
    except Boom:
        pass
    else:
        raise AssertionError("падение не дошло")
    d = first.paths.job_dir(job.id)
    assert (d / "slides.part").is_dir() and first.job(job.id).state in (
        S.UPLOADING,
        S.TRANSCRIBING,
        S.WORDS,
        S.VERIFYING,
    )
    first.store.close()
    second = Env(tmp_path)
    second.drain()
    assert second.job(job.id).state is S.DONE
    assert first.fakes.calls["upload"] + second.fakes.calls["upload"] == 1
    assert second.fakes.calls["frames"] == 1


def test_frames_none_and_audio_only_have_no_side(tmp_path: Path) -> None:
    for fakes, opts in ((Fakes(), {"frames": "none"}), (Fakes(has_video=False), {})):
        env = Env(tmp_path / str(len(opts)), fakes)
        job = env.add(**opts)
        env.drain()
        assert env.job(job.id).state is S.DONE
        assert env.fakes.calls["frames"] == 0


# --- пауза по питанию и нагреву ---


def test_power_pause_stops_running_audio_and_resumes(tmp_path: Path) -> None:
    """Энергосбережение во время звука: ffmpeg остановлен, как ручной паузой, — без попытки и без failed; состояние
    то же. Снятие причины — шаг заново и до done."""
    env = Env(tmp_path)
    gate = Gate()
    env.service.ports = replace(env.fakes.ports, audio=GatedAudio(env.fakes, gate))

    async def go() -> int:
        job_id, stop, task = await _start(env)
        await wait_for(lambda: gate.inside == 1)
        env.service.pause(None, "power")
        await wait_for(gate.stopped.is_set)
        await wait_for(lambda: not env.service._busy(job_id))  # pyright: ignore[reportPrivateUsage]
        assert env.job(job_id).state is S.AUDIO
        gate.release.set()
        await asyncio.sleep(0.05)
        assert env.job(job_id).state is S.AUDIO  # на паузе шаг не начинается заново
        env.service.resume(None, "power")
        await wait_for(lambda: env.job(job_id).state is S.DONE)
        stop.set()
        await task
        return job_id

    job_id = asyncio.run(go())
    attempts = env.store.attempts(job_id)
    assert all(a.ok for a in attempts) and [a.step for a in attempts].count(S.AUDIO) == 1


def test_thermal_pause_stops_side_frames_but_not_krisp_wait(tmp_path: Path) -> None:
    env, frames, krisp = _gated(tmp_path)

    async def go() -> int:
        job_id, stop, task = await _start(env)
        await wait_for(lambda: frames.inside == 1 and krisp.inside == 1)
        env.service.pause(None, "thermal")
        await wait_for(frames.stopped.is_set)
        await wait_for(lambda: _view(env, job_id)["side"] is None)
        assert krisp.inside == 1 and not krisp.stopped.is_set()  # ожидание Krisp — не нагрузка на Mac
        frames.release.set()
        krisp.release.set()
        await wait_for(lambda: env.job(job_id).state is S.WORDS)  # идущий шаг Krisp дошёл до конца
        await asyncio.sleep(0.05)
        assert env.job(job_id).state is S.WORDS and env.fakes.calls["frames"] == 0  # на паузе новое не начинается
        env.service.resume(None, "thermal")
        await wait_for(lambda: env.job(job_id).state is S.DONE)
        stop.set()
        await task
        return job_id

    job_id = asyncio.run(go())
    assert all(a.ok for a in env.store.attempts(job_id))


def test_user_queue_pause_does_not_stop_running_step(tmp_path: Path) -> None:
    """Ручная пауза очереди, как и раньше, только не даёт начать новое: идущий звук доходит до конца."""
    env = Env(tmp_path)
    gate = Gate()
    env.service.ports = replace(env.fakes.ports, audio=GatedAudio(env.fakes, gate))

    async def go() -> int:
        job_id, stop, task = await _start(env)
        await wait_for(lambda: gate.inside == 1)
        env.service.pause(None, "user")
        await asyncio.sleep(0.05)
        assert not gate.stopped.is_set()
        gate.release.set()
        await wait_for(lambda: env.job(job_id).state is S.UPLOADING)
        env.service.resume(None)
        await wait_for(lambda: env.job(job_id).state is S.DONE)
        stop.set()
        await task
        return job_id

    asyncio.run(go())
