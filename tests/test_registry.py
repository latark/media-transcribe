"""Реестр «уже расшифровывали» (docs/architecture.md, «Реестр и дубли», ADR 0008): миграция и заполнение задним
числом, проверка `add` по ключу, сверка по названию и длительности после сведений, решение `decide`, CLI и сокет."""

import asyncio
import json
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import Fakes, wait_for
from test_cli import Background
from test_service import URL, Env
from test_socket import connect, running

from media_transcribe.adapters.store import SCHEMA_VERSION, SQLiteStore
from media_transcribe.app.ports import JSON, Job, NewJob, Options, RegistryEntry
from media_transcribe.app.service import AlreadyDone
from media_transcribe.cli import EXIT_ALREADY, main
from media_transcribe.core import errors as E
from media_transcribe.core import registry
from media_transcribe.core.errors import MTError
from media_transcribe.core.states import State

S = State
KEY = "youtube:AbCdEfGhI_-"
OTHER = "https://youtu.be/ZZZZZZZZZZZ"
LONG = "Синтетическая лекция"  # название подделки сведений, 20 знаков
WHEN = "2026-12-09T10:00:00.000+00:00"


def _entry(out: Path | None, *, key: str = "vk:-1_2", title: str = LONG, duration: float | None = 3.0,
           done_at: str = WHEN) -> RegistryEntry:  # fmt: skip
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
    return RegistryEntry(key=key, title=title, norm_title=registry.norm_title(title), duration=duration,
                         done_at=done_at, out_dir=str(out) if out else None)  # fmt: skip


def _done(env: Env, target: str = URL, **opts: object) -> int:
    job = env.add(target, **opts)
    env.drain()
    assert env.job(job.id).state is S.DONE
    return job.id


def _add(env: Env, target: str = URL, **opts: object) -> Job | JSON:
    """`add` с проверкой реестра: задание или исключение «уже расшифровано»."""
    try:
        job, _ = asyncio.run(env.service.add(target, Options(check=True, **opts)))  # pyright: ignore[reportArgumentType]
    except AlreadyDone as done:
        return done.view
    return job


@pytest.fixture
def short_root() -> Iterator[Path]:
    root = Path(tempfile.mkdtemp(prefix="mt-"))  # короткий путь: сокет на macOS не длиннее 103 байт
    yield root
    shutil.rmtree(root, ignore_errors=True)


# --- чистые правила ---


def test_norm_title_and_comparable() -> None:
    assert registry.norm_title("  Ёлки-палки: ЛЕКЦИЯ №1!! ") == "елки палки лекция 1"
    assert registry.norm_title("Lecture — Part_2") == "lecture part 2"
    assert registry.comparable("a" * 12) and not registry.comparable("a" * 11)


def test_same_length_tolerance() -> None:
    assert registry.same_length(100.0, 119.0)  # ±20 с
    assert not registry.same_length(100.0, 121.0)
    assert registry.same_length(3600.0, 3700.0)  # 3 % от часа — 108 с
    assert not registry.same_length(3600.0, 3720.0)
    assert not registry.same_length(None, 100.0) and not registry.same_length(0.0, 0.0)


# --- база ---


