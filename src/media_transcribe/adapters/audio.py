"""Порт `Audio` службы: звук для Krisp (docs/architecture.md, «Krisp»).

Те же параметры ffmpeg, что у `ffmpeg.make_audio` (`ffmpeg.AUDIO_ARGS`: mp3 64 кбит/с, моно), но через
`proc.run`: своя группа процессов, отмена и пауза задания останавливают ffmpeg. Куски по 2 ч, которые делает
`make_audio` для expert-corpus, служба не режет: она загружает в Krisp один файл.
"""

import subprocess
from pathlib import Path

from ..app.ports import StepContext
from ..core import errors as E
from ..core.errors import MTError
from . import ffmpeg, proc

TIMEOUT = 3 * 3600.0  # как у make_audio


def command(media: Path, dest: Path) -> list[str]:
    # `-f mp3`: служба пишет во временный `audio.mp3.part`, по расширению ffmpeg формат не угадает
    return ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(media), *ffmpeg.AUDIO_ARGS, "-f", "mp3", str(dest)]


class FfmpegAudio:
    def extract(self, media: Path, dest: Path, ctx: StepContext) -> None:
        ctx.progress(None, "Готовлю звук")
        try:
            done = proc.run(command(media, dest), ctx, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            raise MTError(E.INTERNAL, f"ffmpeg: звук не готов за {TIMEOUT / 3600:g} ч") from None
        if done.returncode != 0:
            tail = (done.stderr.strip().splitlines() or ["?"])[-1][:300]
            code = E.DISK_FULL if "No space left" in done.stderr else E.INTERNAL
            raise MTError(code, f"ffmpeg (звук): {tail}")
        if not dest.is_file() or dest.stat().st_size == 0:
            raise MTError(E.INTERNAL, "ffmpeg (звук) закончил без ошибки, но файл пуст")
