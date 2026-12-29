"""Очередь в SQLite (ADR 0004): WAL, пишет только служба, короткие транзакции, схема по `user_version`.

Таблицы: `jobs` (ключ дубля уникален среди неотменённых заданий), `attempts` (вывод каждой попытки шага),
`queue_state` (пауза очереди и её причины, проба Krisp), `settings` (настройки владельца). Значения
`queue_state` и `settings` — JSON. `registry` — реестр «уже расшифровывали» (ключ, название, длительность, папка
результата): строки не уходят ни с `forget`, ни с самоуборкой.

Строка задания — `core.jobs.Job`; столбец `rev` — её версия: каждая запись `update` прибавляет единицу, и `update`
с `rev` пишет, только если версия не менялась (CAS вместе с ожидаемым состоянием, схема 6).
"""

import contextlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Self

from ..core.jobs import Attempt, Job, JobFields, NewJob, RegistryEntry
from ..core.states import STEPS, State

# Миграции по номеру `user_version`: элемент i переводит схему с версии i на i + 1.
_MIGRATIONS: tuple[str, ...] = (
    """
    CREATE TABLE jobs (
        id INTEGER PRIMARY KEY,
        key TEXT NOT NULL,
        source TEXT NOT NULL,
        url TEXT,
        title TEXT NOT NULL,
        state TEXT NOT NULL,
        step TEXT NOT NULL,
        frames TEXT NOT NULL,
        every INTEGER,
        subs TEXT NOT NULL,
        out TEXT,
        now INTEGER NOT NULL DEFAULT 0,
        attempt INTEGER NOT NULL DEFAULT 0,
        error_code TEXT,
        error_message TEXT,
        next_try_at TEXT,
        pause_reason TEXT,
        result_dir TEXT,
        created TEXT NOT NULL,
        updated TEXT NOT NULL
    );
    -- Ключ дубля уникален среди живых заданий: отменённое не мешает добавить ссылку заново.
    CREATE UNIQUE INDEX jobs_key_live ON jobs(key) WHERE state != 'cancelled';
    CREATE INDEX jobs_state ON jobs(state);
    CREATE TABLE attempts (
        id INTEGER PRIMARY KEY,
        job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        step TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        started TEXT NOT NULL,
        finished TEXT NOT NULL,
        ok INTEGER NOT NULL,
        code TEXT,
        message TEXT,
        output TEXT
    );
    CREATE INDEX attempts_job ON attempts(job_id);
    CREATE TABLE queue_state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
    """,
    # 2: язык расшифровки задания (05.12.2026); NULL — выбрать на шаге сведений (core/language.py).
    "ALTER TABLE jobs ADD COLUMN lang TEXT;",
    # 3: оставить исходный файл записи в папке результата (09.12.2026).
    "ALTER TABLE jobs ADD COLUMN keep_media INTEGER NOT NULL DEFAULT 0;",
    # 4: номера заданий не повторяются (09.12.2026). SQLite не добавляет AUTOINCREMENT через ALTER, поэтому таблицу
    # пересоздаём с теми же id; `sqlite_sequence` получает max(id). Ссылки `attempts.job_id` остаются: имя то же.
    # Внешние ключи на время миграции выключает `_migrate` (иначе DROP TABLE каскадом сотрёт попытки).
    """
    CREATE TABLE jobs_new (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        key TEXT NOT NULL,
        source TEXT NOT NULL,
        url TEXT,
        title TEXT NOT NULL,
        state TEXT NOT NULL,
        step TEXT NOT NULL,
        frames TEXT NOT NULL,
        every INTEGER,
        subs TEXT NOT NULL,
        out TEXT,
        now INTEGER NOT NULL DEFAULT 0,
        attempt INTEGER NOT NULL DEFAULT 0,
        error_code TEXT,
        error_message TEXT,
        next_try_at TEXT,
        pause_reason TEXT,
        result_dir TEXT,
        created TEXT NOT NULL,
        updated TEXT NOT NULL,
        lang TEXT,
        keep_media INTEGER NOT NULL DEFAULT 0
    );
    INSERT INTO jobs_new (
        id, key, source, url, title, state, step, frames, every, subs, out, now, attempt, error_code,
        error_message, next_try_at, pause_reason, result_dir, created, updated, lang, keep_media
    ) SELECT
        id, key, source, url, title, state, step, frames, every, subs, out, now, attempt, error_code,
        error_message, next_try_at, pause_reason, result_dir, created, updated, lang, keep_media
    FROM jobs;
    DROP TABLE jobs;
    ALTER TABLE jobs_new RENAME TO jobs;
    CREATE UNIQUE INDEX jobs_key_live ON jobs(key) WHERE state != 'cancelled';
    CREATE INDEX jobs_state ON jobs(state);
    """,
    # 5: реестр «уже расшифровывали» (10.12.2026, ADR 0008). Отдельная таблица: `forget` и самоуборка стирают
    # задания, а память о готовой записи остаётся. Заполнение задним числом (готовые задания и папки результатов)
    # делает служба при старте (`Service.sync_registry`): нормализовать название SQL не умеет.
    # `jobs.check_registry` — задание сверяется с реестром по названию после сведений; `jobs.duplicate` — JSON
    # похожей записи, пока задание ждёт решения (пауза с причиной `duplicate`).
    """
    CREATE TABLE registry (
        key TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        norm_title TEXT NOT NULL,
        duration REAL,
        done_at TEXT NOT NULL,
        out_dir TEXT,
        source_url TEXT,
        lang TEXT
    );
    CREATE INDEX registry_norm_title ON registry(norm_title);
    ALTER TABLE jobs ADD COLUMN check_registry INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE jobs ADD COLUMN duplicate TEXT;
    """,
    # 6: версия строки задания (10.12.2026). Каждая запись `update` прибавляет единицу; служба пишет итог шага
    # с ожидаемой версией (CAS): пауза и снятие паузы во время шага вернут прежнее состояние, но не прежнюю версию.
    "ALTER TABLE jobs ADD COLUMN rev INTEGER NOT NULL DEFAULT 0;",
    # 7: движок задания из `add --engine` (25.12.2026, ADR 0009); NULL — по настройке `engine` службы.
    "ALTER TABLE jobs ADD COLUMN engine TEXT;",
    # 8: свои термины задания из `add --hotword` (28.12.2026), JSON-список; NULL — нет своих.
    "ALTER TABLE jobs ADD COLUMN hotwords TEXT;",
)

