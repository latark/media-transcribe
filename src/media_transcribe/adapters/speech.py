"""Порт `Speech`: речь в промежутках без слов (проверка качества, `core/quality.py`) — Silero VAD процессом
`adapters/vad_worker.py` в окружении расшифровки на Mac (`<MT_ASR>/asr-venv`: там onnxruntime). Весов моделей не
нужно: детектор лежит в пакете. Окружения нет или процесс не справился — None: проверка качества оставит пометку."""

import json
import logging
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Final, cast

from ..app.ports import StepContext
from . import proc
from .local_asr import VAD, VAD_SHA256

WORKER: Final = Path(__file__).with_name("vad_worker.py")
TIMEOUT: Final = 3600.0  # 8 ч звука детектор проходит за минуты
_log = logging.getLogger(__name__)


class SileroSpeech:
    def __init__(self, root: Path) -> None:
        self.python = root / "asr-venv" / "bin" / "python"

    def command(self, audio: Path, spans: Sequence[tuple[float, float]], out: Path) -> list[str]:
        return ["/usr/bin/nice", "-n", "19", str(self.python), "-I", str(WORKER), "--audio", str(audio),
                "--vad", str(VAD), "--vad-sha", VAD_SHA256, "--out", str(out),
                *(arg for a, b in spans for arg in ("--span", f"{a:.3f}:{b:.3f}"))]  # fmt: skip

    def speech(
        self, audio: Path, spans: Sequence[tuple[float, float]], work: Path, ctx: StepContext
    ) -> list[tuple[float, float]] | None:
        if not self.python.is_file() or not VAD.is_file():
            _log.warning("детектор речи не поставлен (media-transcribe setup): участки без слов не проверены")
            return None
        ctx.progress(None, "Проверяю участки без слов")
        out = work / "speech.json"
        try:
            done = proc.run(self.command(audio, spans, out), ctx, timeout=TIMEOUT)
            if done.returncode != 0:
                _log.warning("детектор речи не справился: %s", (done.stderr or "").strip()[-300:])
                return None
            found = cast(list[list[float]], json.loads(out.read_text(encoding="utf-8")))
            return [(float(a), float(b)) for a, b in found]
        except subprocess.TimeoutExpired, OSError, ValueError, TypeError:
            _log.warning("детектор речи не ответил", exc_info=True)
            return None
