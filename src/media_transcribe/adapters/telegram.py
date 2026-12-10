"""Telegram: вложение поста через tg-read. Перенесено из expert-corpus/add.py без изменения поведения
(`download_telegram`); команда и разбор итога — отдельно, чтобы служба запускала tg-read через `proc.run`."""

import re
import subprocess
from pathlib import Path
from typing import Any

from ..core.errors import MediaError
from . import proc

TG_READ = Path("~/projects/other/tg-read/tg_read.py").expanduser()
DOWNLOAD_TIMEOUT = 4 * 3600.0  # видео поста до 4 ГБ (`--files-mb 4000`): на 10 Мбит/с около часа, с запасом — 4 ч
MEDIA_SUFFIXES = (".mp4", ".mov", ".m4a", ".mp3", ".ogg", ".mkv")


def download_telegram(url: str, work: Path, tg_read: Path = TG_READ) -> tuple[Path, dict[str, Any]]:
    """Telegram — tg-read: вложение поста по ссылке t.me/<канал>/<id>, видео до 4 ГБ."""
    work.mkdir(parents=True, exist_ok=True)
    try:
        r = proc.call(command(url, work, tg_read), timeout=DOWNLOAD_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise MediaError(f"tg-read: не закончил за {DOWNLOAD_TIMEOUT / 3600:g} ч") from None
    return collect(url, work, r)


def command(url: str, work: Path, tg_read: Path = TG_READ) -> list[str]:
    """Команда tg-read: вложения поста в `work`, текст поста — в `work/post.md`. Служба запускает её через
    `proc.run` (слышит отмену задания), `download_telegram` — через `proc.call` (с пределом времени)."""
    return [str(tg_read), "download", url, "--files-dir", str(work), "--files-mb", "4000", "-o", str(work / "post.md")]


def collect(url: str, work: Path, r: subprocess.CompletedProcess[str]) -> tuple[Path, dict[str, Any]]:
    """Итог tg-read: самый большой медиафайл в `work` и сведения поста (название, дата записи, ссылка)."""
    if r.returncode != 0:
        raise MediaError(f"tg-read (код {r.returncode}): {(r.stderr or r.stdout).strip()[-300:]}")
    media = sorted((p for p in work.rglob("*") if p.suffix.lower() in MEDIA_SUFFIXES), key=lambda p: -p.stat().st_size)
    if not media:
        raise MediaError(f"tg-read ничего не скачал из {url} — в посте нет видео или аудио? См. {work / 'post.md'}")
    post = (work / "post.md").read_text(encoding="utf-8") if (work / "post.md").exists() else ""
    when = re.search(r"\[(\d{4}-\d{2}-\d{2}) \d{2}:\d{2}\]", post)
    first = re.search(r"\]\s*[^:]*\):\s*(?:\[[^\]]*\]\s*)*(.+)", post)
    return media[0], {
        "title": first.group(1).strip()[:120] if first else None,
        "recorded": when.group(1) if when else None,
        "url": url,
    }
