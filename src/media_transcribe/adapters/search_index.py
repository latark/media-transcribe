"""Индекс поиска по готовым расшифровкам: SQLite FTS5 в `<MT_HOME>/search.sqlite3` (docs/usage.md, «Поиск по
расшифровкам»; правила запроса и абзацев — `core/search.py`).

Служба не нужна: индекс ведёт сама команда `search`, это отдельный файл, не база очереди (ADR 0004 про неё).
Перед каждым поиском индекс догоняет папку результатов (`refresh`): папка новая или у её `transcript.md` /
`words.json` изменились размер или время — её абзацы пишутся заново; папки нет — её строки удаляются. Остальное не
читается. Схема или токенизатор поменялись (`search.SCHEMA` против `PRAGMA user_version`) — индекс собирается
заново. Две команды сразу: запись идёт одной транзакцией `BEGIN IMMEDIATE`, вторая ждёт до `TIMEOUT`.
"""

import contextlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Final

from ..core import search, transcript

TIMEOUT: Final = 30.0
SOURCES: Final = ("transcript.md", "words.json")


def _stamp(folder: Path) -> str | None:
    """Отпечаток папки для индекса: размер и время файлов расшифровки. Ни одного нет — None."""
    parts: list[str] = []
    for name in SOURCES:
        with contextlib.suppress(OSError):
            st = (folder / name).stat()
            parts.append(f"{name}:{st.st_size}:{st.st_mtime_ns}")
    return ";".join(parts) or None


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def _passages(folder: Path) -> list[search.Passage]:
    md = folder / "transcript.md"
    try:
        return search.passages(md.read_text(encoding="utf-8"))
    except OSError:
        pass
    words = _read_json(folder / "words.json")
    if not isinstance(words.get("words"), list):
        return []
    try:
        return search.passages(transcript.markdown(words))
    except Exception:  # битый words.json одной папки не роняет поиск по остальным
        return []


def _text_file(folder: Path) -> Path:
    """Файл расшифровки папки: `transcript.md`, а без него — `words.json`."""
    md = folder / "transcript.md"
    return md if md.is_file() else folder / "words.json"


class SearchIndex:
    """Индекс FTS5 по папкам `out_root`."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # в индексе тексты расшифровок: файл только для владельца (0600) ещё до того, как SQLite его откроет;
        # `-wal` и `-shm` SQLite создаёт с правами самой базы
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        path.chmod(0o600)
        self._db = sqlite3.connect(path, timeout=TIMEOUT, isolation_level=None)
        try:
            self._schema()
        except BaseException:  # файл не база или занят дольше TIMEOUT — соединение не бросаем открытым
            self._db.close()
            raise

    def _schema(self) -> None:
        self._db.execute("PRAGMA journal_mode=WAL")
        if self._db.execute("PRAGMA user_version").fetchone()[0] != search.SCHEMA:
            self._db.executescript(
                "DROP TABLE IF EXISTS docs; DROP TABLE IF EXISTS passages;"
                "CREATE TABLE docs(folder TEXT PRIMARY KEY, stamp TEXT NOT NULL, title TEXT, source TEXT);"
                "CREATE VIRTUAL TABLE passages USING fts5(body, text UNINDEXED, speaker UNINDEXED, folder UNINDEXED,"
                " start UNINDEXED,"
                f" tokenize='{search.TOKENIZE}');"
                f"PRAGMA user_version={search.SCHEMA};"
            )

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> SearchIndex:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def refresh(self, root: Path) -> dict[str, int]:
        """Догнать папку результатов `root`; вернёт `{"folders", "updated", "removed"}`."""
        seen: dict[str, str] = {}
        if root.is_dir():
            for d in root.iterdir():
                stamp = _stamp(d) if d.is_dir() else None
                if stamp is not None:
                    seen[d.name] = stamp
        updated = removed = 0
        db = self._db
        db.execute("BEGIN IMMEDIATE")
        try:
            known = dict(db.execute("SELECT folder, stamp FROM docs").fetchall())
            for name in known.keys() - seen.keys():
                db.execute("DELETE FROM passages WHERE folder = ?", (name,))
                db.execute("DELETE FROM docs WHERE folder = ?", (name,))
                removed += 1
            for name, stamp in seen.items():
                if known.get(name) == stamp:
                    continue
                folder = root / name
                meta = _read_json(folder / "meta.json")
                title = meta.get("title") if isinstance(meta.get("title"), str) else name
                src = meta.get("source")
                url = src.get("url") if isinstance(src, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                db.execute("DELETE FROM passages WHERE folder = ?", (name,))
                db.executemany(
                    "INSERT INTO passages(body, text, speaker, folder, start) VALUES (?, ?, ?, ?, ?)",
                    [(search.fold(p.text), p.text, p.speaker, name, p.start) for p in _passages(folder)],
                )
                db.execute(
                    "INSERT OR REPLACE INTO docs(folder, stamp, title, source) VALUES (?, ?, ?, ?)",
                    (name, stamp, title, url if isinstance(url, str) else None),
                )
                updated += 1
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        return {"folders": len(seen), "updated": updated, "removed": removed}

    def search(self, query: str, root: Path, limit: int = search.LIMIT) -> list[dict[str, object]]:
        """Абзацы, где есть все слова запроса, лучшие сначала (bm25). Пустой запрос — пусто."""
        expr = search.fts_query(query)
        if expr is None:
            return []
        rows = self._db.execute(
            "SELECT p.folder, p.start, p.speaker, p.text, snippet(passages, 0, '[', ']', '…', 24), d.title, d.source "
            "FROM passages p JOIN docs d ON d.folder = p.folder WHERE passages MATCH ? ORDER BY rank LIMIT ?",
            (expr, limit),
        ).fetchall()
        out: list[dict[str, object]] = []
        for folder, start, speaker, text, snip, title, source in rows:
            out.append(
                {
                    "job": title,
                    "dir": str(root / folder),
                    "file": str(_text_file(root / folder)),
                    "source": source,
                    **search.place(float(start)),
                    "speaker": speaker,
                    "text": text,
                    "snippet": snip,
                }
            )
        return out
