"""Telegram: вложение поста через tg-read. Перенесено из expert-corpus/add.py без изменения поведения."""

import re
import subprocess
from pathlib import Path
from typing import Any

from ..core.errors import MediaError

TG_READ = Path("~/projects/other/tg-read/tg_read.py").expanduser()
MEDIA_SUFFIXES = (".mp4", ".mov", ".m4a", ".mp3", ".ogg", ".mkv")


def download_telegram(url: str, work: Path, tg_read: Path = TG_READ) -> tuple[Path, dict[str, Any]]:
    """Telegram — tg-read: вложение поста по ссылке t.me/<канал>/<id>, видео до 4 ГБ."""
    work.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(
        [str(tg_read), "download", url, "--files-dir", str(work), "--files-mb", "4000", "-o", str(work / "post.md")],
        capture_output=True,
        text=True,
        check=False,
    )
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
