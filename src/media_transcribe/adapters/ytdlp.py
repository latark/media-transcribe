# Ответы ffprobe, Krisp, демона CDP и yt-dlp — JSON без схемы; код перенесён из expert-corpus без
# переписывания, поэтому строгий pyright не требует здесь типов у полей этих ответов (остальное — strict).
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""YouTube и Rutube: описание ролика, скачивание yt-dlp, тот же ролик на Rutube-канале автора.

Перенесено из expert-corpus/add.py без изменения поведения (docs/architecture.md, «Порядок работ», шаг 2).
"""

import json
import re
import ssl
import subprocess
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from ..core.errors import MediaError
from . import proc
from .common import YTDLP, YTDLP_FLAGS, cookies_args, ssl_context, ytdlp_command

# mp4 до 720p (кадры всё равно 1280 px); его же берёт служба
VIDEO_FORMAT = "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[ext=mp4]/b"
AUDIO_FORMAT = "ba[ext=m4a]/ba"  # только звук: кадры не нужны и исходник не хранится
META_TIMEOUT = 120.0  # `-J --skip-download`: одна страница и разбор, обычно 3–20 с
DOWNLOAD_TIMEOUT = 4 * 3600.0  # лекция до нескольких ГБ со склейкой: обычно минуты, на медленном канале — час-два
TOLERANCE = 0.03  # длительность «того же» ролика: ±3 %, не меньше 20 с (перекодирование, заставка)


def norm_title(title: str | None) -> str:
    return re.sub(r"[^a-zа-я0-9]+", " ", (title or "").lower().replace("ё", "е")).strip()


def same_length(a: float | None, b: float | None) -> bool:
    if not (a and b):
        return False
    return abs(a - b) <= max(20, TOLERANCE * max(a, b))


def youtube_title(url: str) -> dict[str, Any]:
    """Название, канал, длительность и дата ролика YouTube — без входа, без cookie и без браузера.

    Название и канал — oEmbed (отвечает без проверки на бота). Длительность и дата — описание ролика от
    yt-dlp без скачивания (`-J --skip-download`, без cookie). Страница ролика в браузере владельца убрана
    (themis-0011): процесс с чужим контентом не видит браузер со входами. yt-dlp не ответил — только название.
    """
    out = _oembed(url)
    meta = youtube_meta(url)
    if meta.get("duration"):
        out["duration"] = float(meta["duration"])
    if meta.get("title") and not out.get("title"):  # oEmbed бывает недоступен
        out["title"] = meta["title"]
    up = str(meta.get("upload_date") or "")
    if len(up) == 8 and up.isdigit():
        out["recorded"] = f"{up[:4]}-{up[4:6]}-{up[6:]}"
    return out


def youtube_meta(url: str) -> dict[str, Any]:
    """Описание ролика от yt-dlp без скачивания и без cookie; ошибка или вход — пустой словарь."""
    try:
        r = proc.call(ytdlp_command("--skip-download", "--no-warnings", "-J", url), timeout=META_TIMEOUT)
        meta = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}
    except subprocess.TimeoutExpired, json.JSONDecodeError, OSError:
        return {}
    return meta if isinstance(meta, dict) else {}  # pyright: ignore[reportUnknownVariableType]  # JSON от yt-dlp


def _oembed(url: str) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(
            f"https://www.youtube.com/oembed?format=json&url={quote(url, safe='')}", timeout=30, context=_ssl()
        ) as r:
            d = json.load(r)
        return {"title": d.get("title"), "channel": d.get("author_name")}
    except Exception:
        return {}


def _ssl() -> ssl.SSLContext:  # имя — как в expert-corpus/add.py
    return ssl_context()


def rutube_mirror(author: str, title: str, length: float | None = None, people_file: Path | None = None) -> str | None:
    """Тот же ролик на Rutube-канале автора (people.yaml → links.rutube): YouTube с наших адресов требует
    вход, Rutube — нет. Совпадение — по названию (начало названия на Rutube = название на YouTube) И по
    длительности: у автора бывают разные ролики с одним названием. Длительность неизвестна — не ищем.

    `people_file` — people.yaml вызывающего (expert-corpus передаёт `DATA_DIR / "people.yaml"`); нет файла —
    канала нет, не ищем."""
    if not length:
        return None
    people: dict[str, Any] = (
        yaml.safe_load(people_file.read_text(encoding="utf-8")) if people_file and people_file.exists() else {}
    )
    channel = re.search(
        r"rutube\.ru/channel/(\d+)", ((people.get(author) or {}).get("links") or {}).get("rutube") or ""
    )
    if not channel:
        return None
    want = norm_title(re.split(r"\s+\|\s+", title)[0])
    for page in range(1, 60):
        req = urllib.request.Request(
            f"https://rutube.ru/api/video/person/{channel.group(1)}/?page={page}", headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=30, context=_ssl()) as r:
            d = json.load(r)
        for v in d.get("results", []):
            if (norm_title(v["title"]) == want or norm_title(v["title"]).startswith(want + " ")) and same_length(
                v.get("duration"), length
            ):
                return v["video_url"]
        if not d.get("has_next"):
            return None
    return None


def download_video(url: str, work: Path, cookies: Path | None = None) -> tuple[Path, dict[str, Any]]:
    """YouTube, Rutube — yt-dlp: mp4 до 720p и описание ролика."""
    work.mkdir(parents=True, exist_ok=True)
    cmd = [
        *YTDLP,
        *(cookies_args(cookies) if cookies else []),  # cookies — сразу за программой, как в expert-corpus
        *YTDLP_FLAGS,
        "--no-progress",
        "-f",
        VIDEO_FORMAT,
        "--merge-output-format",
        "mp4",
        "--write-info-json",
        "-o",
        str(work / "video.%(ext)s"),
        url,
    ]
    try:
        r = proc.call(cmd, timeout=DOWNLOAD_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise MediaError(f"yt-dlp: не закончил за {DOWNLOAD_TIMEOUT / 3600:g} ч") from None
    if r.returncode != 0:
        tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or ["?"]
        raise MediaError(f"yt-dlp: {tail[0][:300]}")
    info: dict[str, Any] = json.loads((work / "video.info.json").read_text(encoding="utf-8"))
    up = info.get("upload_date") or ""
    return work / "video.mp4", {
        "title": info.get("title"),
        "recorded": f"{up[:4]}-{up[4:6]}-{up[6:]}" if len(up) == 8 else None,
        "channel": info.get("channel") or info.get("uploader"),
        "duration": info.get("duration"),
        "url": info.get("webpage_url") or url,
    }
