"""Папка готового результата `<out_root>/<дата>_<название>/` (docs/architecture.md, «Задание»): выбор имени,
`meta.json` с блоком `source`, копия `words.json`, `transcript.md`, `quality.json`, кадров и, с `keep_media`,
исходного файла записи. Зовётся в потоке шага уборки (`steps.Steps`).
"""

import hashlib
import os
import shutil
from pathlib import Path
from typing import cast

from ..core import errors as E
from ..core import jobkey
from ..core.errors import MTError
from ..core.jobs import JSON, Job
from . import jobfiles as F
from . import kept_audio


def result_dir(out_root: Path, job: Job) -> Path:
    """Папка результата `<out_root>/<дата>_<название>`. Занята другой записью (в `meta.json` другой ключ
    `source` или `meta.json` нет) — первое свободное имя с « (2)», « (3)»…; своя (тот же ключ, `again`) —
    она же, результат перезаписывается."""
    base = jobkey.result_folder_name(job.created[:10], job.title)
    n = 1
    while True:
        out = out_root / (base if n == 1 else f"{base} ({n})")
        if not out.exists() or folder_key(out) == job.key:
            return out
        n += 1


def publish(job: Job, d: Path, out: Path, now: float, keep_until: str) -> None:
    """Результат задания из его папки `d` в папку `out`; после — рабочие `media.*` и звук удаляются, а у задания с
    предупреждениями `audio.mp3` остаётся до `keep_until` (`kept_audio`). `meta.json`
    с ключом — первым делом: папка занята этим заданием, повтор уборки после сбоя придёт в неё же, а не в «(2)»."""
    out.mkdir(parents=True, exist_ok=True)
    # Хеш оставленного файла — из прошлого прохода, пока файл не положен заново.
    kept_sha = own_sha(out, job.key) if job.keep_media else None
    F.write_json(out / "meta.json", result_meta(job, d, kept_sha))
    for name in ("words.json", "transcript.md", "quality.json"):
        if (d / name).is_file():
            shutil.copy2(d / name, out / name)
    if job.keep_media:
        # Исходный файл записи — до удаления media.* ниже. Рабочего media.* уже нет, а в результате он есть
        # вместе с хешем — прошлый проход успел его положить и упал после удаления: копировать нечего.
        src = F.media(d)
        if src is not None:
            # sha256 файла уже посчитан при add
            known = job.key.removeprefix("file:") if job.key.startswith("file:") else None
            kept_sha = keep_media(src, out, known)
        elif kept_sha is None or not any(p.is_file() for p in out.glob("media.*")):
            raise MTError(E.INTERNAL, "нет скачанной записи media.*")
        F.write_json(out / "meta.json", result_meta(job, d, kept_sha))
    if (d / "slides").is_dir():
        shutil.copytree(d / "slides", out / "slides", dirs_exist_ok=True)
    # Медиа больше не нужно: качество проверено, результат скопирован (решение 29.11).
    # Задание с предупреждениями: звук остаётся — по нему пропуск можно перепроверить (ADR 0011, дополнение).
    audio = [] if kept_audio.keep(d, job.key, now, keep_until) else [d / "audio.mp3"]
    for f in [*d.glob("media.*"), *audio, *d.glob("audio_*.mp3")]:
        if f.is_file():
            f.unlink()


def result_meta(job: Job, d: Path, media_sha256: str | None) -> JSON:
    """`meta.json` результата: сведения задания и блок `source` (площадка, id, ссылка, дата, канал), у записи
    с `keep_media` — `sha256` файла `media.*`. Вид ключа — `<площадка>:<id>` (`core/jobkey.py`)."""
    meta = F.read_json_or_empty(d / "meta.json")
    kind, _, ident = job.key.partition(":")
    date, channel = meta.get("upload_date"), meta.get("channel")
    meta["source"] = {
        "kind": kind,
        "id": ident,
        "url": job.url,
        "upload_date": date if isinstance(date, str) and date else None,
        "channel": channel if isinstance(channel, str) and channel else None,
    }
    if media_sha256 is not None:
        meta["sha256"] = media_sha256
    return meta


def folder_key(d: Path) -> str | None:
    """Ключ записи папки результата из блока `source` её `meta.json` (`<kind>:<id>`); нет или не читается — None."""
    try:
        meta = F.read_json(d / "meta.json")
    except OSError, ValueError, MTError:
        return None
    raw = meta.get("source")
    source = cast(JSON, raw) if isinstance(raw, dict) else {}
    kind, ident = source.get("kind"), source.get("id")
    return f"{kind}:{ident}" if isinstance(kind, str) and kind and isinstance(ident, str) and ident else None


def own_sha(out: Path, key: str) -> str | None:
    """`sha256` оставленного файла записи из `meta.json` папки результата, если папка этого же ключа."""
    if folder_key(out) != key:
        return None
    try:
        sha = F.read_json(out / "meta.json").get("sha256")
    except OSError, ValueError, MTError:
        return None
    return sha if isinstance(sha, str) and sha else None


def keep_media(src: Path, out: Path, known_sha: str | None = None) -> str:
    """Кладёт исходный файл записи в `out/media<расширение>`: жёсткая ссылка, а на другом томе — копия. Возвращает
    sha256 файла: `known_sha` (ключ `file:<sha>` задания) — без чтения файла, иначе при ссылке — отдельным
    проходом, при копировании — за тот же. Запись через временное имя; старый `media.*` с другим
    расширением от прошлого результата в той же папке убирается."""
    dst = out / f"media{src.suffix}"
    part = out / f"{dst.name}.part"
    part.unlink(missing_ok=True)
    try:
        os.link(src, part)
        sha = known_sha or F.sha256(part)
    except OSError:
        h = hashlib.sha256()
        with src.open("rb") as r, part.open("wb") as w:
            while chunk := r.read(1 << 20):
                h.update(chunk)
                w.write(chunk)
            w.flush()
            os.fsync(w.fileno())
        shutil.copystat(src, part)
        sha = h.hexdigest()
    part.replace(dst)
    for old in out.glob("media.*"):
        if old != dst and old.is_file():
            old.unlink()
    return sha
