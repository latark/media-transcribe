# Ответы ffprobe, Krisp, демона CDP и yt-dlp — JSON без схемы; код перенесён из expert-corpus без
# переписывания, поэтому строгий pyright не требует здесь типов у полей этих ответов (остальное — strict).
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""ffprobe и ffmpeg: проверка медиа до разбора, длительность, звук для Krisp, кадры слайдов и их текст.

Перенесено из expert-corpus/add.py без изменения поведения (docs/architecture.md, «Порядок работ», шаг 2).
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..core.errors import MediaError
from .common import Log, log

MAX_BYTES = 12 * 1024**3  # больше 12 ГБ записей у нас не бывало (вебинар 4 ч в 1080p — около 3 ГБ)
MAX_SECONDS = 8 * 3600  # предел до разбора: «бомба» длиной в сутки не должна уйти в ffmpeg и tesseract
FORMATS = {"mov", "mp4", "m4a", "matroska", "webm", "mp3", "ogg", "wav", "flac", "aac"}  # format_name ffprobe
KRISP_CHUNK = (
    7200  # Krisp не берёт длинные записи («Recording exceeds maximum duration» на 4 ч 06 мин, 2 ч 08 мин — берёт)
)
AUDIO_ARGS = ("-vn", "-ac", "1", "-b:a", "64k")  # звук для Krisp: mp3 64 кбит/с, моно; его же берёт служба
SLIDES_SCRIPT = Path(__file__).with_name("slide_frames.py")  # кадры слайдов: отдельный процесс, Pillow и numpy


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
        r = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=format_name,duration:stream=codec_type",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        data = json.loads(r.stdout or "{}") if r.returncode == 0 else {}
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        data = {}
    fmt = set(str((data.get("format") or {}).get("format_name") or "").split(","))
    if not fmt & FORMATS:
        raise ProbeError("container")
    streams = {s.get("codec_type") for s in data.get("streams") or []}
    if "audio" not in streams:
        raise ProbeError("no_audio")
    try:
        length = round(float(data["format"]["duration"]), 2)
    except (KeyError, TypeError, ValueError):
        raise ProbeError("duration") from None
    if not 1 <= length <= MAX_SECONDS:
        raise ProbeError("duration", f"{length} с, предел {MAX_SECONDS}")
    return {"size": size, "duration": length, "video": "video" in streams, "format": sorted(fmt & FORMATS)[0]}


PROBE_TIMEOUT = 60  # ffprobe на битом или сетевом файле может висеть без конца


def duration(path: Path) -> float | None:
    """Длительность в секундах по ffprobe; не прочиталась или ffprobe не ответил за `PROBE_TIMEOUT` — None."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True,
            text=True,
            check=False,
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
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=codec_type", "-of", "csv=p=0",
             str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=PROBE_TIMEOUT,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return False
    return "video" in r.stdout


def make_audio(media: Path, work: Path, total: float | None = None, log: Log = log) -> Path:
    """Звук для Krisp (mp3 64 кбит/с, моно) и куски по KRISP_CHUNK — шаг обработки, без сети и ключей."""
    audio = work / "audio.mp3"
    if not audio.exists():
        log("звук для Krisp (mp3 64 кбит/с, моно)")
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(media), *AUDIO_ARGS, str(audio)],
            check=True,
            capture_output=True,
            timeout=3 * 3600,
        )
    total = total or duration(audio) or 0
    count = max(1, -(-int(total) // KRISP_CHUNK))
    for i in range(count if count > 1 else 0):
        piece = work / f"audio_{i + 1}.mp3"
        if not piece.exists():  # кусок по времени, без перекодирования
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-y",
                    "-ss",
                    str(i * KRISP_CHUNK),
                    "-t",
                    str(KRISP_CHUNK),
                    "-i",
                    str(audio),
                    "-c",
                    "copy",
                    str(piece),
                ],
                check=True,
                capture_output=True,
                timeout=3600,
            )
    return audio


def make_slides(media: Path, out: Path, log: Log = log, script: Path = SLIDES_SCRIPT) -> int:
    """Кадры слайдов и их текст в `out/` (slide_*.jpg, _times.tsv, _ocr.txt) — шаг обработки, без сети.
    Возвращает число кадров. `script` — нарезка кадров (по умолчанию `slide_frames.py` пакета)."""
    out.mkdir(parents=True, exist_ok=True)
    log("слайды: кадр каждые 2 с, смена слайда")
    subprocess.run(
        [sys.executable, str(script), str(media), str(out)], check=True, capture_output=True, timeout=6 * 3600
    )
    times: dict[str, str] = {}
    if (out / "_times.tsv").exists():
        for line in (out / "_times.tsv").read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                times[parts[0]] = parts[2]
    frames = sorted(out.glob("slide_*.jpg"))
    log(f"слайды: {len(frames)}, распознаю текст")
    chunks: list[str] = []
    for f in frames:
        r = subprocess.run(
            ["tesseract", str(f), "-", "-l", "rus+eng"], capture_output=True, text=True, timeout=300, check=False
        )
        chunks.append(f"--- {f.name} [{times.get(f.name, '—')}] ---\n{r.stdout.strip()}\n")
    (out / "_ocr.txt").write_text("\n".join(chunks), encoding="utf-8")
    return len(frames)
