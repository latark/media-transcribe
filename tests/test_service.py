"""Служба на подделках: путь до done, пропуски, повторы, системная ошибка, падение между шагами, ресурсы."""

import asyncio
import errno
import hashlib
import json
import os
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import Fakes, synthetic_words, wait_for

from media_transcribe.adapters.fetchers import LocalMedia
from media_transcribe.adapters.store import SQLiteStore
from media_transcribe.app.paths import Paths
from media_transcribe.app.ports import JSON, Job, NewJob, Options, Probe, StepContext
from media_transcribe.app.service import RetryPolicy, Service, _Run  # pyright: ignore[reportPrivateUsage]
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError
from media_transcribe.core.states import STEPS, State, needed_steps

S = State
URL = "https://www.youtube.com/watch?v=AbCdEfGhI_-"
FAST = RetryPolicy(base=0.001, cap=0.002)
# Шаги основной линии полного пути: кадры идут рядом с Krisp фоновой частью, своего перехода у них нет.
MAIN_STEPS = needed_steps(subs_mode="manual", subs_found=False, frames_on=True)


class Env:
    def __init__(self, root: Path, fakes: Fakes | None = None, store: SQLiteStore | None = None) -> None:
        self.paths = Paths(home=root / "home", out_root=root / "out")
        self.fakes = fakes or Fakes()
        self.store = store or SQLiteStore(self.paths.db)
        self.service = Service(self.store, self.fakes.ports, self.paths, policy=FAST)
        self.events: list[tuple[str, JSON]] = []
        self.service.subscribe(lambda e, d: self.events.append((e, d)))

    def add(self, target: str = URL, **opts: object) -> Job:
        job, _ = asyncio.run(self.service.add(target, Options(**opts)))  # pyright: ignore[reportArgumentType]
        return job

    def drain(self, max_steps: int | None = None) -> int:
        return asyncio.run(self.service.drain(max_steps))

    def job(self, job_id: int) -> Job:
        job = self.store.get(job_id)
        assert job is not None
        return job

    def alerts(self) -> list[JSON]:
        return [d for e, d in self.events if e == "alert"]


ALL_CALLS: Counter[str] = Counter(
    dict.fromkeys(("probe", "subtitles", "fetch", "audio", "silences", "frames", "upload", "wait", "words"), 1)
)
ALL_CALLS["trash"] = 1


