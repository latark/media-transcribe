# Ответы ffprobe — JSON без схемы, поэтому строгий pyright не требует здесь типов у их полей (остальное — strict).
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""ffprobe и ffmpeg: проверка медиа до разбора, длительность, параметры звука для Krisp (`AUDIO_ARGS`)."""

import json
import subprocess
from pathlib import Path
from typing import Any

from ..core.errors import MediaError
from . import proc

MAX_BYTES = 12 * 1024**3  # больше 12 ГБ записей у нас не бывало (вебинар 4 ч в 1080p — около 3 ГБ)
MAX_SECONDS = 8 * 3600  # предел до разбора: «бомба» длиной в сутки не должна уйти в ffmpeg и OCR
FORMATS = {"mov", "mp4", "m4a", "matroska", "webm", "mp3", "ogg", "wav", "flac", "aac"}  # format_name ffprobe
AUDIO_ARGS = ("-vn", "-ac", "1", "-b:a", "64k")  # звук для Krisp и Mac: mp3 64 кбит/с, моно (`audio.FfmpegAudio`)


class ProbeError(MediaError):
    """Файл не прошёл проверку ffprobe: код — без текста из файла (его название и метаданные чужие)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"проверка медиа: {code}" + (f" ({detail})" if detail else ""))
        self.code = code


def probe(path: Path) -> dict[str, Any]:
    """Проверка медиа до разбора (themis-0012): размер — до ffprobe, контейнер из списка, есть звук,
    длительность в пределах. Возвращает size, duration, video, format. Метаданные файла (название, теги)
    не читаются: решать по ним ничего нельзя."""
    size = path.stat().st_size
    if size == 0 or size > MAX_BYTES:
        raise ProbeError("size", f"{size} байт, предел {MAX_BYTES}")
    data: dict[str, Any]
    try:
        r = proc.call(
            ["ffprobe", "-v", "error", "-show_entries", "format=format_name,duration:stream=codec_type", "-of", "json",
             str(path)],
            timeout=120,
        )  # fmt: skip
        data = json.loads(r.stdout or "{}") if r.returncode == 0 else {}
    except subprocess.TimeoutExpired, json.JSONDecodeError, OSError:
        data = {}
    fmt = set(str((data.get("format") or {}).get("format_name") or "").split(","))
    if not fmt & FORMATS:
        raise ProbeError("container")
    streams = {s.get("codec_type") for s in data.get("streams") or []}
    if "audio" not in streams:
        raise ProbeError("no_audio")
    try:
        length = round(float(data["format"]["duration"]), 2)
    except KeyError, TypeError, ValueError:
        raise ProbeError("duration") from None
    if not 1 <= length <= MAX_SECONDS:
        raise ProbeError("duration", f"{length} с, предел {MAX_SECONDS}")
    return {"size": size, "duration": length, "video": "video" in streams, "format": min(fmt & FORMATS)}


PROBE_TIMEOUT = 60  # ffprobe на битом или сетевом файле может висеть без конца


def duration(path: Path) -> float | None:
    """Длительность в секундах по ffprobe; не прочиталась или ffprobe не ответил за `PROBE_TIMEOUT` — None."""
    try:
        r = proc.call(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            timeout=PROBE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return None
    try:
        return round(float(r.stdout.strip()), 2)
    except ValueError:
        return None


def has_video(path: Path) -> bool:
    """Есть ли в файле видеодорожка; ffprobe не ответил за `PROBE_TIMEOUT` — False."""
    try:
        r = proc.call(
            ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=codec_type", "-of", "csv=p=0",
             str(path)],
            timeout=PROBE_TIMEOUT,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return False
    return "video" in r.stdout
