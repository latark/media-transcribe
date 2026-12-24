"""Версия строки задания `rev` (схема 6): миграция старой базы, прибавка на каждой записи, CAS по версии.
Записи синтетические."""

import sqlite3
from pathlib import Path

from media_transcribe.adapters import store as store_mod
from media_transcribe.adapters.store import SCHEMA_VERSION, SQLiteStore
from media_transcribe.core.jobs import NewJob, Options
from media_transcribe.core.states import State

S = State
NOW = "2026-12-10T10:00:00.000+00:00"
OLD = store_mod._MIGRATIONS[:5]  # pyright: ignore[reportPrivateUsage] — схема 5 ровно как у выпущенной службы


def _new(key: str = "youtube:AbCdEfGhI_-") -> NewJob:
    return NewJob(key=key, source="https://x", url="https://x", title="t", options=Options(now=False))


def _base_v5(path: Path) -> None:
    """Копия базы схемы 5: те же миграции 1–5, одно задание в probing — как у службы до версии строки."""
    db = sqlite3.connect(path)
    for i, script in enumerate(OLD):
        db.executescript(f"BEGIN;\n{script}\nPRAGMA user_version={i + 1};\nCOMMIT;")
    db.execute(
        "INSERT INTO jobs (key, source, url, title, state, step, frames, every, subs, out, created, updated)"
        " VALUES ('youtube:old', 'https://x', 'https://x', 'старое', 'probing', 'probing', '[]', NULL, '[]', NULL,"
        " ?, ?)",
        (NOW, NOW),
    )
    db.commit()
    db.close()


def test_migration_6_adds_rev_to_v5_base(tmp_path: Path) -> None:
    path = tmp_path / "q.sqlite3"
    _base_v5(path)
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 5
    db.close()
    store = SQLiteStore(path)
    assert store.schema_version() == SCHEMA_VERSION == 7
    [old] = store.active()
    assert (old.title, old.state, old.rev) == ("старое", S.PROBING, 0)  # данные на месте, версия с нуля
    moved = store.update(old.id, S.PROBING, NOW, rev=0, state=S.SUBTITLES, step=S.SUBTITLES)
    assert moved is not None and moved.rev == 1
    store.close()
    again = SQLiteStore(path)  # повторное открытие миграцию не повторяет
    assert again.schema_version() == SCHEMA_VERSION
    job = again.get(old.id)
    assert job is not None and job.rev == 1


def test_every_update_bumps_rev(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "q.sqlite3")
    job, _ = store.add(_new(), NOW)
    assert job.rev == 0
    a = store.update(job.id, S.QUEUED, NOW, title="раз")  # без `rev` — только по состоянию, как прежде
    b = store.update(job.id, S.QUEUED, NOW, title="два")
    assert a is not None and b is not None
    assert (a.rev, b.rev) == (1, 2)


def test_stale_rev_writes_nothing(tmp_path: Path) -> None:
    """Состояние то же, версия другая (пауза и снятие паузы между чтением и записью) — запись не проходит."""
    store = SQLiteStore(tmp_path / "q.sqlite3")
    job, _ = store.add(_new(), NOW)
    running = store.update(job.id, S.QUEUED, NOW, rev=job.rev, state=S.PROBING, step=S.PROBING)
    assert running is not None
    paused = store.update(job.id, S.PROBING, NOW, state=S.PAUSED, pause_reason="user")
    assert paused is not None
    back = store.update(job.id, S.PAUSED, NOW, state=S.PROBING, pause_reason=None)
    assert back is not None and back.state is running.state
    assert store.update(job.id, S.PROBING, NOW, rev=running.rev, state=S.SUBTITLES) is None
    got = store.get(job.id)
    assert got is not None and (got.state, got.rev) == (S.PROBING, back.rev)
    assert store.update(job.id, S.PROBING, NOW, rev=back.rev, state=S.SUBTITLES) is not None
