"""Порт `Audio` службы: звук для Krisp, тишина в нём и куски (docs/architecture.md, «Krisp: куски»).

- `extract` — те же параметры ffmpeg, что у `ffmpeg.make_audio` (`ffmpeg.AUDIO_ARGS`: mp3 64 кбит/с, моно), но
  через `proc.run`: своя группа процессов, отмена и пауза задания останавливают ffmpeg.
- `silences` — `ffmpeg silencedetect` по всему звуку (порог `NOISE`, пауза не короче `MIN_PAUSE`) и длительность
  (ffprobe). Где резать и где кончается речь, решает `core/chunks.py`.
- `cut` — кусок `[start, end)` без перекодирования (`-c copy`, граница — по кадру mp3, ~26 мс).

Куски `make_audio` для expert-corpus (`audio_<n>.mp3` ровно по 2 ч) — другой путь, этот модуль его не трогает.
"""

import re
import subprocess
from pathlib import Path

from ..app.ports import Silences, StepContext
from ..core import errors as E
from ..core.errors import MTError
from . import ffmpeg, proc

TIMEOUT = 3 * 3600.0  # как у make_audio
NOISE = "-35dB"  # тише — тишина (синтетический синус — около −3 дБ, речь в записи лекции — −30…−10 дБ)
MIN_PAUSE = 0.5  # с: паузы короче не ищем — рез посреди слова хуже, чем рез ровно по пределу
_START = re.compile(r"silence_start:\s*(-?[\d.]+)")
_END = re.compile(r"silence_end:\s*(-?[\d.]+)")


def command(media: Path, dest: Path) -> list[str]:
    # `-f mp3`: служба пишет во временный `audio.mp3.part`, по расширению ffmpeg формат не угадает
    return ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(media), *ffmpeg.AUDIO_ARGS, "-f", "mp3", str(dest)]


def silence_command(audio: Path) -> list[str]:
    return ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-v", "info", "-i", str(audio),
            "-af", f"silencedetect=noise={NOISE}:d={MIN_PAUSE}", "-f", "null", "-"]  # fmt: skip


def cut_command(audio: Path, start: float, end: float, dest: Path) -> list[str]:
    return ["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
            "-i", str(audio), "-c", "copy", "-f", "mp3", str(dest)]  # fmt: skip


def parse_silences(stderr: str, duration: float) -> tuple[tuple[float, float], ...]:
    """Строки `silence_start`/`silence_end` → участки. Тишина без конца (запись оборвалась в ней) — до конца звука."""
    spans: list[tuple[float, float]] = []
    start: float | None = None
    for line in stderr.splitlines():
        if m := _START.search(line):
            start = max(0.0, float(m.group(1)))
        elif (m := _END.search(line)) and start is not None:
            spans.append((round(start, 3), round(min(float(m.group(1)), duration), 3)))
            start = None
    if start is not None and start < duration:
        spans.append((round(start, 3), round(duration, 3)))
    return tuple(spans)


def _run(cmd: list[str], what: str, ctx: StepContext) -> subprocess.CompletedProcess[str]:
    try:
        done = proc.run(cmd, ctx, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise MTError(E.INTERNAL, f"ffmpeg ({what}): не закончил за {TIMEOUT / 3600:g} ч") from None
    if done.returncode != 0:
        tail = (done.stderr.strip().splitlines() or ["?"])[-1][:300]
        code = E.DISK_FULL if "No space left" in done.stderr else E.INTERNAL
        raise MTError(code, f"ffmpeg ({what}): {tail}")
    return done


def _need_file(dest: Path, what: str) -> None:
    if not dest.is_file() or dest.stat().st_size == 0:
        raise MTError(E.INTERNAL, f"ffmpeg ({what}) закончил без ошибки, но файл пуст")


class FfmpegAudio:
    def extract(self, media: Path, dest: Path, ctx: StepContext) -> None:
        ctx.progress(None, "Готовлю звук")
        _run(command(media, dest), "звук", ctx)
        _need_file(dest, "звук")

    def silences(self, audio: Path, ctx: StepContext) -> Silences:
        ctx.progress(None, "Ищу паузы в звуке")
        length = ffmpeg.duration(audio)
        if length is None or length <= 0:
            raise MTError(E.INTERNAL, f"ffprobe: не узнать длительность {audio.name}")
        done = _run(silence_command(audio), "паузы", ctx)
        return Silences(length, parse_silences(done.stderr, length))

    def cut(self, audio: Path, start: float, end: float, dest: Path, ctx: StepContext) -> None:
        if not 0 <= start < end:
            raise MTError(E.INTERNAL, f"кусок звука {start}–{end} с: начало не раньше конца")
        _run(cut_command(audio, start, end, dest), "кусок", ctx)
        _need_file(dest, "кусок")
