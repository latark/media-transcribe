"""Движок расшифровки в службе (ADR 0009): выбор по настройке и заданию, отказ Krisp, ожидание памяти. Подделки."""

import asyncio
import json
import threading
from pathlib import Path
from typing import Any, cast

import pytest
from fakes import Fakes
from test_service import PROBE_MEETING, URL, Env, FakeKrispOps

from media_transcribe.app import jobfiles as F
from media_transcribe.app.steps import Steps
from media_transcribe.core import engine, terms
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError, OutOfMemory, StepInterrupted
from media_transcribe.core.states import State

S = State
G = engine.GB
OTHER = "https://youtu.be/ZZZZZZZZZZZ"


def local_env(tmp_path: Path, *, krisp: bool = True) -> Env:
    return Env(tmp_path, Fakes(local=True, krisp_configured=krisp))


def setting(env: Env, key: str, value: object) -> None:
    asyncio.run(env.service.settings_set(key, value))


def result(env: Env, job_id: int, name: str) -> dict[str, object]:
    out = env.job(job_id).result_dir
    assert out
    return json.loads((Path(out) / name).read_text(encoding="utf-8"))


def assert_local(env: Env, job_id: int, model: str = "parakeet") -> None:
    job = env.job(job_id)
    assert job.state is S.DONE, (job.state, job.error_code, job.error_message)
    words = result(env, job_id, "words.json")
    assert words["engine"] == model
    assert words["speakers"] == {"1": "Спикер 1"}
    assert [w["sp"] for w in words["words"]] == ["1", "1", "1"]  # pyright: ignore[reportGeneralTypeIssues, reportIndexIssue, reportUnknownVariableType]
    meta = result(env, job_id, "meta.json")
    assert (meta["engine"], meta["model"]) == ("local", model)
    assert (Path(str(job.result_dir)) / "transcript.md").is_file()