SCHEMA_VERSION = len(_MIGRATIONS)

# Какие поля меняет `update`: ровно ключи `JobFields` (core/jobs.py) — один список для pyright и для проверки
# во время работы.
_JOB_FIELDS = JobFields.__required_keys__ | JobFields.__optional_keys__
_ACTIVE = tuple(str(s) for s in (State.QUEUED, State.FAILED, *STEPS))


def backup(source: Path, dest: Path) -> None:
    """Целая копия базы средствами SQLite (учитывает WAL); прежнее содержимое `dest` заменяется."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(source)) as src, contextlib.closing(sqlite3.connect(dest)) as dst:
        src.backup(dst)
    dest.chmod(0o600)


def schema_of(path: Path) -> int:
    """Номер схемы базы, не открывая её как очередь (без миграций)."""
    with contextlib.closing(sqlite3.connect(path)) as db:
        return int(db.execute("PRAGMA user_version").fetchone()[0])


class SQLiteStore:
    """Реализация `app.ports.Store`. Соединение одно и живёт в потоке службы (цикл asyncio)."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        self._db = sqlite3.connect(path, isolation_level=None, timeout=5.0)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._migrate()
        except BaseException:
            self._db.close()  # отказ при открытии не оставляет соединение висеть
            raise

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def schema_version(self) -> int:
        return int(self._db.execute("PRAGMA user_version").fetchone()[0])

    def _backup_before_migration(self, version: int) -> None:
        """Копия базы прежней схемы рядом с ней (`queue.sqlite3.v<номер>.bak`): прежняя версия программы новую
        базу не откроет, а из копии откат возможен. Копия не вышла — миграция не начинается."""
        if 0 < version < SCHEMA_VERSION:
            backup(self._path, self._path.with_name(f"{self._path.name}.v{version}.bak"))

    def _migrate(self) -> None:
        version = self.schema_version()
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"база новее программы: схема {version}, программа знает {SCHEMA_VERSION}")
        if version == SCHEMA_VERSION:
            return
        self._backup_before_migration(version)
        # Пересоздание таблицы требует выключенных внешних ключей; переключить их внутри транзакции нельзя.
        self._db.execute("PRAGMA foreign_keys=OFF")
        try:
            for i in range(version, SCHEMA_VERSION):
                # executescript сам завершает открытую транзакцию; миграция и номер версии — одним скриптом.
                self._db.executescript(f"BEGIN IMMEDIATE;\n{_MIGRATIONS[i]}\nPRAGMA user_version={i + 1};\nCOMMIT;")
            broken = self._db.execute("PRAGMA foreign_key_check").fetchall()
            if broken:
                raise RuntimeError(f"после миграции нарушены внешние ключи: {len(broken)}")
        finally:
            self._db.execute("PRAGMA foreign_keys=ON")

    # --- задания ---

    def add(self, new: NewJob, now: str) -> tuple[Job, bool]:
        o = new.options
        with self._tx():
            row = self._db.execute("SELECT * FROM jobs WHERE key = ? AND state != 'cancelled'", (new.key,)).fetchone()
            if row is not None:
                return _job(row), True
            cur = self._db.execute(
                "INSERT INTO jobs (key, source, url, title, state, step, frames, every, subs, out, now, lang,"
                " keep_media, check_registry, engine, hotwords, created, updated)"
                " VALUES (?, ?, ?, ?, 'queued', 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new.key,
                    new.source,
                    new.url,
                    new.title,
                    o.frames,
                    o.every,
                    o.subs,
                    o.out,
                    int(o.now),
                    o.lang,
                    int(o.keep_media),
                    int(o.check and not o.again),  # «заново» — владелец знает, что запись уже была
                    o.engine,
                    json.dumps(list(o.hotwords), ensure_ascii=False) if o.hotwords else None,
                    now,
                    now,
                ),
            )
            row = self._db.execute("SELECT * FROM jobs WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _job(row), False

    def get(self, job_id: int) -> Job | None:
        row = self._db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return None if row is None else _job(row)

    def live(self, key: str) -> Job | None:
        row = self._db.execute("SELECT * FROM jobs WHERE key = ? AND state != 'cancelled'", (key,)).fetchone()
        return None if row is None else _job(row)

    def recent(self, limit: int) -> list[Job]:
        rows = self._db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [_job(r) for r in rows]

    def active(self) -> list[Job]:
        marks = ",".join("?" * len(_ACTIVE))
        rows = self._db.execute(
            f"SELECT * FROM jobs WHERE state IN ({marks}) ORDER BY now DESC, id ASC",  # noqa: S608 — только знаки «?»
            _ACTIVE,
        ).fetchall()
        return [_job(r) for r in rows]

    def in_states(self, states: tuple[State, ...]) -> list[Job]:
        marks = ",".join("?" * len(states))
        rows = self._db.execute(
            f"SELECT * FROM jobs WHERE state IN ({marks}) ORDER BY updated ASC, id ASC",  # noqa: S608 — только «?»
            tuple(str(s) for s in states),
        ).fetchall()
        return [_job(r) for r in rows]

    def update(self, job_id: int, expect: State, now: str, *, rev: int | None = None, **fields: object) -> Job | None:
        """Порт `Store.update`: поля из `JobFields`, CAS по состоянию и (если задан) по версии строки `rev`;
        каждая запись прибавляет к `rev` единицу. Имена полей проверяются здесь, типы — pyright у службы."""
        unknown = set(fields) - _JOB_FIELDS
        if unknown:
            raise ValueError(f"неизвестные поля задания: {sorted(unknown)}")
        # Состояние — последним: в одной транзакции порядок не важен, но так видно намерение.
        names = sorted(fields, key=lambda n: n == "state")
        values = [_sql_value(fields[n]) for n in names]
        sets = ", ".join([*(f"{n} = ?" for n in [*names, "updated"]), "rev = rev + 1"])
        where, args = "id = ? AND state = ?", [job_id, str(expect)]
        if rev is not None:
            where, args = f"{where} AND rev = ?", [*args, rev]
        with self._tx():
            cur = self._db.execute(
                f"UPDATE jobs SET {sets} WHERE {where}",  # noqa: S608 — имена из белого списка
                (*values, now, *args),
            )
            if cur.rowcount != 1:
                return None
            row = self._db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _job(row)

    def delete(self, job_id: int, expect: State) -> bool:
        """Удаляет задание вместе с попытками (каскадом), если оно ещё в состоянии `expect`."""
        with self._tx():
            cur = self._db.execute("DELETE FROM jobs WHERE id = ? AND state = ?", (job_id, str(expect)))
        return cur.rowcount == 1

    # --- попытки ---

    def add_attempt(self, attempt: Attempt) -> None:
        a = attempt
        with self._tx():
            self._db.execute(
                "INSERT INTO attempts (job_id, step, attempt, started, finished, ok, code, message, output)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (a.job_id, str(a.step), a.attempt, a.started, a.finished, int(a.ok), a.code, a.message, a.output),
            )

    def attempts(self, job_id: int) -> list[Attempt]:
        rows = self._db.execute("SELECT * FROM attempts WHERE job_id = ? ORDER BY id", (job_id,)).fetchall()
        return [
            Attempt(
                job_id=r["job_id"],
                step=State(r["step"]),
                attempt=r["attempt"],
                started=r["started"],
                finished=r["finished"],
                ok=bool(r["ok"]),
                code=r["code"],
                message=r["message"],
                output=r["output"],
            )
            for r in rows
        ]

    # --- реестр «уже расшифровывали» ---

    def registry_get(self, key: str) -> RegistryEntry | None:
        row = self._db.execute("SELECT * FROM registry WHERE key = ?", (key,)).fetchone()
        return None if row is None else _entry(row)

    def registry_by_title(self, norm_title: str) -> list[RegistryEntry]:
        rows = self._db.execute(
            "SELECT * FROM registry WHERE norm_title = ? ORDER BY done_at DESC, key", (norm_title,)
        ).fetchall()
        return [_entry(r) for r in rows]

    def registry_put(self, entry: RegistryEntry, *, replace: bool) -> bool:
        e = entry
        verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
        with self._tx():
            cur = self._db.execute(
                f"{verb} INTO registry (key, title, norm_title, duration, done_at, out_dir, source_url, lang)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (e.key, e.title, e.norm_title, e.duration, e.done_at, e.out_dir, e.source_url, e.lang),
            )
        return cur.rowcount == 1

    def registry_out_dirs(self) -> set[str]:
        rows = self._db.execute("SELECT out_dir FROM registry WHERE out_dir IS NOT NULL").fetchall()
        return {str(r[0]) for r in rows}

    # --- очередь и настройки ---

    def queue_get(self, name: str) -> object:
        return self._kv_get("queue_state", name)

    def queue_set(self, name: str, value: object) -> None:
        self._kv_set("queue_state", name, value)

    def setting(self, name: str) -> object:
        return self._kv_get("settings", name)

    def set_setting(self, name: str, value: object) -> None:
        """Пишет настройку. Зовёт только служба или установка при остановленной службе."""
        self._kv_set("settings", name, value)

    def _kv_get(self, table: str, name: str) -> object:
        row = self._db.execute(f"SELECT value FROM {table} WHERE name = ?", (name,)).fetchone()  # noqa: S608
        return None if row is None else json.loads(row[0])

    def _kv_set(self, table: str, name: str, value: object) -> None:
        with self._tx():
            self._db.execute(
                f"INSERT INTO {table} (name, value) VALUES (?, ?)"  # noqa: S608 — имя таблицы из кода
                " ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                (name, json.dumps(value, ensure_ascii=False)),
            )

    def _tx(self) -> _Tx:
        return _Tx(self._db)


class _Tx:
    """Короткая транзакция записи: BEGIN IMMEDIATE … COMMIT, при исключении ROLLBACK. COMMIT не прошёл (диск
    полон, база занята) — ROLLBACK и исходная ошибка COMMIT наружу: иначе соединение осталось бы в открытой
    транзакции, и следующий BEGIN упал бы «cannot start a transaction within a transaction»."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db

    def __enter__(self) -> None:
        self._db.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: object) -> None:
        if exc_type is not None:
            with contextlib.suppress(sqlite3.Error):  # исходное исключение важнее сбоя отката
                self._db.execute("ROLLBACK")
            return
        try:
            self._db.execute("COMMIT")
        except sqlite3.Error:
            with contextlib.suppress(sqlite3.Error):
                self._db.execute("ROLLBACK")
            raise


def _sql_value(v: object) -> object:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, State):
        return str(v)
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    return v


def _job(r: Any) -> Job:
    row: sqlite3.Row = r
    return Job(
        id=row["id"],
        key=row["key"],
        source=row["source"],
        url=row["url"],
        title=row["title"],
        state=State(row["state"]),
        step=State(row["step"]),
        frames=row["frames"],
        every=row["every"],
        subs=row["subs"],
        out=row["out"],
        now=bool(row["now"]),
        attempt=row["attempt"],
        error_code=row["error_code"],
        error_message=row["error_message"],
        next_try_at=row["next_try_at"],
        pause_reason=row["pause_reason"],
        result_dir=row["result_dir"],
        created=row["created"],
        updated=row["updated"],
        lang=row["lang"],
        keep_media=bool(row["keep_media"]),
        check_registry=bool(row["check_registry"]),
        duplicate=json.loads(row["duplicate"]) if row["duplicate"] else None,
        rev=row["rev"],
        engine=row["engine"],
        hotwords=tuple(json.loads(row["hotwords"])) if row["hotwords"] else (),
    )


def _entry(r: Any) -> RegistryEntry:
    row: sqlite3.Row = r
    return RegistryEntry(
        key=row["key"],
        title=row["title"],
        norm_title=row["norm_title"],
        duration=row["duration"],
        done_at=row["done_at"],
        out_dir=row["out_dir"],
        source_url=row["source_url"],
        lang=row["lang"],
    )
