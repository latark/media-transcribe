"""Реестр «уже расшифровывали» (docs/architecture.md, «Реестр и дубли», ADR 0008): сверка по ключу до постановки,
по названию и длительности после сведений, строка готового задания, заполнение задним числом при старте.
Часть фасада `Service`: хранилище, пути и длительность готового задания — через `Host`.
"""

import asyncio
import contextlib
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from ..core import registry
from ..core.errors import MTError
from ..core.jobs import JSON, Job, RegistryEntry
from ..core.states import State
from . import jobfiles as F
from .host import Host

S = State

# Пауза задания из-за похожей записи в реестре: ждёт решения владельца (операция `decide`).
DUPLICATE_REASON = "duplicate"
DUPLICATE_LABEL = "Похоже, уже расшифровано"


class AlreadyDone(Exception):
    """`add` с `check`: запись с этим ключом уже расшифрована, папка результата на месте. Задание не ставится;
    сокет отвечает `{"already": view}` (docs/reference/protocol.md)."""

    def __init__(self, view: JSON) -> None:
        super().__init__(f"уже расшифровано: {view.get('out_dir')}")
        self.view = view


def waits_decision(job: Job) -> bool:
    """Задание на паузе из-за похожей записи в реестре: ждёт `decide`."""
    return job.state is S.PAUSED and job.pause_reason == DUPLICATE_REASON


class Registry:
    def __init__(self, host: Host) -> None:
        self._host = host

    def already(self, key: str, done: Job | None) -> JSON | None:
        """Запись с ключом `key` уже расшифрована и её папка на месте: вид для ответа `already`. Удалённая с диска
        папка повтором не считается — удалённое можно сделать заново без `again`."""
        entry = self._host.store.registry_get(key)
        if entry is not None and F.dir_exists(entry.out_dir):
            return already_view(entry, "key")
        if done is not None and F.dir_exists(done.result_dir):  # готовое задание, а в реестре его нет
            return already_view(self.entry(done), "key")
        return None

    def entry(self, job: Job) -> RegistryEntry:
        """Строка реестра для готового задания: название и длительность — из `meta.json` (папка задания, иначе
        папка результата), дата — когда задание стало `done`."""
        dirs = [self._host.paths.job_dir(job.id)] + ([Path(job.result_dir)] if job.result_dir else [])
        meta: JSON = {}
        for d in dirs:
            if (d / "meta.json").is_file():
                with contextlib.suppress(OSError, ValueError, MTError):
                    meta = F.read_json(d / "meta.json")
                    break
        platform = meta.get("title")
        # Название площадки — для сверки (то же у зеркала и перезалива); своё название владельца — для показа.
        match_title = platform if isinstance(platform, str) and platform and platform != job.source else job.title
        return RegistryEntry(
            key=job.key,
            title=job.title,
            norm_title=registry.norm_title(match_title),
            duration=self._host.duration(job) or F.num(meta.get("duration")),
            done_at=job.updated,
            out_dir=job.result_dir,
            source_url=job.url,
            lang=job.lang,
        )

    def record_done(self, job_id: int) -> None:
        """Задание дошло до `done`: строка реестра заменяет прежнюю с тем же ключом (новая папка, новая дата)."""
        job = self._host.store.get(job_id)
        if job is not None and job.state is S.DONE:
            self._host.store.registry_put(self.entry(job), replace=True)

    async def sync(self) -> int:
        """Заполнение реестра задним числом, при старте службы: готовые задания базы, затем папки результатов
        (`<out_root>/*/meta.json`). Прежние строки не меняются, повтор ничего не добавляет. Ключ папки — из блока
        `source` (`<kind>:<id>`); без него (результаты до 09.12.2026) — `legacy:<имя папки>`: такая строка
        участвует только в сверке по названию. Возвращает, сколько строк добавлено. Файлы читаются в потоке
        (папок результатов бывают сотни), база — в цикле: соединение SQLite живёт в его потоке."""
        store = self._host.store
        done = store.in_states((S.DONE,))
        entries = await asyncio.to_thread(lambda: [self.entry(job) for job in done])
        added = sum(store.registry_put(e, replace=False) for e in entries)
        known = store.registry_out_dirs()
        for entry in await asyncio.to_thread(folder_entries, self._host.paths.out_root, known):
            added += store.registry_put(entry, replace=False)
        return added

    def similar(self, job: Job) -> JSON | None:
        """После сведений: запись с тем же названием и длительностью, но другим ключом уже расшифрована, и её папка
        на месте — вид первой из них (`match: "title"`, `count` — сколько всего). Иначе None."""
        try:
            meta = F.read_json(self._host.paths.job_dir(job.id) / "meta.json")
        except OSError, ValueError, MTError:
            return None
        title = meta.get("title")
        if not isinstance(title, str) or not title or title == job.source:
            return None  # названия нет: площадка не отдала, у ссылки вместо него адрес
        norm = registry.norm_title(title)
        if not registry.comparable(norm):
            return None
        seconds = F.num(meta.get("duration"))
        found = [
            e
            for e in self._host.store.registry_by_title(norm)
            if e.key != job.key and registry.same_length(e.duration, seconds) and F.dir_exists(e.out_dir)
        ]
        if not found:
            return None
        return {**already_view(found[0], "title"), "count": len(found)}


def already_view(entry: RegistryEntry, match: str) -> JSON:
    """Запись реестра для клиента: ответ `add` (`already`) и поле `duplicate` задания."""
    return {
        "key": entry.key,
        "title": entry.title,
        "done_at": entry.done_at,
        "out_dir": entry.out_dir,
        "source_url": entry.source_url,
        "duration": entry.duration,
        "match": match,
    }


def day(iso: str) -> str:
    """Дата для уведомления: «09.12.2026»; не дата — как есть."""
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d.%m.%Y")
    except ValueError:
        return iso


def folder_entries(root: Path, known: set[str]) -> list[RegistryEntry]:
    """Строки реестра из папок результатов `root`, кроме уже известных (`known` — пути); вызывать в потоке."""
    folders = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    return [e for d in folders if str(d) not in known and (e := folder_entry(d)) is not None]


def folder_entry(d: Path) -> RegistryEntry | None:
    """Строка реестра из папки результата (`meta.json`): ключ — из блока `source`, без него — `legacy:<папка>`;
    дата — время `meta.json`. Нет `meta.json` или он не читается — None."""
    try:
        meta = F.read_json(d / "meta.json")
        stamp = (d / "meta.json").stat().st_mtime
    except OSError, ValueError, MTError:
        return None
    raw = meta.get("source")
    source = cast(JSON, raw) if isinstance(raw, dict) else {}
    kind, ident, url = source.get("kind"), source.get("id"), source.get("url")
    has_key = isinstance(kind, str) and kind and isinstance(ident, str) and ident
    key = f"{kind}:{ident}" if has_key else registry.legacy_key(d.name)
    title = meta.get("title")
    title = title if isinstance(title, str) and title else d.name
    lang = meta.get("lang")
    return RegistryEntry(
        key=key,
        title=title,
        norm_title=registry.norm_title(title),
        duration=F.num(meta.get("duration")),
        done_at=datetime.fromtimestamp(stamp, UTC).isoformat(timespec="milliseconds"),
        out_dir=str(d),
        source_url=url if isinstance(url, str) and url else None,
        lang=lang if isinstance(lang, str) and lang else None,
    )
