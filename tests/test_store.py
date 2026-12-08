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
    db.execute("PRAGMA user_version=1")
    db.commit()
    db.close()
    store = SQLiteStore(tmp_path / "q.sqlite3")
    assert store.schema_version() == SCHEMA_VERSION == 3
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
