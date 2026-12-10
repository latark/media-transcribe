import sqlite3
from pathlib import Path

import pytest

from media_transcribe.adapters.store import SCHEMA_VERSION, SQLiteStore
from media_transcribe.app.ports import Attempt, NewJob, Options
from media_transcribe.core.states import State

NOW = "2026-12-04T10:00:00.000+00:00"


def _new(key: str = "youtube:AbCdEfGhI_-") -> NewJob:
    return NewJob(key=key, source="https://x", url="https://x", title="t", options=Options(now=False))


def test_schema_and_wal(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "q.sqlite3")
    assert store.schema_version() == SCHEMA_VERSION
    store.close()
    db = sqlite3.connect(tmp_path / "q.sqlite3")
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    db.close()
    # Повторное открытие не применяет миграции заново.
    SQLiteStore(tmp_path / "q.sqlite3").close()


def test_context_manager_closes_connection(tmp_path: Path) -> None:
    with SQLiteStore(tmp_path / "q.sqlite3") as store:
        assert store.schema_version() == SCHEMA_VERSION
    with pytest.raises(sqlite3.ProgrammingError):
        store.schema_version()


def test_newer_schema_refused(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "q.sqlite3")
    db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    db.close()
    with pytest.raises(RuntimeError, match="новее"):
        SQLiteStore(tmp_path / "q.sqlite3")


def test_lang_column_added_to_old_base(tmp_path: Path) -> None:
    """База версии 1 (без языка) получает столбцы миграциями 2 и 3; старое задание — lang None, задаётся потом."""
    store = SQLiteStore(tmp_path / "q.sqlite3")
    job, _ = store.add(_new(), NOW)
    store.close()
    db = sqlite3.connect(tmp_path / "q.sqlite3")
    db.execute("ALTER TABLE jobs DROP COLUMN lang")
    db.execute("ALTER TABLE jobs DROP COLUMN keep_media")
    db.execute("ALTER TABLE jobs DROP COLUMN check_registry")  # столбцы и таблица миграции 5
    db.execute("ALTER TABLE jobs DROP COLUMN duplicate")
    db.execute("ALTER TABLE jobs DROP COLUMN rev")  # столбец миграции 6
    db.execute("DROP TABLE registry")
    db.execute("PRAGMA user_version=1")
    db.commit()
    db.close()
    store = SQLiteStore(tmp_path / "q.sqlite3")
    assert store.schema_version() == SCHEMA_VERSION == 6
    old = store.get(job.id)
    assert old is not None and old.lang is None
    assert store.update(job.id, State.QUEUED, NOW, lang="en")
    got = store.get(job.id)
    assert got is not None and got.lang == "en"


def test_lang_from_options(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "q.sqlite3")
    new = NewJob(key="k", source="https://x", url="https://x", title="t", options=Options(lang="de"))
    job, _ = store.add(new, NOW)
    assert job.lang == "de"


def test_duplicate_key_returns_existing(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "q.sqlite3")
    a, existed_a = store.add(_new(), NOW)
    b, existed_b = store.add(_new(), NOW)
    assert (existed_a, existed_b) == (False, True)
    assert a.id == b.id
    assert a.state is State.QUEUED


def test_cancelled_key_can_be_added_again(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "q.sqlite3")
    a, _ = store.add(_new(), NOW)
    assert store.update(a.id, State.QUEUED, NOW, state=State.CANCELLED)
    b, existed = store.add(_new(), NOW)
    assert not existed
    assert b.id != a.id
    # Две живые записи с одним ключом база не допустит.
    with pytest.raises(sqlite3.IntegrityError):
        store.update(a.id, State.CANCELLED, NOW, state=State.QUEUED)


def test_update_is_compare_and_set(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "q.sqlite3")
    job, _ = store.add(_new(), NOW)
    moved = store.update(job.id, State.QUEUED, NOW, state=State.PROBING, step=State.PROBING)
    assert moved is not None
    assert moved.state is State.PROBING
    assert store.update(job.id, State.QUEUED, NOW, state=State.PAUSED) is None
    with pytest.raises(ValueError, match="неизвестные"):
        store.update(job.id, State.PROBING, NOW, key="other")


def test_attempts_and_kv(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "q.sqlite3")
    job, _ = store.add(_new(), NOW)
    store.add_attempt(Attempt(job.id, State.FETCHING, 1, NOW, NOW, False, "NETWORK", "сеть", "вывод"))
    [a] = store.attempts(job.id)
    assert (a.step, a.ok, a.code, a.output) == (State.FETCHING, False, "NETWORK", "вывод")
    assert store.queue_get("pause_reasons") is None
    store.queue_set("pause_reasons", ["user"])
    assert store.queue_get("pause_reasons") == ["user"]
    store.set_setting("extra_hosts", ["example.org"])
    assert store.setting("extra_hosts") == ["example.org"]


def test_active_orders_now_first(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "q.sqlite3")
    a, _ = store.add(_new("url:a"), NOW)
    b, _ = store.add(NewJob("url:b", "https://b", "https://b", "b", Options(now=True)), NOW)
    assert [j.id for j in store.active()] == [b.id, a.id]