def test_migration_5_adds_registry_to_old_base(tmp_path: Path) -> None:
    path = tmp_path / "q.sqlite3"
    store = SQLiteStore(path)
    job, _ = store.add(NewJob(key="k", source="s", url="u", title="t", options=Options()), WHEN)
    store.close()
    db = sqlite3.connect(path)
    db.execute("DROP TABLE registry")
    db.execute("ALTER TABLE jobs DROP COLUMN check_registry")
    db.execute("ALTER TABLE jobs DROP COLUMN duplicate")
    db.execute("ALTER TABLE jobs DROP COLUMN rev")  # столбец миграции 6
    db.execute("ALTER TABLE jobs DROP COLUMN engine")  # столбец миграции 7
    db.execute("ALTER TABLE jobs DROP COLUMN hotwords")  # столбец миграции 8
    db.execute("PRAGMA user_version=4")
    db.commit()
    db.close()
    store = SQLiteStore(path)
    assert store.schema_version() == SCHEMA_VERSION == 8
    old = store.get(job.id)
    assert old is not None and old.check_registry is False and old.duplicate is None
    assert store.registry_put(_entry(None, key="k"), replace=False)
    assert not store.registry_put(_entry(None, key="k", title="другое"), replace=False)  # прежняя не меняется
    got = store.registry_get("k")
    assert got is not None and got.title == LONG
    assert store.registry_put(_entry(None, key="k", title="другое название"), replace=True)
    got = store.registry_get("k")
    assert got is not None and got.title == "другое название"


def test_check_flag_stored_only_with_check_and_without_again(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "q.sqlite3")
    new = NewJob(key="a", source="s", url="u", title="t", options=Options(check=True))
    a, _ = store.add(new, WHEN)
    b, _ = store.add(NewJob(key="b", source="s", url="u", title="t", options=Options(check=True, again=True)), WHEN)
    c, _ = store.add(NewJob(key="c", source="s", url="u", title="t", options=Options()), WHEN)
    assert [a.check_registry, b.check_registry, c.check_registry] == [True, False, False]


# --- запись и заполнение задним числом ---