def test_full_path_to_done(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = env.add()
    assert job.state is S.QUEUED
    assert env.drain() == len(MAIN_STEPS) + 1  # и фоновая часть: кадры
    done = env.job(job.id)
    assert done.state is S.DONE
    assert done.title == "Синтетическая лекция"
    assert env.fakes.calls == ALL_CALLS
    assert env.fakes.uploaded == [f"mt: youtube:AbCdEfGhI_- ({done.created[:10]}, job {done.id})"]
    assert env.fakes.languages == ["ru"] and done.lang == "ru"
    assert env.fakes.trashed == ["meeting-1"]
    # Результат скопирован, медиа удалено после проверки.
    assert done.result_dir
    out = Path(done.result_dir)
    assert out.parent == env.paths.out_root
    assert (out / "words.json").is_file()
    assert (out / "slides" / "slide_000010.jpg").is_file()
    d = env.paths.job_dir(job.id)
    assert not list(d.glob("media.*"))
    assert not (d / "audio.mp3").exists()
    assert not list(d.glob("*.part"))
    states = [d["state"] for e, d in env.events if e == "job.updated"]
    assert states[-1] == "done"
    assert "fetching" in states
    # Ход скачивания дошёл до клиента.
    assert any(d.get("step_progress") == 0.5 for e, d in env.events if e == "job.updated")
    assert all(a.ok for a in env.store.attempts(job.id))


def test_subtitles_skip_krisp_and_frames_none(tmp_path: Path) -> None:
    env = Env(tmp_path, Fakes(subs=synthetic_words("subtitles")))
    job = env.add(frames="none")
    env.drain()
    assert env.job(job.id).state is S.DONE
    assert env.fakes.calls == Counter({"probe": 1, "subtitles": 1})


def test_audio_only_skips_frames(tmp_path: Path) -> None:
    env = Env(tmp_path, Fakes(has_video=False))
    job = env.add(subs="off")
    env.drain()
    assert env.job(job.id).state is S.DONE
    assert env.fakes.calls["frames"] == 0
    assert env.fakes.calls["subtitles"] == 0


def test_duplicate_returns_existing(tmp_path: Path) -> None:
    env = Env(tmp_path)
    a = env.add()
    b, existing = asyncio.run(env.service.add("https://youtu.be/AbCdEfGhI_-", Options()))
    assert existing
    assert b.id == a.id


def test_not_allowed_and_bad_options(tmp_path: Path) -> None:
    env = Env(tmp_path)
    with pytest.raises(MTError) as e:
        env.add("https://example.org/v/1")
    assert e.value.code == E.NOT_ALLOWED
    with pytest.raises(MTError):
        env.add(frames="bogus")
    with pytest.raises(MTError):
        env.add(every=5)  # every только для interval
    assert env.add(frames="interval").every == 10


def test_lang_option_checked_and_stored(tmp_path: Path) -> None:
    env = Env(tmp_path)
    assert env.add(lang="EN-us").lang == "en"  # ISO 639-1
    assert env.add("https://youtu.be/ZZZZZZZZZZZ", lang="auto").lang == "auto"
    for bad in ("english", "e", "1x", ""):
        with pytest.raises(MTError) as e:
            env.add("https://youtu.be/YYYYYYYYYYY", lang=bad)
        assert e.value.code == E.BAD_REQUEST


@pytest.mark.parametrize(
    ("platform", "explicit", "want"),
    [("en-US", None, "en"), (None, None, "ru"), ("pt_BR", None, "pt"), ("en", "de", "de"), ("xyz", None, "ru")],
)
def test_lang_chosen_on_probe_same_for_all(
    tmp_path: Path, platform: str | None, explicit: str | None, want: str
) -> None:
    """Язык: явный из add, иначе язык площадки (обрезан до двух букв), иначе ru. Пишется в задание и meta.json."""
    env = Env(tmp_path, Fakes(language=platform))
    job = env.add(lang=explicit) if explicit else env.add()
    env.drain()
    done = env.job(job.id)
    assert done.state is S.DONE and done.lang == want
    assert env.fakes.languages == [want]
    meta = json.loads((Path(done.result_dir or "") / "meta.json").read_text(encoding="utf-8"))
    assert (meta["language"], meta["lang"]) == (platform, want)


def test_lang_of_job_before_lang_column(tmp_path: Path) -> None:
    """Задание, у которого сведения сняты до 05.12.2026 (в meta.json нет lang): язык — по language площадки."""
    env = Env(tmp_path, Fakes(language="en"))
    job = env.add()
    env.drain(max_steps=1)  # сведения сняты
    d = env.paths.job_dir(job.id)
    meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    del meta["lang"]
    (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    env.store.update(job.id, env.job(job.id).state, "2026-12-05T00:00:00.000+00:00", lang=None)
    env.drain()
    assert env.fakes.languages == ["en"]


def test_file_target_keyed_by_sha(tmp_path: Path) -> None:
    env = Env(tmp_path)
    f = tmp_path / "rec.mp3"
    f.write_bytes(b"synthetic")
    job = env.add(str(f))
    assert job.key.startswith("file:")
    assert len(job.key) == len("file:") + 64
    assert job.url is None
    assert env.add(str(f)).id == job.id
    with pytest.raises(MTError) as e:
        env.add("relative.mp3")
    assert e.value.code == E.BAD_REQUEST
    assert "полный путь" in e.value.message
    assert "relative.mp3" in e.value.message


def test_add_file_expands_tilde(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "userhome"
    home.mkdir()
    (home / "лекция.wav").write_bytes(b"synthetic")
    monkeypatch.setenv("HOME", str(home))
    env = Env(tmp_path)
    job = env.add("~/лекция.wav")
    assert job.source == str(home / "лекция.wav")
    assert job.title == "лекция.wav"
    with pytest.raises(MTError) as e:
        env.add("~/нет-такого.wav")
    assert e.value.code == E.NOT_FOUND
    with pytest.raises(MTError) as e2:
        env.add("~/")  # папка, а не файл
    assert e2.value.code == E.NOT_FOUND


def test_transient_error_retries_then_succeeds(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.fakes.fail["fetch"] = [MTError(E.NETWORK, "503"), OSError("сброс соединения")]
    job = env.add()
    env.drain()
    assert env.job(job.id).state is S.DONE
    assert env.fakes.calls["fetch"] == 3
    fetch = [a for a in env.store.attempts(job.id) if a.step is S.FETCHING]
    assert [(a.attempt, a.ok, a.code) for a in fetch] == [
        (1, False, "NETWORK"),
        (2, False, "INTERNAL"),
        (3, True, None),
    ]
    assert fetch[1].output and "OSError" in fetch[1].output


def test_ceiling_goes_dead_with_all_attempts(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.fakes.fail["upload"] = [MTError(E.NETWORK, f"сбой {i}") for i in range(10)]
    job = env.add()
    env.drain()
    dead = env.job(job.id)
    assert dead.state is S.DEAD
    assert dead.step is S.UPLOADING
    assert dead.attempt == 5
    assert env.fakes.calls["upload"] == 5
    msgs = [a.message for a in env.store.attempts(job.id) if a.step is S.UPLOADING]
    assert msgs == [f"сбой {i}" for i in range(5)]
    assert env.alerts()[-1]["level"] == "warning"
    # retry: снова тот же шаг, остальное не повторяется.
    env.fakes.fail["upload"].clear()
    env.service.retry(job.id)
    env.drain()
    assert env.job(job.id).state is S.DONE
    assert env.fakes.calls["fetch"] == 1


def test_permanent_error_dead_at_once(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.fakes.fail["probe"] = [MTError(E.UNAVAILABLE, "ролик удалён")]
    job = env.add()
    env.drain()
    assert env.job(job.id).state is S.DEAD
    assert env.fakes.calls["probe"] == 1


def test_krisp_not_configured_fails_job_without_queue_pause(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.fakes.fail["upload"] = [MTError(E.KRISP_NOT_CONFIGURED, "Krisp не подключён")]
    job = env.add()
    other = env.add("https://youtu.be/ZZZZZZZZZZZ")
    env.drain()
    dead = env.job(job.id)
    assert dead.state is S.DEAD and dead.error_code == E.KRISP_NOT_CONFIGURED
    assert env.job(other.id).state is S.DONE
    assert env.service.queue_view()["paused"] is False


def test_system_error_pauses_queue_and_alerts(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.fakes.fail["words"] = [MTError(E.SHAPE, "дерево слов не той формы")]
    job = env.add()
    other = env.add("https://youtu.be/ZZZZZZZZZZZ")
    env.drain()
    stuck = env.job(job.id)
    assert stuck.state is S.WORDS  # шаг не засчитан и не провален
    assert stuck.error_code == E.SHAPE
    assert stuck.attempt == 0
    q = env.service.queue_view()
    assert q["paused"] is True
    assert q["pause_reasons"] == ["SHAPE"]
    [alert] = env.alerts()
    assert (alert["level"], alert["code"], alert["job"]) == ("critical", "SHAPE", job.id)
    assert env.job(other.id).state is not S.DONE  # очередь стоит целиком
    # Снять только чужую причину — пауза остаётся; без причины — снимает все.
    env.service.pause(None, "power")
    env.service.resume(None, "power")
    assert env.service.queue_view()["pause_reasons"] == ["SHAPE"]
    env.service.resume(None)
    env.drain()
    assert env.job(job.id).state is S.DONE
    assert env.job(job.id).error_code is None
    assert env.job(other.id).state is S.DONE


def test_disk_full_is_system(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.fakes.fail["audio"] = [OSError(28, "No space left on device")]
    env.add()
    env.drain()
    assert env.service.queue_view()["pause_reasons"] == ["DISK_FULL"]


def test_queue_pause_reasons(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = env.add()
    env.service.pause(None)  # без причины — user
    env.service.pause(None, "thermal")
    assert env.service.queue_view()["pause_reasons"] == ["thermal", "user"]
    assert env.drain() == 0
    env.service.resume(None, "user")
    assert env.drain() == 0
    env.service.resume(None, "thermal")
    env.drain()
    assert env.job(job.id).state is S.DONE
    with pytest.raises(MTError):
        env.service.pause(None, "nonsense")


def test_job_pause_resume_cancel(tmp_path: Path) -> None:
    env = Env(tmp_path)
    a = env.add()
    b = env.add("https://youtu.be/ZZZZZZZZZZZ")
    env.drain(max_steps=2)  # a: probing, subtitles
    assert env.job(a.id).state is S.FETCHING
    env.service.pause(a.id)
    assert env.job(a.id).state is S.PAUSED
    asyncio.run(env.service.cancel(b.id, delete_files=True))
    env.drain()
    assert env.job(a.id).state is S.PAUSED
    assert env.job(b.id).state is S.CANCELLED
    assert not env.paths.job_dir(b.id).exists()
    env.service.resume(a.id)
    assert env.job(a.id).state is S.FETCHING
    env.drain()
    assert env.job(a.id).state is S.DONE
    with pytest.raises(MTError):
        asyncio.run(env.service.cancel(a.id, delete_files=False))  # готовое не отменить
    # Отменённую ссылку можно поставить снова — новым заданием.
    again, existing = asyncio.run(env.service.add("https://youtu.be/ZZZZZZZZZZZ", Options()))
    assert not existing
    assert again.id != b.id


def test_cancel_with_files_after_upload_then_add_again(tmp_path: Path) -> None:
    """Живой сценарий 05.12.2026: задание с неверным языком отменено с файлами после загрузки в Krisp, видео
    поставлено снова в тот же день с другим языком — новое задание, новая встреча (имя с номером задания), новый
    язык, а не старая расшифровка из журнала."""
    env = Env(tmp_path)
    first = env.add()
    env.drain(max_steps=STEPS.index(S.UPLOADING) + 1)  # загружено в Krisp
    assert env.fakes.uploaded and env.job(first.id).state is not S.DONE
    asyncio.run(env.service.cancel(first.id, delete_files=True))
    assert env.job(first.id).state is S.CANCELLED
    assert not env.paths.job_dir(first.id).exists()
    again, existing = asyncio.run(env.service.add(URL, Options(lang="en")))
    assert not existing and again.id != first.id and again.lang == "en"
    env.drain()
    done = env.job(again.id)
    assert done.state is S.DONE, (done.error_code, done.error_message)
    assert len(env.fakes.uploaded) == 2 and len(set(env.fakes.uploaded)) == 2
    assert env.fakes.uploaded[1].endswith(f", job {again.id})")
    assert env.fakes.languages == ["ru", "en"]


def test_add_again_redoes_done_job_only(tmp_path: Path) -> None:
    """`add --again`: готовое задание уходит в cancelled, ставится новое; незаконченное — возвращается как есть."""
    env = Env(tmp_path)
    first = env.add()
    same, existing = asyncio.run(env.service.add(URL, Options(again=True)))
    assert existing and same.id == first.id  # ещё не готово — не трогаем
    env.drain()
    assert env.job(first.id).state is S.DONE
    plain, existing = asyncio.run(env.service.add(URL, Options(lang="en")))
    assert existing and plain.id == first.id  # без --again готовое не переделываем
    again, existing = asyncio.run(env.service.add(URL, Options(lang="en", again=True)))
    assert not existing and again.id != first.id and again.lang == "en"
    assert env.job(first.id).state is S.CANCELLED
    env.drain()
    assert env.job(again.id).state is S.DONE


def test_add_again_redoes_dead_job(tmp_path: Path) -> None:
    """`add --again` на dead: задание уходит в cancelled, ставится новое; без `--again` (и с одним `check`) —
    прежнее."""
    env = Env(tmp_path)
    env.fakes.fail["probe"] = [MTError(E.NOT_FOUND, "нет записи")]
    first = env.add()
    env.drain()
    assert env.job(first.id).state is S.DEAD
    for opts in (Options(), Options(check=True)):
        same, existing = asyncio.run(env.service.add(URL, opts))
        assert existing and same.id == first.id
    again, existing = asyncio.run(env.service.add(URL, Options(again=True, check=True)))
    assert not existing and again.id != first.id
    assert env.job(first.id).state is S.CANCELLED
    env.drain()
    assert env.job(again.id).state is S.DONE


def test_now_goes_first(tmp_path: Path) -> None:
    env = Env(tmp_path)
    first = env.add()
    urgent = env.add("https://youtu.be/ZZZZZZZZZZZ", now=True)
    env.drain(max_steps=1)
    assert env.job(urgent.id).state is S.SUBTITLES
    assert env.job(first.id).state is S.QUEUED


class Crash(BaseException):
    """Процесс убит: исключение не ловится службой."""


class CrashingStore(SQLiteStore):
    """Падает на n-м успешном переходе шага: файл шага уже записан, переход в базу — нет."""

    def __init__(self, path: Path, crash_at: int) -> None:
        super().__init__(path)
        self.crash_at = crash_at
        self.seen = 0

    def update(self, job_id: int, expect: State, now: str, *, rev: int | None = None, **fields: object) -> Job | None:
        if expect in STEPS and fields.get("state") not in (None, S.FAILED, S.DEAD):
            self.seen += 1
            if self.seen == self.crash_at:
                raise Crash
        return super().update(job_id, expect, now, rev=rev, **fields)


@pytest.mark.parametrize("crash_at", range(1, len(MAIN_STEPS) + 1))
def test_crash_between_steps_resumes_without_redoing(tmp_path: Path, crash_at: int) -> None:
    first = Env(tmp_path, store=CrashingStore(Paths(tmp_path / "home", tmp_path / "out").db, crash_at))
    job = first.add()
    with pytest.raises(Crash):
        first.drain()
    crashed_step = MAIN_STEPS[crash_at - 1]
    assert first.job(job.id).state is crashed_step
    first.store.close()

    second = Env(tmp_path)  # новая служба поверх той же базы и папок
    second.drain()
    assert second.job(job.id).state is S.DONE
    total = first.fakes.calls + second.fakes.calls
    expected = ALL_CALLS.copy()
    if crashed_step is S.TRANSCRIBING:
        expected["wait"] = 2  # у ожидания нет файла: оно идемпотентно и повторяется
    assert total == expected


def test_crash_inside_step_cleans_part_files(tmp_path: Path) -> None:
    first = Env(tmp_path)
    first.fakes.fail["fetch"] = [Crash()]
    job = first.add()
    with pytest.raises(Crash):
        first.drain()
    assert (first.paths.job_dir(job.id) / "media.part" / "media.mp4").is_file()
    first.store.close()
    second = Env(tmp_path)
    second.service.recover()
    assert not (second.paths.job_dir(job.id) / "media.part").exists()
    second.drain()
    assert second.job(job.id).state is S.DONE
    assert second.fakes.calls["fetch"] == 1


def test_workers_run_one_heavy_step_per_resource(tmp_path: Path) -> None:
    env = Env(tmp_path, Fakes(sleep=0.01))
    ids = [env.add(f"https://youtu.be/{c * 11}").id for c in "ABCD"]

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(env.service.run(stop))
        await wait_for(lambda: all(env.job(i).state is S.DONE for i in ids), 10)
        stop.set()
        await task

    asyncio.run(go())
    assert all(env.job(i).state is S.DONE for i in ids)
    assert max(env.fakes.max_active.values()) == 1
    # Разные ресурсы работали одновременно (иначе это была бы одна очередь на всё).
    assert set(env.fakes.max_active) == {"net", "ffmpeg", "krisp"}
    assert env.fakes.max_total > 1


def test_speakers_and_open(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = env.add()
    env.drain()
    env.service.speakers(job.id, {"1": "Лектор"})
    done = env.job(job.id)
    assert done.result_dir
    words = (Path(done.result_dir) / "words.json").read_text(encoding="utf-8")
    assert "Лектор" in words
    assert env.service.open_path(job.id, "folder") == done.result_dir
    md = Path(env.service.open_path(job.id, "transcript"))
    assert md == Path(done.result_dir) / "transcript.md"
    # Имя спикера в подписи абзаца — новое: transcript.md пересобран из words.json
    assert md.read_text(encoding="utf-8") == "**Лектор | 00:00:00**\nраз два три\n"
    quality = json.loads((Path(done.result_dir) / "quality.json").read_text(encoding="utf-8"))
    assert quality["ok"] is True
    assert quality["engine"] == "krisp"


# --- шаг 6: качество, уборка только после проверки, проба Krisp ---


def test_quality_fail_is_dead_and_meeting_stays(tmp_path: Path) -> None:
    """Слова идут до 30-й секунды, а запись — 3 с (не от этой записи): QUALITY, встреча в корзину не уходит,
    звук на месте."""
    good = synthetic_words()
    bad = {**good, "words": [*good["words"][:2], {"w": "три", "s": 2.0, "e": 30.0, "sp": "0"}]}
    env = Env(tmp_path, Fakes(words=bad))
    job = env.add()
    env.drain()
    dead = env.job(job.id)
    assert (dead.state, dead.error_code) == (S.DEAD, E.QUALITY)
    assert env.fakes.trashed == []
    d = env.paths.job_dir(job.id)
    assert (d / "audio.mp3").is_file()
    assert not (d / "quality.json").exists()


def test_clean_refuses_without_passed_quality(tmp_path: Path) -> None:
    """Страж уборки: quality.json не `ok: true` — встречу не трогаем (QUALITY), даже если шаг дошёл до уборки."""
    env = Env(tmp_path)
    job = env.add()
    env.drain(max_steps=len(STEPS) - 2)  # всё до уборки: шаг transcribing_local у Krisp не идёт
    assert env.job(job.id).state is S.CLEANING
    d = env.paths.job_dir(job.id)
    (d / "quality.json").write_text(json.dumps({"ok": False}), encoding="utf-8")
    env.drain()
    assert env.job(job.id).error_code == E.QUALITY
    assert env.fakes.trashed == []


class FakeKrispOps:
    def __init__(self) -> None:
        self.probe_error: MTError | None = None
        self.used = 100
        self.probed: list[str] = []
        self.space_calls = 0

    def probe(self, meeting_id: str) -> JSON:
        self.probed.append(meeting_id)
        if self.probe_error is not None:
            raise self.probe_error
        return {"ok": True, "words": 3}

    def space(self, limit_bytes: int | None) -> JSON:
        self.space_calls += 1
        return {"used_bytes": self.used, "meetings": 2, "limit_bytes": limit_bytes}


PROBE_MEETING = "0123456789abcdef0123456789abcdef"


def test_krisp_probe_pauses_queue_and_clears(tmp_path: Path) -> None:
    ops = FakeKrispOps()
    env = Env(tmp_path, Fakes(krisp=ops))
    # Без тестовой встречи проба не идёт и ничего не ломает
    assert asyncio.run(env.service.krisp_probe())["last_probe"] is None
    assert ops.probed == []
    env.store.set_setting("krisp_probe_meeting", PROBE_MEETING)
    ops.probe_error = MTError(E.SHAPE, "дерево не той формы")
    assert asyncio.run(env.service.krisp_probe())["ok"] is False
    q = env.service.queue_view()
    assert q["pause_reasons"] == ["SHAPE"]
    assert q["krisp"]["error"]["code"] == "SHAPE"
    assert [(a["level"], a["code"]) for a in env.alerts()] == [("critical", "SHAPE")]
    ops.probe_error = None
    env.service.pause(None, "user")
    assert asyncio.run(env.service.krisp_probe())["ok"] is True
    assert env.service.queue_view()["pause_reasons"] == ["user"]  # снята только причина пробы
    assert ops.probed == [PROBE_MEETING, PROBE_MEETING]
    assert env.service._probe_due() > 0  # pyright: ignore[reportPrivateUsage] — следующая через сутки


@pytest.mark.parametrize("code", [E.AMBIGUOUS_PROFILE, E.PROFILE_NOT_RUNNING, E.WRONG_PROFILE])
def test_krisp_probe_bridge_profile_codes_pause_like_no_bridge(tmp_path: Path, code: str) -> None:
    ops = FakeKrispOps()
    env = Env(tmp_path, Fakes(krisp=ops))
    env.store.set_setting("krisp_probe_meeting", PROBE_MEETING)
    ops.probe_error = MTError(code, "профиль")
    assert asyncio.run(env.service.krisp_probe())["ok"] is False
    assert env.service.queue_view()["pause_reasons"] == [code]  # пауза, а не повтор как у INTERNAL
    assert [(a["level"], a["code"]) for a in env.alerts()] == [("critical", code)]
    ops.probe_error = None
    assert asyncio.run(env.service.krisp_probe())["ok"] is True
    assert env.service.queue_view()["pause_reasons"] == []  # удачная проба снимает


def test_krisp_probe_warns_low_space(tmp_path: Path) -> None:
    ops = FakeKrispOps()
    env = Env(tmp_path, Fakes(krisp=ops))
    env.store.set_setting("krisp_probe_meeting", PROBE_MEETING)
    env.store.set_setting("krisp_limit_bytes", 1000)
    ops.used = 900
    state = asyncio.run(env.service.krisp_probe())
    assert state["space"]["used_bytes"] == 900
    [alert] = env.alerts()
    assert (alert["level"], alert["code"]) == ("warning", "KRISP_NO_SPACE")
    assert env.service.queue_view()["paused"] is False


def test_krisp_space_without_adapter_unsupported(tmp_path: Path) -> None:
    env = Env(tmp_path)
    with pytest.raises(MTError) as e:
        asyncio.run(env.service.krisp_space())
    assert e.value.code == E.UNSUPPORTED
    env = Env(tmp_path / "2", Fakes(krisp=FakeKrispOps()))
    assert asyncio.run(env.service.krisp_space())["limit_bytes"] == 10 * 1000**3


def test_krisp_space_is_served_from_cache(tmp_path: Path) -> None:
    ops = FakeKrispOps()
    env = Env(tmp_path, Fakes(krisp=ops))
    first = asyncio.run(env.service.krisp_space())
    assert ops.space_calls == 1
    assert isinstance(first["checked"], str)
    again = asyncio.run(env.service.krisp_space())
    assert ops.space_calls == 1  # из кэша, в Krisp не ходили
    assert again == first
    ops.used = 555
    assert asyncio.run(env.service.krisp_space(fresh=True))["used_bytes"] == 555
    assert ops.space_calls == 2
    assert asyncio.run(env.service.krisp_space())["used_bytes"] == 555  # кэш обновлён
    assert ops.space_calls == 2
    # Кэш в базе: после перезапуска службы тоже без обращения к Krisp.
    env2 = Env(tmp_path, Fakes(krisp=ops), store=env.store)
    assert asyncio.run(env2.service.krisp_space())["used_bytes"] == 555
    assert ops.space_calls == 2


def test_krisp_space_limit_follows_setting_without_new_call(tmp_path: Path) -> None:
    ops = FakeKrispOps()
    env = Env(tmp_path, Fakes(krisp=ops))
    asyncio.run(env.service.krisp_space())
    env.store.set_setting("krisp_limit_bytes", 4242)
    assert asyncio.run(env.service.krisp_space())["limit_bytes"] == 4242
    assert ops.space_calls == 1


def test_krisp_space_fresh_error_keeps_old_cache(tmp_path: Path) -> None:
    ops = FakeKrispOps()
    env = Env(tmp_path, Fakes(krisp=ops))
    asyncio.run(env.service.krisp_space())

    def boom(limit_bytes: int | None) -> JSON:
        raise MTError(E.NO_BRIDGE, "моста нет")

    ops.space = boom  # type: ignore[method-assign]
    with pytest.raises(MTError) as e:
        asyncio.run(env.service.krisp_space(fresh=True))
    assert e.value.code == E.NO_BRIDGE
    assert asyncio.run(env.service.krisp_space())["used_bytes"] == 100


def test_prober_refreshes_space_only_after_two_hours(tmp_path: Path) -> None:
    """Решение владельца 10.12: Krisp перезапрашивается раз в 2 часа, как вход YouTube."""
    ops = FakeKrispOps()
    env = Env(tmp_path, Fakes(krisp=ops))
    now = [1_800_000_000.0]
    env.service._clock = lambda: now[0]  # pyright: ignore[reportPrivateUsage]
    asyncio.run(env.service.krisp_space())
    assert ops.space_calls == 1

    async def run_prober() -> None:
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.3, stop.set)
        await env.service.run(stop)

    asyncio.run(run_prober())
    assert ops.space_calls == 1  # кэшу минута — в Krisp не ходим
    now[0] += 119 * 60
    asyncio.run(run_prober())
    assert ops.space_calls == 1
    asyncio.run(env.service.krisp_space())
    assert ops.space_calls == 1  # запрос клиента без `fresh` — кэш даже за минуту до срока
    now[0] += 2 * 60  # прошло 2 ч 1 мин
    assert asyncio.run(env.service.krisp_space())["used_bytes"] == 100  # и после срока клиент без `fresh` — кэш
    assert ops.space_calls == 1
    asyncio.run(run_prober())
    assert ops.space_calls == 2
    asyncio.run(run_prober())
    assert ops.space_calls == 2  # попытка записана — снова не раньше чем через 2 часа


def test_prober_failed_space_refresh_is_not_retried_in_a_loop(tmp_path: Path) -> None:
    ops = FakeKrispOps()

    def boom(limit_bytes: int | None) -> JSON:
        ops.space_calls += 1
        raise MTError(E.NO_BRIDGE, "моста нет")

    ops.space = boom  # type: ignore[method-assign]
    env = Env(tmp_path, Fakes(krisp=ops))

    async def go() -> None:
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.3, stop.set)
        await env.service.run(stop)

    asyncio.run(go())
    asyncio.run(go())  # служба та же: неудачная попытка помнится, до получаса снова не ходим
    assert ops.space_calls == 1


def test_probe_stores_space_cache(tmp_path: Path) -> None:
    ops = FakeKrispOps()
    env = Env(tmp_path, Fakes(krisp=ops))
    env.store.set_setting("krisp_probe_meeting", PROBE_MEETING)
    asyncio.run(env.service.krisp_probe())
    assert ops.space_calls == 1
    assert asyncio.run(env.service.krisp_space())["used_bytes"] == 100
    assert ops.space_calls == 1


def test_space_refreshed_after_upload_and_trash(tmp_path: Path) -> None:
    ops = FakeKrispOps()
    env = Env(tmp_path, Fakes(krisp=ops))

    async def go() -> None:
        await env.service.add(URL, Options())
        await env.service.drain()
        await wait_for(lambda: ops.space_calls >= 1)  # замер идёт в фоне

    asyncio.run(go())
    assert ops.space_calls >= 1  # после выгрузки и после корзины


def test_krisp_probe_now_sets_and_clears_meeting(tmp_path: Path) -> None:
    ops = FakeKrispOps()
    env = Env(tmp_path, Fakes(krisp=ops))
    state = asyncio.run(env.service.krisp_probe_now(PROBE_MEETING.upper()))
    assert state["ok"] is True and state["last_probe"]
    assert env.store.setting("krisp_probe_meeting") == PROBE_MEETING
    assert ops.probed == [PROBE_MEETING]
    assert any(e == "queue.updated" and d["krisp"]["last_probe"] for e, d in env.events)
    # без аргумента — проба той же встречей
    asyncio.run(env.service.krisp_probe_now(None))
    assert ops.probed == [PROBE_MEETING, PROBE_MEETING]
    # не id — отказ, настройка прежняя
    with pytest.raises(MTError) as e:
        asyncio.run(env.service.krisp_probe_now("../../etc"))
    assert e.value.code == E.BAD_REQUEST
    assert env.store.setting("krisp_probe_meeting") == PROBE_MEETING
    # пустая строка — убрать: проба больше не идёт
    assert asyncio.run(env.service.krisp_probe_now(""))["last_probe"] is None
    assert env.store.setting("krisp_probe_meeting") is None
    assert len(ops.probed) == 2


def test_prober_without_meeting_does_not_spin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Без тестовой встречи `last_probe` пуст и «пора» всегда: проба пропускается и ждёт, а не крутится вхолостую."""
    env = Env(tmp_path, Fakes(krisp=FakeKrispOps()))
    calls = 0
    real = env.service.krisp_probe

    async def counted() -> JSON:
        nonlocal calls
        calls += 1
        if calls > 20:
            raise RuntimeError("проба крутится вхолостую")
        return await real()

    monkeypatch.setattr(env.service, "krisp_probe", counted)

    async def go() -> None:
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.3, stop.set)
        await env.service.run(stop)

    asyncio.run(go())
    assert calls == 1


# --- keep_media и блок source в meta.json результата ---


def _done_out(env: Env, job: Job) -> Path:
    env.drain()
    done = env.job(job.id)
    assert done.state is S.DONE and done.result_dir, (done.error_code, done.error_message)
    return Path(done.result_dir)


def _meta(out: Path) -> JSON:
    return json.loads((out / "meta.json").read_text(encoding="utf-8"))


def test_keep_media_for_link_puts_source_file_in_result(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = env.add(keep_media=True)
    assert job.keep_media is True
    out = _done_out(env, job)
    # Расширение как у скачанного (подменённый скачиватель пишет media.mp4); это файл записи, а не звук.
    assert (out / "media.mp4").read_bytes() == b"synthetic media"
    assert _meta(out)["sha256"] == hashlib.sha256(b"synthetic media").hexdigest()
    assert not list(out.glob("*.part"))
    d = env.paths.job_dir(job.id)  # рабочие файлы убраны как обычно
    assert not list(d.glob("media.*")) and not (d / "audio.mp3").exists()


def test_without_keep_media_no_media_file(tmp_path: Path) -> None:
    env = Env(tmp_path)
    out = _done_out(env, env.add())
    assert not list(out.glob("media.*"))
    assert "sha256" not in _meta(out)


def test_keep_media_with_subtitles_still_fetches(tmp_path: Path) -> None:
    """Субтитры нашлись, кадры не нужны: без keep_media файл не качают, с ним — качают."""
    env = Env(tmp_path, Fakes(subs=synthetic_words("subtitles")))
    out = _done_out(env, env.add(frames="none", keep_media=True))
    assert env.fakes.calls["fetch"] == 1 and env.fakes.calls["audio"] == 0
    assert (out / "media.mp4").is_file()


class _LocalFetcher:
    """Настоящий LocalMedia (жёсткая ссылка или копия) с подменённым ffprobe."""

    def __init__(self) -> None:
        self.local = LocalMedia(check=lambda p: {"duration": 3.0, "video": True})

    def probe(self, source: str, ctx: StepContext) -> Probe:
        return self.local.probe(source, ctx)

    def subtitles(self, source: str, auto: bool, ctx: StepContext) -> JSON | None:
        return None

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path:
        return self.local.fetch(source, dest_dir, ctx)


def test_keep_media_for_file_links_original_and_source_is_file(tmp_path: Path) -> None:
    f = tmp_path / "Запись.MP4"
    f.write_bytes(b"local recording bytes")
    sha = hashlib.sha256(b"local recording bytes").hexdigest()
    env = Env(tmp_path)
    env.service.ports = replace(env.fakes.ports, fetcher=_LocalFetcher())
    job = env.add(str(f), keep_media=True, frames="none")
    out = _done_out(env, job)
    media = out / "media.mp4"  # LocalMedia приводит расширение к нижнему регистру
    assert media.read_bytes() == b"local recording bytes"
    assert media.samefile(f)  # тот же том: жёсткая ссылка, а не копия
    meta = _meta(out)
    assert meta["sha256"] == sha
    assert meta["source"] == {"kind": "file", "id": sha, "url": None, "upload_date": None, "channel": None}


def test_keep_media_copies_when_link_impossible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_link(src: object, dst: object) -> None:
        raise OSError(errno.EXDEV, "другой том")

    monkeypatch.setattr(os, "link", no_link)
    env = Env(tmp_path)
    out = _done_out(env, env.add(keep_media=True))
    assert (out / "media.mp4").read_bytes() == b"synthetic media"
    assert _meta(out)["sha256"] == hashlib.sha256(b"synthetic media").hexdigest()


def test_source_block_for_youtube(tmp_path: Path) -> None:
    env = Env(tmp_path, Fakes(upload_date="2025-03-14", channel="Канал Тест"))
    meta = _meta(_done_out(env, env.add()))
    assert meta["source"] == {
        "kind": "youtube",
        "id": "AbCdEfGhI_-",
        "url": "https://www.youtube.com/watch?v=AbCdEfGhI_-",
        "upload_date": "2025-03-14",
        "channel": "Канал Тест",
    }
    assert meta["title"] == "Синтетическая лекция"  # прежние поля meta.json на месте


def test_source_block_nulls_when_platform_gave_nothing(tmp_path: Path) -> None:
    env = Env(tmp_path)
    source = _meta(_done_out(env, env.add()))["source"]
    assert source["upload_date"] is None and source["channel"] is None


def test_keep_media_survives_service_restart(tmp_path: Path) -> None:
    """Служба упала после шага сведений: новая служба поверх той же базы всё равно кладёт media в результат."""
    first = Env(tmp_path, store=CrashingStore(Paths(tmp_path / "home", tmp_path / "out").db, 2))
    job = first.add(keep_media=True)
    with pytest.raises(Crash):
        first.drain()
    first.store.close()
    second = Env(tmp_path)
    assert second.job(job.id).keep_media is True
    assert (_done_out(second, job) / "media.mp4").is_file()


# --- скачивание знает про кадры и keep_media; ход шага; sha256 файла ---


@pytest.mark.parametrize(
    ("frames", "keep_media"),
    [("none", False), ("none", True), ("screen", False), ("slides", False)],  # none без keep_media — звук
)
def test_fetch_gets_frames_mode_and_keep_media(tmp_path: Path, frames: str, keep_media: bool) -> None:
    env = Env(tmp_path)
    _done_out(env, env.add(frames=frames, keep_media=keep_media))
    assert env.fakes.fetch_args == [(frames, keep_media)]


def test_progress_with_same_label_is_throttled_per_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(tmp_path)
    job = env.add()
    now = [100.0]
    monkeypatch.setattr("media_transcribe.app.service.time.monotonic", lambda: now[0])
    loop = asyncio.new_event_loop()
    step = env.service._on_progress  # pyright: ignore[reportPrivateUsage]
    env.service._running[job.id] = _Run(job.id, S.FRAMES, loop, step)  # pyright: ignore[reportPrivateUsage]

    def sent() -> int:
        return sum(1 for e, _ in env.events if e == "job.updated")

    base = sent()
    step(job.id, 0.1, "Кадры: нарезаю")
    step(job.id, 0.2, "Кадры: нарезаю")  # та же подпись, меньше секунды — не рассылается
    now[0] += 0.5
    step(job.id, 0.3, "Кадры: нарезаю")
    assert sent() - base == 1
    assert env.service._running[job.id].fraction == 0.3  # pyright: ignore[reportPrivateUsage]  # состояние — всегда
    step(job.id, 0.4, "Кадры: сравниваю")  # новая подпись — сразу
    assert sent() - base == 2
    now[0] += 1.0
    step(job.id, 0.5, "Кадры: сравниваю")  # секунда прошла
    assert sent() - base == 3
    loop.close()


def test_keep_media_for_file_does_not_hash_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "rec.mp4"
    f.write_bytes(b"local recording bytes")
    sha = hashlib.sha256(b"local recording bytes").hexdigest()
    env = Env(tmp_path)
    env.service.ports = replace(env.fakes.ports, fetcher=_LocalFetcher())
    job = env.add(str(f), keep_media=True, frames="none")  # sha256 считается здесь, один раз
    assert job.key == f"file:{sha}"

    def boom(path: Path) -> str:
        raise AssertionError(f"sha256 посчитан второй раз: {path}")

    monkeypatch.setattr("media_transcribe.app.jobfiles.sha256", boom)
    assert _meta(_done_out(env, job))["sha256"] == sha


def test_job_of_removed_site_dies_with_not_allowed_and_stays_readable(tmp_path: Path) -> None:
    """Задание прежней версии с площадкой, убранной из белого списка (ключ другого вида): служба не падает —
    шаг источника кончается NOT_ALLOWED (постоянная ошибка, `dead`), `show`, `retry` и список читаются."""
    env = Env(tmp_path)
    old, _ = env.store.add(
        NewJob(key="telegram:chan/1", source="https://t.me/chan/1", url="https://t.me/chan/1", title="Старый пост",
               options=Options(frames="none")),
        "2026-12-01T00:00:00+00:00",
    )  # fmt: skip
    assert env.drain() == 1
    dead = env.job(old.id)
    assert dead.state is S.DEAD and dead.error_code == E.NOT_ALLOWED
    assert "telegram" in (dead.error_message or "")
    assert env.fakes.calls == Counter()  # ни yt-dlp, ни программ: шаг не дошёл до порта
    assert asyncio.run(env.service.show(old.id, None))["job"]["error"]["code"] == E.NOT_ALLOWED
    assert env.service.status()["jobs"][0]["id"] == old.id
    env.service.retry(old.id)  # повтор не падает: снова NOT_ALLOWED
    assert env.drain() == 1 and env.job(old.id).state is S.DEAD
    with pytest.raises(MTError) as e:  # и ссылка на такую площадку больше не принимается
        env.add("https://t.me/chan/1")
    assert e.value.code == E.NOT_ALLOWED
    assert env.add(URL).state is S.QUEUED  # остальное работает
