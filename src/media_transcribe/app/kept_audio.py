"""Звук заданий с пометкой «проверьте» (ADR 0011, дополнение от 29.12.2026): уборка не удаляет `audio.mp3` задания,
закончившегося с `warnings`, а служба хранит его `KEEP_AUDIO_DAYS` дней, чтобы пропуск можно было перепроверить.

Отметка `audio_keep.json` в папке задания — ключ записи и срок `until`. Нет отметки — звук не хранится. Как и
`jobfiles`, состояния не держит: всё — функции от пути и времени.
"""

import os
from pathlib import Path
from typing import Final

from ..core import quality
from ..core.errors import MTError
from ..core.jobs import JSON
from . import jobfiles as F

KEEP_AUDIO_DAYS: Final = 30
KEEP_AUDIO_SECONDS: Final = KEEP_AUDIO_DAYS * 86400.0
MARK: Final = "audio_keep.json"
AUDIO: Final = "audio.mp3"


def keep(d: Path, key: str, now: float, until: str) -> bool:
    """Уборка задания: есть предупреждения и звук — поставить отметку и вернуть True (звук не удалять). Отметка уже
    есть (повтор уборки после сбоя) — срок прежний."""
    if not (d / AUDIO).is_file() or not quality.warnings_of(F.read_json_or_empty(d / "quality.json")):
        return False
    if _mark(d, now) is None:
        F.write_json(d / MARK, {"key": key, "until": until})
    return True


def view(d: Path, now: float) -> JSON | None:
    """`kept_audio` задания: путь к звуку и срок. Не хранится или срок вышел — None."""
    note = _mark(d, now)
    if note is None or not (d / AUDIO).is_file():
        return None
    return {"path": str(d / AUDIO), "until": note["until"]}


def reuse(jobs: Path, key: str, d: Path, now: float) -> bool:
    """Сохранённый звук той же записи — жёсткой ссылкой в папку нового задания `d` (`add --again`). True — звук в
    `d` есть, скачивать ради него запись не нужно. Не вышло — False: запись скачается заново."""
    dst = d / AUDIO
    if dst.is_file():
        return True
    found = [(str(note["until"]), mark.parent / AUDIO) for mark in jobs.glob(f"*/{MARK}")
             if (note := _mark(mark.parent, now)) is not None and note.get("key") == key]  # fmt: skip
    for _, src in sorted(found, reverse=True):  # самый свежий
        try:
            os.link(src, dst)
        except OSError:
            continue
        return True
    return False


def purge(jobs: Path, now: float) -> list[int]:
    """Удаляет звук и отметку там, где срок вышел. Номера таких заданий."""
    gone: list[int] = []
    for mark in jobs.glob(f"*/{MARK}"):
        if _mark(mark.parent, now) is not None:
            continue
        (mark.parent / AUDIO).unlink(missing_ok=True)  # сначала звук: сбой между ними доделает следующий проход
        mark.unlink(missing_ok=True)
        if mark.parent.name.isdigit():
            gone.append(int(mark.parent.name))
    return gone


def _mark(d: Path, now: float) -> JSON | None:
    """Отметка с не вышедшим сроком. Нет, срок вышел или не читается — None."""
    try:
        note = F.read_json_or_empty(d / MARK)
        return note if note and F.ts(str(note["until"])) > now else None
    except OSError, ValueError, KeyError, MTError:
        return None