def test_done_job_written_to_registry(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job_id = _done(env)
    entry = env.store.registry_get(KEY)
    job = env.job(job_id)
    assert entry is not None
    assert entry.title == LONG and entry.norm_title == "синтетическая лекция"
    assert entry.out_dir == job.result_dir and entry.duration == 3.0
    assert entry.source_url == job.url and entry.done_at == job.updated


def test_backfill_from_done_jobs_and_folders_idempotent(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job_id = _done(env)
    with env.store._tx():  # pyright: ignore[reportPrivateUsage] — готовое задание без строки: как до миграции 5
        env.store._db.execute("DELETE FROM registry")  # pyright: ignore[reportPrivateUsage]
    # Папка с блоком source (как пишет служба) и старая папка без него.
    with_source = env.paths.out_root / "2026-11-01 vk"
    with_source.mkdir(parents=True)
    meta = {"title": "Лекция из вк про торги", "duration": 600.0,
            "source": {"kind": "vk", "id": "-1_2", "url": "https://vk.com/video-1_2"}}  # fmt: skip
    (with_source / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    legacy = env.paths.out_root / "2025-01-01 старая"
    legacy.mkdir()
    (legacy / "meta.json").write_text(json.dumps({"duration": 1200}), encoding="utf-8")
    os.utime(legacy / "meta.json", (1_700_000_000, 1_700_000_000))
    (env.paths.out_root / "без meta").mkdir()  # без meta.json — не запись
    (env.paths.out_root / "битая").mkdir()
    (env.paths.out_root / "битая" / "meta.json").write_text("{", encoding="utf-8")

    assert asyncio.run(env.service.sync_registry()) == 3
    job = env.job(job_id)
    from_job = env.store.registry_get(KEY)
    assert from_job is not None and from_job.out_dir == job.result_dir  # папку задания не дублирует
    vk = env.store.registry_get("vk:-1_2")
    assert vk is not None and vk.title == "Лекция из вк про торги" and vk.source_url == "https://vk.com/video-1_2"
    old = env.store.registry_get(registry.legacy_key("2025-01-01 старая"))
    assert old is not None and old.title == "2025-01-01 старая" and old.duration == 1200.0
    assert old.done_at.startswith("2023-11-14T22:13:20")
    assert env.store.registry_get(registry.legacy_key("без meta")) is None
    assert asyncio.run(env.service.sync_registry()) == 0  # повтор ничего не добавляет


def test_legacy_row_matches_only_by_title(tmp_path: Path) -> None:
    env = Env(tmp_path)
    out = env.paths.out_root / "старое"
    env.store.registry_put(_entry(out, key=registry.legacy_key("старое")), replace=False)
    job = _add(env)
    assert not isinstance(job, dict)  # ключ legacy: никогда не равен ключу записи
    env.drain()
    paused = env.store.get(1)
    assert paused is not None and paused.state is S.PAUSED and paused.pause_reason == "duplicate"


def test_run_fills_registry_at_start(tmp_path: Path) -> None:
    env = Env(tmp_path)
    folder = env.paths.out_root / "папка"
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({"title": LONG}), encoding="utf-8")

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(env.service.run(stop))
        await wait_for(lambda: env.store.registry_get(registry.legacy_key("папка")) is not None)
        stop.set()
        await task

    asyncio.run(go())
    assert env.store.registry_get(registry.legacy_key("папка")) is not None


def test_backfill_skips_folder_already_in_registry(tmp_path: Path) -> None:
    """Папка уже записана под своим ключом: без блока source она не получает второй строки legacy."""
    env = Env(tmp_path)
    folder = env.paths.out_root / "папка"
    env.store.registry_put(_entry(folder, key="vk:-1_2"), replace=False)
    (folder / "meta.json").write_text(json.dumps({"title": LONG}), encoding="utf-8")
    assert asyncio.run(env.service.sync_registry()) == 0
    assert env.store.registry_get(registry.legacy_key("папка")) is None


# --- add по ключу ---


def test_add_by_key_already_without_job(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job_id = _done(env)
    out = env.job(job_id).result_dir
    view = _add(env, "https://youtu.be/AbCdEfGhI_-")
    assert isinstance(view, dict)
    assert view["key"] == KEY and view["out_dir"] == out and view["match"] == "key"
    assert view["title"] == LONG and view["done_at"] == env.job(job_id).updated
    assert [j.id for j in env.store.recent(10)] == [job_id]  # нового задания нет
    assert env.fakes.calls["probe"] == 1  # сети не было


def test_add_again_redoes(tmp_path: Path) -> None:
    env = Env(tmp_path)
    first = _done(env)
    job = _add(env, again=True)
    assert not isinstance(job, dict)
    assert job.id != first and job.state is S.QUEUED
    assert env.job(first).state is S.CANCELLED


def test_add_when_result_folder_deleted_is_not_repeat(tmp_path: Path) -> None:
    env = Env(tmp_path)
    first = _done(env)
    shutil.rmtree(env.job(first).result_dir or "")
    job = _add(env)
    assert not isinstance(job, dict)
    assert job.id != first
    assert env.job(first).state is S.CANCELLED  # прежнее готовое — в отмену, как с again


def test_add_done_job_without_registry_row_already(tmp_path: Path) -> None:
    """Готовое задание есть, а строки в реестре нет (до заполнения): повтор узнаётся по заданию."""
    env = Env(tmp_path)
    job_id = _done(env)
    with env.store._tx():  # pyright: ignore[reportPrivateUsage]
        env.store._db.execute("DELETE FROM registry")  # pyright: ignore[reportPrivateUsage]
    view = _add(env)
    assert isinstance(view, dict) and view["out_dir"] == env.job(job_id).result_dir


def test_add_registry_only_entry_already(tmp_path: Path) -> None:
    """Задания в базе нет (`forget`, другая база), строка реестра с папкой — повтор."""
    env = Env(tmp_path)
    env.store.registry_put(_entry(tmp_path / "r", key=KEY), replace=False)
    view = _add(env)
    assert isinstance(view, dict) and view["out_dir"] == str(tmp_path / "r")


def test_add_live_job_returned_as_before(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.store.registry_put(_entry(tmp_path / "r", key=KEY), replace=False)
    first = env.add()  # без check: задание в очереди
    job, existing = asyncio.run(env.service.add(URL, Options(check=True)))
    assert existing and job.id == first.id


def test_add_without_check_keeps_old_behaviour(tmp_path: Path) -> None:
    """expert-corpus шлёт `add` без `check`: готовое возвращается как есть, `existing: true`, без `already`."""
    env = Env(tmp_path)
    first = _done(env)
    job, existing = asyncio.run(env.service.add(URL, Options()))
    assert existing and job.id == first and job.state is S.DONE
    # И названия без check не сверяются.
    second = env.add(OTHER)
    env.drain()
    assert env.job(second.id).state is S.DONE


def test_forget_keeps_registry(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job_id = _done(env)
    asyncio.run(env.service.forget(job_id))
    assert env.store.registry_get(KEY) is not None
    assert isinstance(_add(env), dict)


# --- сверка по названию ---


def _paused(env: Env, job_id: int) -> None:
    job = env.job(job_id)
    assert job.state is S.PAUSED and job.pause_reason == "duplicate" and job.step is S.SUBTITLES


def test_title_match_pauses_and_alerts(tmp_path: Path) -> None:
    env = Env(tmp_path)
    first = _done(env)
    job = _add(env, OTHER)
    assert not isinstance(job, dict)
    env.drain()
    second = env.job(2)
    _paused(env, second.id)
    assert env.fakes.calls["probe"] == 2 and env.fakes.calls["subtitles"] == 1  # дальше сведений не пошло
    dup = second.duplicate
    assert dup is not None and dup["key"] == KEY and dup["match"] == "title" and dup["count"] == 1
    assert dup["out_dir"] == env.job(first).result_dir
    alert = env.alerts()[-1]
    assert alert["code"] == E.DUPLICATE and alert["job"] == second.id
    assert alert["body"].startswith(f"{LONG}, ")
    view = env.service.job_view(second)
    assert view["pause_reason"] == "duplicate" and view["duplicate"] == dup
    assert view["step_label"] == "Похоже, уже расшифровано"


def test_title_no_match(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.store.registry_put(_entry(tmp_path / "r", title="Совсем другая лекция про землю"), replace=False)
    _add(env)
    env.drain()
    assert env.job(1).state is S.DONE


def test_title_match_duration_differs(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.store.registry_put(_entry(tmp_path / "r", duration=60.0), replace=False)  # подделка — 3 с
    _add(env)
    env.drain()
    assert env.job(1).state is S.DONE


def test_short_title_not_compared(tmp_path: Path) -> None:
    env = Env(tmp_path, Fakes(title="Лекция 1"))
    env.store.registry_put(_entry(tmp_path / "r", title="Лекция 1"), replace=False)
    _add(env)
    env.drain()
    assert env.job(1).state is S.DONE


def test_title_match_with_deleted_folder_not_counted(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.store.registry_put(_entry(None), replace=False)  # папки нет
    _add(env)
    env.drain()
    assert env.job(1).state is S.DONE


def test_several_candidates_first_shown(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.store.registry_put(_entry(tmp_path / "a", key="vk:a", done_at="2026-12-01T00:00:00+00:00"), replace=False)
    env.store.registry_put(_entry(tmp_path / "b", key="vk:b", done_at="2026-12-05T00:00:00+00:00"), replace=False)
    _add(env)
    env.drain()
    _paused(env, 1)
    dup = env.job(1).duplicate
    assert dup is not None and dup["key"] == "vk:b" and dup["count"] == 2  # новее — первой
    assert "(и ещё 1)" in str(env.alerts()[-1]["body"])


def test_same_key_not_counted_as_title_match(tmp_path: Path) -> None:
    """С `again` та же запись не спрашивается: её строка в реестре — с тем же ключом."""
    env = Env(tmp_path)
    _done(env)
    _add(env, again=True)
    env.drain()
    assert env.job(2).state is S.DONE


def test_own_key_row_not_counted_as_title_match(tmp_path: Path) -> None:
    """Строка реестра с ключом самого задания (появилась, пока оно ждало) — не повод спрашивать."""
    env = Env(tmp_path)
    _add(env)
    env.store.registry_put(_entry(tmp_path / "r", key=KEY), replace=False)
    env.drain()
    assert env.job(1).state is S.DONE


def test_title_equal_to_source_not_compared(tmp_path: Path) -> None:
    env = Env(tmp_path, Fakes(title=URL))
    env.store.registry_put(_entry(tmp_path / "r", title=URL), replace=False)
    _add(env)
    env.drain()
    assert env.job(1).state is S.DONE


# --- решение ---


def test_decide_continue(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.store.registry_put(_entry(tmp_path / "r"), replace=False)
    _add(env)
    env.drain()
    _paused(env, 1)
    asyncio.run(env.service.decide(1, "continue"))
    job = env.job(1)
    assert job.state is S.SUBTITLES and job.pause_reason is None and job.duplicate is None
    env.drain()
    assert env.job(1).state is S.DONE
    assert env.fakes.calls["probe"] == 1  # сведения не повторялись


def test_decide_cancel(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.store.registry_put(_entry(tmp_path / "r"), replace=False)
    _add(env)
    env.drain()
    asyncio.run(env.service.decide(1, "cancel"))
    assert env.job(1).state is S.CANCELLED
    assert not env.paths.job_dir(1).exists()


def test_decide_bad_state_and_action(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = env.add()
    with pytest.raises(MTError) as err:
        asyncio.run(env.service.decide(job.id, "continue"))
    assert err.value.code == E.BAD_REQUEST
    env.service.pause(job.id)  # пауза владельца — не решение о повторе
    with pytest.raises(MTError):
        asyncio.run(env.service.decide(job.id, "continue"))
    env.store.registry_put(_entry(tmp_path / "r"), replace=False)
    _add(env, OTHER)
    env.drain()
    with pytest.raises(MTError) as err:
        asyncio.run(env.service.decide(2, "maybe"))
    assert err.value.code == E.BAD_REQUEST


def test_resume_clears_duplicate(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.store.registry_put(_entry(tmp_path / "r"), replace=False)
    _add(env)
    env.drain()
    env.service.resume(1)
    assert env.job(1).duplicate is None and env.job(1).state is S.SUBTITLES


# --- сокет и CLI ---


def test_socket_add_check_already_and_decide(short_root: Path) -> None:
    async def go() -> None:
        async with running(short_root) as (paths, service):
            out = short_root / "res"
            service.store.registry_put(_entry(out, key=KEY), replace=False)
            cli = await connect(paths)
            await cli.request("hello", {"v": 1, "client": "test"})
            res = await cli.request("add", {"target": URL, "check": True})
            assert res["ok"] and set(res["result"]) == {"already"}
            assert res["result"]["already"]["out_dir"] == str(out)
            plain = await cli.request("add", {"target": URL})  # без check — задание, как для expert-corpus
            assert plain["ok"] and plain["result"]["job"]["key"] == KEY
            bad = await cli.request("decide", {"job": plain["result"]["job"]["id"], "action": "continue"})
            assert not bad["ok"] and bad["error"]["code"] == E.BAD_REQUEST
            wrong = await cli.request("decide", {"job": 1, "action": "maybe"})
            assert not wrong["ok"] and wrong["error"]["code"] == E.BAD_REQUEST
            assert wrong["error"]["message"].startswith("action")  # операция есть, отказ — по action

    asyncio.run(go())


def test_cli_add_already_exit_4(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home) as bg:
        store = SQLiteStore(bg.paths.db)
        out = home / "готово"
        store.registry_put(_entry(out, key=KEY), replace=False)
        store.close()
        assert main(["add", URL]) == EXIT_ALREADY == 4
        text = capsys.readouterr().out
        assert "уже расшифровано 09.12.2026" in text and str(out) in text and "--again" in text
        assert main(["add", URL, "--again"]) == 0
        assert main(["decide", "1", "continue"]) != 0  # не ждёт решения
