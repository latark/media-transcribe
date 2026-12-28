"""Файлы папки задания: атомарная запись JSON и текста, план кусков (`audio.json`), встречи Krisp (`krisp.json`),
скачанная запись `media.*` (docs/architecture.md, «Задание», «Krisp: куски»).

Общие помощники шагов (`steps.py`), операций Krisp (`krisp_ops.py`), реестра (`registry_ops.py`), папки результата
(`result.py`) и фасада службы. Состояния не держат: всё — функции от пути.
"""

import hashlib
import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import cast

from ..core import errors as E
from ..core import language
from ..core.errors import MTError
from ..core.jobs import JSON, Job


def read_json(path: Path) -> JSON:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise MTError(E.INTERNAL, f"{path.name}: ждали объект JSON")
    return cast(JSON, data)


def read_json_or_empty(path: Path) -> JSON:
    """`read_json`, а файла нет — пустой объект."""
    return read_json(path) if path.is_file() else {}


def write_json(path: Path, data: JSON) -> None:
    """Атомарная запись: временный файл рядом → fsync → rename."""
    part = path.with_name(path.name + ".part")
    with part.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    part.replace(path)


def write_text(path: Path, text: str) -> None:
    part = path.with_name(path.name + ".part")
    with part.open("w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    part.replace(path)


def fresh_dir(path: Path) -> Path:
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    return path


def media(d: Path) -> Path | None:
    files = sorted(p for p in d.glob("media.*") if p.is_file() and not p.name.endswith(".part"))
    return files[0] if files else None


def need_media(d: Path) -> Path:
    m = media(d)
    if m is None:
        raise MTError(E.INTERNAL, "нет скачанной записи media.*")
    return m


def num(v: object) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


def ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def dir_exists(path: str | None) -> bool:
    return path is not None and path != "" and Path(path).is_dir()


def pieces(d: Path) -> list[JSON]:
    """Куски из `audio.json`; его нет (задание прошло шаг звука до кусков) — один кусок, весь `audio.mp3`."""
    if not (d / "audio.json").is_file():
        return [{"n": 1, "start": 0.0, "file": "audio.mp3"}]
    return cast(list[JSON], read_json(d / "audio.json")["pieces"])


def meetings(d: Path) -> list[JSON]:
    """Встречи кусков из `krisp.json` (`n`, `start`, `meeting_id`, `trashed`). Старый вид — одна встреча
    `{"meeting_id", "trashed"}` — читается как кусок 1."""
    if not (d / "krisp.json").is_file():
        return []
    data = read_json(d / "krisp.json")
    if "meetings" not in data:
        return [{"n": 1, "start": 0.0, "meeting_id": data["meeting_id"], "trashed": bool(data.get("trashed"))}]
    return cast(list[JSON], data["meetings"])


def write_meetings(d: Path, total: int, found: list[JSON]) -> None:
    write_json(d / "krisp.json", {"pieces": total, "meetings": found})


def untrashed(d: Path) -> bool:
    """В папке есть `krisp.json` с неубранной встречей."""
    return (d / "krisp.json").is_file() and any(not m.get("trashed") for m in meetings(d))


def need_quality(d: Path) -> None:
    q = d / "quality.json"
    if not q.is_file() or read_json(q).get("ok") is not True:
        raise MTError(E.QUALITY, "проверка качества не пройдена — встречу в Krisp не убираю")


def piece_seconds(d: Path, plan: list[JSON], n: int) -> float | None:
    """Длина куска `n` звука, с: из плана `audio.json`; старое задание без плана — длительность звука или записи."""
    for p in plan:
        if int(p["n"]) == n and num(p.get("end")) is not None:
            return float(p["end"]) - float(p.get("start") or 0.0)
    for name in ("audio.json", "meta.json"):
        if (d / name).is_file() and (sec := num(read_json(d / name).get("duration"))):
            return sec
    return None


def file_duration(d: Path) -> float | None:
    """Длительность записи из `audio.json` или `meta.json` папки; нет файлов или числа — `None`."""
    for name in ("audio.json", "meta.json"):
        if (d / name).is_file():
            try:
                sec = num(read_json(d / name).get("duration"))
            except OSError, ValueError:
                continue
            if sec:
                return sec
    return None


def job_lang(job: Job, meta: JSON) -> str:
    """Язык расшифровки задания: из базы, иначе из `meta.json` (`lang`, затем `language` площадки), иначе `ru`.
    Задание до 05.12.2026 языка не хранит — для него тот же выбор по сведениям площадки."""
    lang = meta.get("lang")
    return job.lang or (lang if isinstance(lang, str) and lang else language.choose(None, meta.get("language")))


def frames_on(job: Job, meta: JSON) -> bool:
    """Нужны ли заданию кадры: режим не `none` и в записи есть картинка (сведений нет — считаем, что есть)."""
    return job.frames != "none" and bool(meta.get("has_video", True))


def frames_pending(job: Job, d: Path) -> bool:
    """Кадры нужны, а готовой папки `slides/` ещё нет: фоновой части задания есть что делать."""
    if job.frames == "none" or (d / "slides").is_dir():
        return False
    try:
        meta = read_json_or_empty(d / "meta.json")
    except OSError, ValueError, MTError:  # испорченный meta.json — как без сведений
        meta = {}
    return frames_on(job, meta)


def refill_pending(d: Path) -> bool:
    """Дорасшифровка пропуска запланирована (`refill.json`) и ещё не сделана."""
    if (d / "quality.json").is_file():
        return False
    note = read_json_or_empty(d / "refill.json")
    return bool(note) and not note.get("done")