def test_keep_media_stored_and_survives_reopen(tmp_path: Path) -> None:
    """keep_media лежит в базе: после перезапуска очереди (новое соединение) задание его помнит; по умолчанию — нет."""
    path = tmp_path / "q.sqlite3"
    store = SQLiteStore(path)
    keep, _ = store.add(NewJob("youtube:k", "https://x", "https://x", "t", Options(keep_media=True)), NOW)
    plain, _ = store.add(_new("youtube:p"), NOW)
    assert keep.keep_media is True and plain.keep_media is False
    store.close()
    again = SQLiteStore(path)
    got, other = again.get(keep.id), again.get(plain.id)
    assert got is not None and got.keep_media is True
    assert other is not None and other.keep_media is False
    assert [j.keep_media for j in again.recent(10)] == [False, True]


_OLD_JOBS = """
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY, key TEXT NOT NULL, source TEXT NOT NULL, url TEXT, title TEXT NOT NULL,
    state TEXT NOT NULL, step TEXT NOT NULL, frames TEXT NOT NULL, every INTEGER, subs TEXT NOT NULL, out TEXT,
    now INTEGER NOT NULL DEFAULT 0, attempt INTEGER NOT NULL DEFAULT 0, error_code TEXT, error_message TEXT,
    next_try_at TEXT, pause_reason TEXT, result_dir TEXT, created TEXT NOT NULL, updated TEXT NOT NULL,
    lang TEXT, keep_media INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX jobs_key_live ON jobs(key) WHERE state != 'cancelled';
CREATE INDEX jobs_state ON jobs(state);
CREATE TABLE attempts (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE, step TEXT NOT NULL,
    attempt INTEGER NOT NULL, started TEXT NOT NULL, finished TEXT NOT NULL, ok INTEGER NOT NULL,
    code TEXT, message TEXT, output TEXT
);
CREATE INDEX attempts_job ON attempts(job_id);
CREATE TABLE queue_state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def _job_row(i: int, key: str, state: str = "done") -> tuple[object, ...]:
    return (i, key, "https://x", "https://x", "t", state, "probing", "[]", None, "[]", None, NOW, NOW)


def _old_base(path: Path) -> None:
    """База версии 3 без AUTOINCREMENT: задания 1–11 удалены, осталось 12 и 13 (с попытками); 14 удалено последним."""
    db = sqlite3.connect(path)
    db.executescript(_OLD_JOBS)
    ins = (
        "INSERT INTO jobs (id, key, source, url, title, state, step, frames, every, subs, out, created, updated)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    db.execute(ins, _job_row(12, "k12"))
    db.execute(ins, _job_row(13, "k13"))
    db.execute(ins, _job_row(14, "k14"))
    for job_id in (12, 12, 13):
        db.execute(
            "INSERT INTO attempts (job_id, step, attempt, started, finished, ok) VALUES (?,?,?,?,?,1)",
            (job_id, "probing", 1, NOW, NOW),
        )
    db.execute("DELETE FROM jobs WHERE id=14")
    db.execute("INSERT INTO settings VALUES ('s', '1')")
    db.execute("PRAGMA user_version=3")
    db.commit()
    db.close()


def test_new_base_numbers_never_repeat(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "q.sqlite3")
    first, _ = store.add(_new("a"), NOW)
    second, _ = store.add(_new("b"), NOW)
    assert store.update(second.id, State.QUEUED, NOW, state=State.CANCELLED)
    assert store.delete(second.id, State.CANCELLED)
    third, _ = store.add(_new("c"), NOW)
    assert first.id < second.id < third.id


def test_autoincrement_migration_keeps_data_and_never_reuses_numbers(tmp_path: Path) -> None:
    path = tmp_path / "q.sqlite3"
    _old_base(path)
    store = SQLiteStore(path)
    assert store.schema_version() == SCHEMA_VERSION
    assert [j.id for j in store.recent(10)] == [13, 12]
    assert [a.attempt for a in store.attempts(12)] == [1, 1] and len(store.attempts(13)) == 1
    assert store.setting("s") == 1
    new, _ = store.add(_new("k-new"), NOW)
    assert new.id > 13
    store.close()
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert db.execute("SELECT seq FROM sqlite_sequence WHERE name='jobs'").fetchone()[0] == new.id
    indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"jobs_key_live", "jobs_state", "attempts_job"} <= indexes
    # Номер удалённого последнего задания больше не достаётся другому.
    db.close()
    store = SQLiteStore(path)
    assert store.update(new.id, State.QUEUED, NOW, state=State.CANCELLED)
    assert store.delete(new.id, State.CANCELLED)
    again, _ = store.add(_new("k-again"), NOW)
    assert again.id > new.id


def test_autoincrement_migration_runs_once(tmp_path: Path) -> None:
    path = tmp_path / "q.sqlite3"
    _old_base(path)
    SQLiteStore(path).close()
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE marker (x)")  # повторная миграция пересоздала бы jobs, но marker переживёт всё
    db.execute("UPDATE sqlite_sequence SET seq=50 WHERE name='jobs'")
    db.commit()
    db.close()
    store = SQLiteStore(path)
    new, _ = store.add(_new("k-next"), NOW)
    assert new.id == 51  # повторная миграция сбросила бы счётчик до max(id) = 13