def test_auto_without_krisp_transcribes_on_mac(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    job = env.add()
    env.drain()
    assert_local(env, job.id)
    assert env.fakes.calls["upload"] == 0 and env.fakes.calls["trash"] == 0
    assert env.fakes.local_models == ["parakeet"]
    view = env.service.job_view(env.job(job.id))
    assert (view["engine"], view["model"], view["engine_fallback"]) == ("local", "parakeet", None)
    assert env.service.queue_view()["paused"] is False


def test_auto_with_krisp_keeps_krisp_path(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    job = env.add()
    env.drain()
    assert env.job(job.id).state is S.DONE
    assert env.fakes.calls["local"] == 0 and env.fakes.calls["upload"] == 1
    assert result(env, job.id, "meta.json")["engine"] == "krisp"
    assert env.service.job_view(env.job(job.id))["engine"] == "krisp"


def test_setting_local_and_model(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    setting(env, "engine", "local")
    setting(env, "local_model", "gigaam")
    job = env.add()
    env.drain()
    assert_local(env, job.id, "gigaam")
    assert env.fakes.calls["upload"] == 0
    # Звук на Mac не режется кусками Krisp: один кусок — сама запись.
    plan = (
        json.loads((env.paths.job_dir(job.id) / "audio.json").read_text(encoding="utf-8"))
        if (env.paths.job_dir(job.id) / "audio.json").is_file()
        else None
    )
    assert plan is None or len(plan["pieces"]) == 1


def test_job_override_beats_setting(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    a = env.add(engine="local")
    env.drain()
    assert_local(env, a.id)
    setting(env, "engine", "local")
    b = env.add(OTHER, engine="krisp")
    env.drain()
    assert env.job(b.id).state is S.DONE
    assert result(env, b.id, "meta.json")["engine"] == "krisp"
    assert env.fakes.calls["upload"] == 1


def test_bad_engine_option_rejected(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    with pytest.raises(MTError) as err:
        env.add(engine="whisper")
    assert err.value.code == E.BAD_REQUEST


@pytest.mark.parametrize(
    ("step", "code"),
    [
        ("upload", E.NOT_LOGGED_IN),
        ("upload", E.KRISP_NO_SPACE),
        ("upload", E.NO_BRIDGE),
        ("upload", E.WRONG_PROFILE),
        ("upload", E.KRISP_NOT_CONFIGURED),
        ("wait", E.NOT_LOGGED_IN),
        ("words", E.SHAPE),
    ],
)
def test_krisp_failure_falls_back_to_mac(tmp_path: Path, step: str, code: str) -> None:
    env = local_env(tmp_path)
    env.fakes.fail[step] = [MTError(code, "синтетический отказ")]
    job = env.add()
    env.drain()
    assert_local(env, job.id)
    fallback = result(env, job.id, "meta.json")["engine_fallback"]
    assert isinstance(fallback, dict)
    assert (fallback["from"], fallback["reason"], fallback["message"]) == ("krisp", code, "синтетический отказ")
    q = env.service.queue_view()
    assert q["paused"] is False  # не пауза очереди
    assert q["engine"]["krisp_down_until"] is not None
    [alert] = env.alerts()
    assert (alert["level"], alert["code"], alert["job"]) == ("warning", code, job.id)
    assert "на Mac" in alert["title"]
    view = env.service.job_view(env.job(job.id))
    assert view["engine_fallback"] == fallback
    show = asyncio.run(env.service.show(job.id, None))
    assert show["result"]["engine"] == "parakeet"
    assert show["result"]["engine_fallback"] == fallback
    [att] = [a for a in env.store.attempts(job.id) if not a.ok]
    assert att.code == code  # отказ записан попыткой шага Krisp


def test_fallback_trashes_uploaded_meetings_after_quality(tmp_path: Path) -> None:
    """Отказ после загрузки: встреча остаётся в `krisp.json` и уходит в корзину на уборке, после проверки качества
    расшифровки на Mac, — как у обычного задания."""
    env = local_env(tmp_path)
    env.fakes.fail["words"] = [MTError(E.SHAPE, "дерево слов не той формы")]
    job = env.add()
    env.drain()
    assert_local(env, job.id)
    d = env.paths.job_dir(job.id)
    assert len(env.fakes.trashed) == 1
    assert [m["trashed"] for m in F.meetings(d)] == [True]
    fallback = result(env, job.id, "meta.json")["engine_fallback"]
    assert isinstance(fallback, dict) and fallback["meetings_left"] == 1
    asyncio.run(env.service.forget(job.id))  # всё убрано — забыть можно


def test_fallback_meetings_left_when_trash_fails_go_to_selfclean(tmp_path: Path) -> None:
    """Krisp не отвечает и на уборке: задание готово, встречи ждут в `krisp.json`; `forget` отказывает, самоуборка
    убирает их сразу (без 7 суток), потом `forget` проходит."""
    env = local_env(tmp_path)
    env.fakes.fail["wait"] = [MTError(E.NO_BRIDGE, "нет моста")]
    env.fakes.fail["trash"] = [MTError(E.NO_BRIDGE, "нет моста")]
    job = env.add()
    env.drain()
    assert_local(env, job.id)
    d = env.paths.job_dir(job.id)
    assert env.fakes.trashed == [] and F.untrashed(d)
    with pytest.raises(MTError) as err:
        asyncio.run(env.service.forget(job.id))
    assert err.value.code == E.BAD_REQUEST
    assert asyncio.run(env.service.trash_stale()) == job.id
    assert len(env.fakes.trashed) == 1 and not F.untrashed(d)
    asyncio.run(env.service.forget(job.id))


def test_cleaning_trash_failure_of_plain_krisp_job_still_fails_step(tmp_path: Path) -> None:
    """Без отката на Mac сбой корзины на уборке — как раньше: шаг не проходит, встреча не брошена."""
    env = local_env(tmp_path)
    env.fakes.fail["trash"] = [MTError(E.NO_BRIDGE, "нет моста")]
    job = env.add()
    env.drain()
    assert env.job(job.id).state is not S.DONE
    assert F.untrashed(env.paths.job_dir(job.id))


def test_engine_conf_without_snapshot_is_error_not_auto(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    env.service._engine = None  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(MTError) as err:
        env.service.engine_conf()
    assert err.value.code == E.INTERNAL


def test_setting_change_swaps_snapshot_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Смена настройки: снимок заменяется целиком; не прочиталась база — остаётся прежний, а не `auto`."""
    env = local_env(tmp_path)
    setting(env, "engine", "local")
    assert env.service.engine_conf().mode == "local"
    assert env.service.krisp_failed(MTError(E.NO_BRIDGE, "нет моста")) is False  # local: не auto
    real = env.store.setting

    def broken(key: str) -> object:
        if key == engine.FAILURE_SETTING:
            raise RuntimeError("база занята")
        return real(key)

    monkeypatch.setattr(env.store, "setting", broken)
    with pytest.raises(RuntimeError):
        setting(env, "local_model", "gigaam")
    conf = env.service.engine_conf()
    assert (conf.mode, conf.model) == ("local", "auto")  # прежний снимок цел
    monkeypatch.setattr(env.store, "setting", real)
    setting(env, "local_model", "gigaam")
    assert (env.service.engine_conf().mode, env.service.engine_conf().model) == ("local", "gigaam")


def test_setting_change_keeps_krisp_down(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    assert env.service.krisp_failed(MTError(E.NO_BRIDGE, "нет моста")) is True
    env.store.queue_set("krisp_down", None)  # запись в базу пропала — в памяти отказ остаётся
    setting(env, "local_model", "gigaam")
    assert env.service.engine_conf().krisp_down_until is not None


def test_after_fallback_next_job_goes_local(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    env.fakes.fail["upload"] = [MTError(E.NOT_LOGGED_IN, "нет входа")]
    a = env.add()
    env.drain()
    b = env.add(OTHER)
    env.drain()
    assert_local(env, b.id)
    assert "engine_fallback" not in result(env, b.id, "meta.json")  # выбран сразу, а не после отказа
    assert env.fakes.calls["upload"] == 1  # второе задание в Krisp не ходило
    assert env.job(a.id).state is S.DONE
    env.service.krisp_ok()  # проба прошла — auto снова выбирает Krisp
    assert env.service.queue_view()["engine"]["krisp_down_until"] is None


def test_failure_setting_pause_keeps_pause(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    setting(env, "krisp_failure", "pause")
    env.fakes.fail["upload"] = [MTError(E.NOT_LOGGED_IN, "нет входа")]
    job = env.add()
    env.drain()
    assert env.service.queue_view()["pause_reasons"] == [E.NOT_LOGGED_IN]
    assert env.job(job.id).state is S.UPLOADING
    assert env.fakes.calls["local"] == 0


def test_explicit_krisp_is_not_replaced(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    env.fakes.fail["upload"] = [MTError(E.NOT_LOGGED_IN, "нет входа")]
    env.add(engine="krisp")
    env.drain()
    assert env.service.queue_view()["pause_reasons"] == [E.NOT_LOGGED_IN]
    assert env.fakes.calls["local"] == 0


def test_network_error_is_plain_retry(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    env.fakes.fail["upload"] = [MTError(E.NETWORK, "сеть")]
    job = env.add()
    env.drain()
    assert env.job(job.id).state is S.DONE
    assert env.fakes.calls["local"] == 0
    assert result(env, job.id, "meta.json")["engine"] == "krisp"


def test_without_local_port_pause_as_before(tmp_path: Path) -> None:
    env = Env(tmp_path, Fakes())
    env.fakes.fail["upload"] = [MTError(E.NOT_LOGGED_IN, "нет входа")]
    env.add()
    env.drain()
    assert env.service.queue_view()["pause_reasons"] == [E.NOT_LOGGED_IN]


NOT_READY = "модель parakeet не скачана: выполните media-transcribe setup --model parakeet"


def test_model_not_ready_with_krisp_pauses_instead_of_fallback(tmp_path: Path) -> None:
    """Модель на Mac не готова: отказ Krisp ставит очередь на паузу, как до ADR 0009, а не губит задания."""
    env = local_env(tmp_path)
    env.fakes.local_ready = NOT_READY
    env.fakes.fail["upload"] = [MTError(E.NOT_LOGGED_IN, "нет входа")]
    job = env.add()
    env.drain()
    q = env.service.queue_view()
    assert q["pause_reasons"] == [E.NOT_LOGGED_IN]
    assert q["engine"]["krisp_down_until"] is None
    assert env.fakes.calls["local"] == 0 and env.job(job.id).state is not S.DEAD


def test_krisp_down_and_model_not_ready_keeps_krisp(tmp_path: Path) -> None:
    """Krisp недавно отказал, но модель на Mac не готова: новое задание всё равно идёт в Krisp."""
    env = local_env(tmp_path)
    assert env.service.krisp_failed(MTError(E.NOT_LOGGED_IN, "нет входа")) is True
    env.fakes.local_ready = NOT_READY
    job = env.add()
    env.drain()
    assert env.job(job.id).state is S.DONE
    assert env.fakes.calls["upload"] == 1 and env.fakes.calls["local"] == 0
    assert result(env, job.id, "meta.json")["engine"] == "krisp"


@pytest.mark.parametrize("ready", [None, NOT_READY])
def test_probe_failure_in_auto(tmp_path: Path, ready: str | None) -> None:
    """Проба Krisp не прошла: в `auto` с готовой моделью — предупреждение и Krisp «недоступен», без паузы;
    модель не готова — пауза, как раньше."""
    ops = FakeKrispOps()
    env = Env(tmp_path, Fakes(krisp=ops, local=True))
    env.fakes.local_ready = ready
    env.store.set_setting("krisp_probe_meeting", PROBE_MEETING)
    ops.probe_error = MTError(E.NOT_LOGGED_IN, "нет входа")
    assert asyncio.run(env.service.krisp_probe())["ok"] is False
    q = env.service.queue_view()
    if ready is None:
        assert q["pause_reasons"] == [] and q["engine"]["krisp_down_until"] is not None
        assert [(a["level"], a["code"]) for a in env.alerts()] == [("warning", E.NOT_LOGGED_IN)]
        ops.probe_error = None
        assert asyncio.run(env.service.krisp_probe())["ok"] is True
        assert env.service.queue_view()["engine"]["krisp_down_until"] is None  # удачная проба возвращает Krisp
    else:
        assert q["pause_reasons"] == [E.NOT_LOGGED_IN] and q["engine"]["krisp_down_until"] is None


def test_model_not_ready_is_dead_with_hint(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    env.fakes.local_ready = NOT_READY
    job = env.add()
    env.drain()
    got = env.job(job.id)
    assert got.state is S.DEAD
    assert got.error_code == E.LOCAL_NOT_READY
    assert "media-transcribe setup" in (got.error_message or "")
    assert env.service.settings_get()["local_hint"] == env.fakes.local_ready


def labels(env: Env) -> list[str]:
    return [str(d.get("step_label")) for e, d in env.events if e == "job.updated"]


def test_waits_for_memory_then_runs(tmp_path: Path) -> None:
    """`auto`: мало даже для GigaAM — ждёт; освободилось 2 ГБ — GigaAM, а не дальше ждать Parakeet."""
    env = local_env(tmp_path, krisp=False)
    env.service._steps.memory_poll = 0.001  # pyright: ignore[reportPrivateUsage]
    env.fakes.not_ready = {"tinyasr": "модель tinyasr не готова"}  # с ней ждать было бы нечего: ей хватает 0,5 ГБ
    env.fakes.free = [1 * G, 2 * G, 10 * G]
    job = env.add()
    env.drain()
    assert_local(env, job.id, "gigaam")
    assert any(label.startswith("Жду свободной памяти: нужно 2 ГБ, свободно 1.0 ГБ") for label in labels(env))
    assert env.fakes.free == [10 * G]
    meta = result(env, job.id, "meta.json")
    assert meta["model_setting"] == "auto" and "model_fallback" not in meta


def test_manual_parakeet_waits_for_its_memory(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    env.service._steps.memory_poll = 0.001  # pyright: ignore[reportPrivateUsage]
    setting(env, "local_model", "parakeet")
    env.fakes.free = [1 * G, 3 * G, 10 * G]
    job = env.add()
    env.drain()
    assert_local(env, job.id, "parakeet")
    assert any(label.startswith("Жду свободной памяти: нужно 4 ГБ, свободно 3.0 ГБ") for label in labels(env))
    assert env.fakes.free == []


@pytest.mark.parametrize(
    ("available", "total", "pressure", "want"),
    [
        (12 * G, 16 * G, 1, "parakeet"),
        (3 * G, 16 * G, 1, "tinyasr"),  # Parakeet не помещается — сразу TinyASR, без ожидания
        (12 * G, 8 * G, 1, "tinyasr"),  # Mac на 8 ГБ — всегда TinyASR
        (12 * G, 16 * G, 4, "tinyasr"),  # давление критично
        (12 * G, 16 * G, None, "tinyasr"),  # давление не прочиталось
        (int(4.5 * G), 16 * G, 2, "tinyasr"),  # предупреждение: нужен запас 1 ГБ
        (int(5.5 * G), 16 * G, 2, "parakeet"),
    ],
)
def test_auto_picks_model_by_memory(
    tmp_path: Path, available: int, total: int, pressure: int | None, want: str
) -> None:
    env = local_env(tmp_path, krisp=False)
    env.fakes.available, env.fakes.total, env.fakes.pressure = available, total, pressure
    job = env.add()
    env.drain()
    assert_local(env, job.id, want)
    assert env.fakes.local_models == [want]
    assert not any(label.startswith("Жду свободной памяти") for label in labels(env))
    assert env.service.job_view(env.job(job.id))["model"] == want


def test_auto_uses_the_only_ready_model(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    env.fakes.not_ready = {"parakeet": NOT_READY, "tinyasr": "модель tinyasr не готова"}
    assert env.service.settings_get()["local_hint"] == ""  # одна готова — расшифровывать есть чем
    job = env.add()
    env.drain()
    assert_local(env, job.id, "gigaam")


def test_manual_model_not_ready_has_hint(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    env.fakes.not_ready = {"parakeet": NOT_READY}
    setting(env, "local_model", "parakeet")
    assert env.service.settings_get()["local_hint"] == NOT_READY
    job = env.add()
    env.drain()
    assert env.job(job.id).error_code == E.LOCAL_NOT_READY
    assert env.fakes.local_models == []


def test_parakeet_out_of_memory_retries_on_gigaam(tmp_path: Path) -> None:
    """Parakeet, выбранный `auto`, упал от нехватки памяти, TinyASR не готова — тот же шаг дорасшифровывает GigaAM."""
    env = local_env(tmp_path, krisp=False)
    env.fakes.not_ready = {"tinyasr": "модель tinyasr не готова"}
    env.fakes.fail["local"] = [OutOfMemory("parakeet: MemoryError", "не хватило памяти")]
    job = env.add()
    env.drain()
    assert_local(env, job.id, "gigaam")
    assert env.fakes.local_models == ["parakeet", "gigaam"]
    meta = result(env, job.id, "meta.json")
    swap = meta["model_fallback"]
    assert isinstance(swap, dict)
    assert (swap["from"], swap["reason"], swap["message"]) == ("parakeet", "не хватило памяти", "parakeet: MemoryError")
    assert ("warning", E.INTERNAL) in [(a["level"], a["code"]) for a in env.alerts()]
    view = env.service.job_view(env.job(job.id))
    assert view["model"] == "gigaam" and view["model_fallback"] == swap


@pytest.mark.parametrize("case", ["manual", "no_gigaam"])
def test_out_of_memory_without_fallback(tmp_path: Path, case: str) -> None:
    """Parakeet выбран вручную или GigaAM не готова — замены нет: ошибка шага, а не молчаливая другая модель."""
    env = local_env(tmp_path, krisp=False)
    if case == "manual":
        setting(env, "local_model", "parakeet")
    else:
        env.fakes.not_ready = {"gigaam": "модель gigaam не готова", "tinyasr": "модель tinyasr не готова"}
    env.fakes.fail["local"] = [OutOfMemory("parakeet: MemoryError", "не хватило памяти")] * 5
    job = env.add()
    env.drain()
    assert "gigaam" not in env.fakes.local_models
    assert env.job(job.id).state is not S.DONE
    assert env.service.job_view(env.job(job.id))["model_fallback"] is None


class StopRun:
    def __init__(self) -> None:
        self.stop = threading.Event()
        self.labels: list[str | None] = []

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        self.labels.append(label)
        self.stop.set()  # отмена пришла во время ожидания


def test_memory_wait_is_cancellable(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    steps: Steps = env.service._steps  # pyright: ignore[reportPrivateUsage]
    local = env.fakes.ports.local
    assert local is not None
    env.fakes.free = [1 * G]
    run = StopRun()
    with pytest.raises(StepInterrupted):
        steps._wait_memory(local, "parakeet", run)  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    assert run.labels and "Жду свободной памяти" in str(run.labels[0])
    env.fakes.available = None
    steps._wait_memory(local, "parakeet", run)  # pyright: ignore[reportPrivateUsage, reportArgumentType] — неизвестно: не держит


def test_settings_roundtrip_and_views(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    got = env.service.settings_get()
    assert (got["engine"], got["krisp_failure"], got["local_model"], got["local_hint"]) == (
        "auto", "local", "auto", "")  # fmt: skip
    setting(env, "engine", "krisp")
    setting(env, "krisp_failure", "pause")
    assert env.service.queue_view()["engine"] == {
        "mode": "krisp", "krisp_failure": "pause", "model": "auto", "krisp_down_until": None}  # fmt: skip
    setting(env, "engine", None)
    assert env.service.settings_get()["engine"] == "auto"
    with pytest.raises(MTError) as err:
        setting(env, "local_model", "whisper")
    assert err.value.code == E.BAD_REQUEST
    assert Env(tmp_path / "bare").service.settings_get()["local_hint"] == "в этой службе нет расшифровки на Mac"
    assert env.service.status()["contract"] == "1.10"


def test_engine_survives_service_restart(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    setting(env, "engine", "local")
    again = Env(tmp_path, Fakes(local=True), store=env.store)
    assert again.service.settings_get()["engine"] == "local"
    job = again.add(URL)
    again.drain()
    assert_local(again, job.id)


def test_hotwords_job_and_setting_go_to_parakeet(tmp_path: Path) -> None:
    """Термины задания, затем общие, без повторов — только Parakeet; что применилось — в meta.json и виде задания."""
    env = local_env(tmp_path, krisp=False)
    setting(env, "hotwords", ["Kubernetes", "  Claude   Code ", "kubernetes", ""])
    assert env.service.settings_get()["hotwords"] == ["Kubernetes", "Claude Code"]
    job = env.add(hotwords=("Синтетика", "KUBERNETES"))
    assert env.service.job_view(env.job(job.id))["hotwords"] == ["Синтетика", "KUBERNETES"]
    env.drain()
    assert_local(env, job.id)
    assert env.fakes.local_hotwords == [["Синтетика", "KUBERNETES", "Claude Code"]]
    assert result(env, job.id, "meta.json")["hotwords"] == {
        "terms": ["Синтетика", "KUBERNETES", "Claude Code"],
        "applied": True,
    }


def test_hotwords_not_given_to_gigaam(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    setting(env, "local_model", "gigaam")
    job = env.add(hotwords=("Kubernetes",))
    env.drain()
    assert_local(env, job.id, "gigaam")
    assert env.fakes.local_hotwords == [[]]
    assert result(env, job.id, "meta.json")["hotwords"] == {"terms": ["Kubernetes"], "applied": False}


def test_tinyasr_gets_only_terms_named_by_people() -> None:
    """Добытые из названия и слайдов Parakeet получает, а TinyASR — нет: она подсказывает декодеру по всей записи."""
    wanted = [terms.Term("Синтетика", "job"), terms.Term("Kubernetes", "glossary"), terms.Term("GraphQL", "title")]
    pick = Steps._model_terms  # pyright: ignore[reportPrivateUsage]
    assert pick(wanted, "parakeet") == ["Синтетика", "Kubernetes", "GraphQL"]
    assert pick(wanted, "tinyasr") == ["Синтетика", "Kubernetes"]
    assert pick(wanted, "gigaam") == []


def test_hotwords_dropped_on_gigaam_fallback_and_absent_without_terms(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    env.fakes.not_ready = {"tinyasr": "модель tinyasr не готова"}
    env.fakes.fail["local"] = [OutOfMemory("parakeet: MemoryError", "не хватило памяти")]
    job = env.add(hotwords=("Kubernetes",))
    env.drain()
    assert_local(env, job.id, "gigaam")
    assert env.fakes.local_hotwords == [["Kubernetes"], []]
    assert result(env, job.id, "meta.json")["hotwords"] == {"terms": ["Kubernetes"], "applied": False}
    plain = env.add(OTHER)
    env.drain()
    assert "hotwords" not in result(env, plain.id, "meta.json")
    assert env.fakes.local_hotwords[-1] == []


def test_hotwords_bad_values_rejected(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    for bad in ("Kubernetes", [1], ["x" * 65], [f"t{n}" for n in range(101)]):
        with pytest.raises(MTError) as err:
            setting(env, "hotwords", bad)
        assert err.value.code == E.BAD_REQUEST
    with pytest.raises(MTError) as err:
        env.add(hotwords=("x" * 65,))
    assert err.value.code == E.BAD_REQUEST
    setting(env, "hotwords", ["A"])
    setting(env, "hotwords", None)  # null — убрать общий список
    assert env.service.settings_get()["hotwords"] == []


def test_hotwords_survive_restart_and_bad_stored_value(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    job = env.add(hotwords=("Kubernetes",))
    assert env.store.get(job.id).hotwords == ("Kubernetes",)  # pyright: ignore[reportOptionalMemberAccess]
    setting(env, "hotwords", ["Kubernetes"])
    env.store.set_setting("hotwords", "не список")  # правили базу руками — служба не падает, терминов нет
    setting(env, "engine", "local")  # снимок настроек перечитан из базы
    assert env.service.settings_get()["hotwords"] == []


@pytest.mark.parametrize("error", [MTError(E.INTERNAL, "tinyasr-cli: упал"), OutOfMemory("tinyasr: -6", "сигнал")])
def test_tinyasr_failure_retries_on_gigaam(tmp_path: Path, error: MTError) -> None:
    """Parakeet без памяти → TinyASR, TinyASR упала → GigaAM: `from` — первая из упавших, термины — кто их знает."""
    env = local_env(tmp_path, krisp=False)
    env.fakes.fail["local"] = [OutOfMemory("parakeet: MemoryError", "не хватило памяти"), error]
    job = env.add(hotwords=("Kubernetes",))
    env.drain()
    assert_local(env, job.id, "gigaam")
    assert env.fakes.local_models == ["parakeet", "tinyasr", "gigaam"]
    assert env.fakes.local_hotwords == [["Kubernetes"], ["Kubernetes"], []]
    swap = result(env, job.id, "meta.json")["model_fallback"]
    assert isinstance(swap, dict)
    assert (swap["from"], swap["to"], swap["message"]) == ("parakeet", "gigaam", error.message)


def test_manual_tinyasr_failure_is_not_replaced(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    setting(env, "local_model", "tinyasr")
    env.fakes.fail["local"] = [MTError(E.INTERNAL, "tinyasr-cli: упал")] * 5
    job = env.add()
    env.drain()
    assert set(env.fakes.local_models) == {"tinyasr"}
    assert env.job(job.id).state is not S.DONE


def test_recorded_tinyasr_that_is_gone_takes_gigaam(tmp_path: Path) -> None:
    """Модель записана в задании, а TinyASR к повтору шага уже не готова (обновился бинарь) — `auto` берёт GigaAM."""
    env = local_env(tmp_path, krisp=False)
    job = env.add()
    while env.job(job.id).state is not S.TRANSCRIBING_LOCAL:
        assert env.drain(1) == 1
    meta_path = env.paths.job_dir(job.id) / "meta.json"
    recorded = {**json.loads(meta_path.read_text(encoding="utf-8")), "model": "tinyasr", "model_setting": "auto"}
    meta_path.write_text(json.dumps(recorded), encoding="utf-8")
    env.fakes.not_ready = {"tinyasr": "модель tinyasr не готова"}
    env.drain()
    assert_local(env, job.id, "gigaam")
    assert env.fakes.local_models == ["gigaam"]


def assert_model(env: Env, job_id: int, model: str) -> None:
    """Задание готово на Mac моделью `model` (подпись спикера — на языке задания, её не сверяем)."""
    job = env.job(job_id)
    assert job.state is S.DONE, (job.state, job.error_code, job.error_message)
    assert result(env, job_id, "words.json")["engine"] == model
    assert result(env, job_id, "meta.json")["model"] == model


@pytest.mark.parametrize(
    ("lang", "pressure", "want"),
    [
        ("en", 1, "parakeet"),  # памяти хватает — Parakeet, он знает и английский
        ("en", 4, "tinyasr"),  # давление критично — TinyASR
        ("de", 4, "tinyasr"),
        ("auto", 4, "gigaam-multi"),  # TinyASR нужен ровно один язык
        ("ru", 4, "tinyasr"),
    ],
)
def test_auto_picks_model_by_language(tmp_path: Path, lang: str, pressure: int, want: str) -> None:
    env = local_env(tmp_path, krisp=False)
    env.fakes.available, env.fakes.total, env.fakes.pressure = 12 * G, 16 * G, pressure
    job = env.add(lang=lang)
    env.drain()
    assert_model(env, job.id, want)
    assert env.fakes.local_models == [want] and env.fakes.local_langs == [lang]
    assert result(env, job.id, "words.json")["language"] == lang


def test_manual_gigaam_on_german_job_takes_multilingual(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    setting(env, "local_model", "gigaam")
    job = env.add(lang="de")
    env.drain()
    assert_model(env, job.id, "gigaam-multi")
    assert env.fakes.local_langs == ["de"]


def test_german_job_never_goes_to_gigaam_v4(tmp_path: Path) -> None:
    """Готова только GigaAM v4 (русский и английский), Parakeet не поставлен: немецкое задание не идёт в v4 —
    `LOCAL_NOT_READY` с подсказкой поставить Multilingual."""
    env = local_env(tmp_path, krisp=False)
    env.fakes.not_ready = {"parakeet": NOT_READY, "tinyasr": NOT_READY, "gigaam-multi": "поставьте gigaam-multi"}
    job = env.add(lang="de")
    env.drain()
    assert env.job(job.id).error_code == E.LOCAL_NOT_READY
    assert "gigaam" not in env.fakes.local_models


def test_old_meta_with_russian_only_model_is_remapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """В `meta.json` немецкого задания записано `model: gigaam` (например, язык поменяли после выбора) — шаг
    расшифровки берёт Multilingual и перезаписывает модель."""
    env = local_env(tmp_path, krisp=False)
    setting(env, "local_model", "gigaam")

    def old_meta(setting: str, lang: str = "ru") -> dict[str, str]:
        return {"model": "gigaam", "model_setting": setting}

    monkeypatch.setattr(engine, "model_meta", old_meta)
    job = env.add(lang="de")
    env.drain()
    assert_model(env, job.id, "gigaam-multi")
    assert env.fakes.local_models == ["gigaam-multi"]


def test_parakeet_oom_on_german_job_falls_back_to_multilingual(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    env.fakes.not_ready = {"tinyasr": NOT_READY}
    env.fakes.fail["local"] = [OutOfMemory("parakeet: MemoryError", "не хватило памяти")]
    job = env.add(lang="de")
    env.drain()
    assert_model(env, job.id, "gigaam-multi")
    assert env.fakes.local_models == ["parakeet", "gigaam-multi"]
    swap = result(env, job.id, "meta.json")["model_fallback"]
    assert isinstance(swap, dict) and swap["to"] == "gigaam-multi"


def test_wordless_tinyasr_falls_back_to_gigaam(tmp_path: Path) -> None:
    """28.12.2026: английская запись из файла без `--lang` идёт как русская, TinyASR кончилась успешно с пустым
    списком слов. У `auto` это отказ модели: задание дорасшифровывает GigaAM."""
    env = local_env(tmp_path, krisp=False)
    env.fakes.not_ready = {"parakeet": NOT_READY}
    env.fakes.wordless = {"tinyasr"}
    job = env.add()
    env.drain()
    assert_local(env, job.id, "gigaam")
    assert env.fakes.local_models == ["tinyasr", "gigaam"]
    swap = result(env, job.id, "meta.json")["model_fallback"]
    assert isinstance(swap, dict) and (swap["from"], swap["to"]) == ("tinyasr", "gigaam")


def test_wordless_manual_tinyasr_names_the_language(tmp_path: Path) -> None:
    """TinyASR выбрана явно — без подмены: ошибка называет язык задания и как поставить запись заново."""
    env = local_env(tmp_path, krisp=False)
    setting(env, "local_model", "tinyasr")
    env.fakes.wordless = {"tinyasr"}
    job = env.add()
    env.drain()
    dead = env.job(job.id)
    assert (dead.state, dead.step, dead.error_code) == (S.DEAD, S.TRANSCRIBING_LOCAL, E.QUALITY)
    assert "«ru»" in str(dead.error_message) and "--again" in str(dead.error_message)
    assert env.fakes.local_models == ["tinyasr"]  # по ссылке язык по умолчанию не перебирается
    # совет из ошибки работает: поставить заново с языком
    env.fakes.wordless = set()
    again = env.add(lang="en", again=True)
    assert again.id != job.id and env.job(job.id).state is S.CANCELLED
    env.drain()
    assert_model(env, again.id, "tinyasr")
    assert env.fakes.local_langs == ["ru", "en"]


def local_file(tmp_path: Path) -> str:
    path = tmp_path / "talk.wav"
    path.write_bytes(b"sound")
    return str(path)


@pytest.mark.parametrize("setting_value", ["tinyasr", "auto"])
def test_wordless_tinyasr_on_a_file_tries_english(tmp_path: Path, setting_value: str) -> None:
    """Язык файла никто не называл: пусто на `ru` — тот же звук на `en`, GigaAM не нужен; язык задания — `en`."""
    env = local_env(tmp_path, krisp=False)
    env.fakes.not_ready = {"parakeet": NOT_READY}
    setting(env, "local_model", setting_value)
    env.fakes.wordless = {("tinyasr", "ru")}
    job = env.add(local_file(tmp_path))
    env.drain()
    assert_model(env, job.id, "tinyasr")
    assert env.fakes.local_langs == ["ru", "en"]
    assert env.job(job.id).lang == "en"
    meta = result(env, job.id, "meta.json")
    assert (meta["lang"], meta["lang_retry"]) == ("en", {"from": "ru", "to": "en"})
    assert result(env, job.id, "words.json")["language"] == "en"
    assert "model_fallback" not in meta


def test_wordless_tinyasr_on_both_languages_falls_back_on_the_first(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    env.fakes.not_ready = {"parakeet": NOT_READY}
    env.fakes.wordless = {"tinyasr"}
    job = env.add(local_file(tmp_path))
    env.drain()
    assert_model(env, job.id, "gigaam")
    assert env.fakes.local_models == ["tinyasr", "tinyasr", "gigaam"]
    assert env.fakes.local_langs == ["ru", "en", "ru"]
    assert "lang_retry" not in result(env, job.id, "meta.json")


def test_named_language_of_a_file_is_not_swapped(tmp_path: Path) -> None:
    env = local_env(tmp_path, krisp=False)
    setting(env, "local_model", "tinyasr")
    env.fakes.wordless = {"tinyasr"}
    job = env.add(local_file(tmp_path), lang="ru")
    env.drain()
    assert env.job(job.id).state is S.DEAD
    assert env.fakes.local_langs == ["ru"]


SAID = ("проект", "Мирокуп", "и", "квазоринг", "готовы")


def test_terms_from_sources_correct_local_words(tmp_path: Path) -> None:
    """Термины из слайдов и glossary.yaml исправляют расшифровку любой модели; замены и источники — в meta.json."""
    said = [{"w": w, "s": float(i), "e": i + 0.5} for i, w in enumerate(SAID)]
    env = Env(tmp_path, Fakes(local=True, krisp_configured=False, audio_seconds=10.0))
    env.fakes.local_words = said
    setting(env, "local_model", "gigaam")
    env.fakes.slide_text = "Обзор: проект Квазорин"
    (env.paths.home / "glossary.yaml").write_text("- [Мирокуб, мирокуп]\n", encoding="utf-8")
    job = env.add()
    env.drain()
    meta: dict[str, Any] = result(env, job.id, "meta.json")
    assert {"term": "Мирокуб", "source": "glossary"} in meta["terms"]
    assert {"term": "Квазорин", "source": "slides"} in meta["terms"]
    assert [(r["was"], r["became"]) for r in meta["replacements"]] == [
        ("Мирокуп", "Мирокуб"),
        ("квазоринг", "Квазорин"),
    ]
    words = cast("list[dict[str, str]]", result(env, job.id, "words.json")["words"])
    assert [w["w"] for w in words] == ["проект", "Мирокуб", "и", "Квазорин", "готовы"]


def test_krisp_vocabulary_off_by_default_then_gets_job_terms(tmp_path: Path) -> None:
    env = local_env(tmp_path)
    assert env.service.settings_get()["krisp_vocabulary"] == "off"
    env.add(hotwords=("Квазорин",))
    env.drain()
    assert env.fakes.vocabulary == []
    setting(env, "krisp_vocabulary", "on")
    job = env.add(OTHER, hotwords=("Зельтоканд",))
    env.drain()
    assert "Зельтоканд" in env.fakes.vocabulary[0][0]
    note = result(env, job.id, "meta.json")["krisp_vocabulary"]
    assert "Зельтоканд" in note["added"]  # pyright: ignore[reportIndexIssue, reportCallIssue, reportArgumentType, reportOperatorIssue]
    env.fakes.fail["vocabulary"] = [MTError(E.NETWORK, "мост молчит") for _ in range(2)]  # до загрузки и после
    third = env.add("https://youtu.be/YYYYYYYYYYY", hotwords=("Мирокуб",))
    env.drain()
    assert env.job(third.id).state is S.DONE
    assert "NETWORK" in str(result(env, third.id, "meta.json")["krisp_vocabulary"])
