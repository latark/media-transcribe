"""Порт `LocalAsr`: расшифровка на Mac отдельным процессом (ADR 0009, docs/architecture.md, «Движок расшифровки»).

Где что лежит — корень `MT_ASR` (по умолчанию `~/.local/share/media-transcribe`, `asr_root`):
- `asr-venv/` — окружение Python 3.12 с моделями (`parakeet-mlx`, `onnx-asr`, `onnxruntime`), ставит `setup`
  (`adapters/asr_setup.py`); у программы своих тяжёлых зависимостей нет;
- `models/` — веса моделей (`HF_HOME` процесса); в работе сеть не нужна (`HF_HUB_OFFLINE=1`);
- `ready-<модель>.json` — отметка `setup`: веса скачаны и модель грузится.

Процесс (`adapters/asr_worker.py`) идёт через `proc.run` — своя группа процессов, отмена и пауза его гасят — с
`nice -n 19`: расшифровка не мешает остальной работе Mac. Ход процесс пишет строками JSON в файл, шаг читает новые
строки на каждом опросе. Детектор речи Silero VAD v6.3 лежит в пакете (`assets/silero-vad`, лицензия MIT) и
сверяется по sha256 перед загрузкой.
"""

import json
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from ..app.ports import JSON, StepContext
from ..core import engine
from ..core import errors as E
from ..core.errors import MTError
from . import proc

WORKER: Final = Path(__file__).with_name("asr_worker.py")
ASSETS: Final = Path(__file__).resolve().parent.parent / "assets" / "silero-vad"
VAD: Final = ASSETS / "silero_vad.onnx"
VAD_SHA256: Final = "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31"  # Silero VAD v6.3
# Предел процесса: час звука у Parakeet — ~6 мин, у GigaAM — ~18 мин (замер 25.12.2026); запас на долгие записи и
# медленный Mac. Предел — от сбоя, который повис бы навсегда, а не от длинной записи.
TIMEOUT: Final = 12 * 3600.0
MEMORY_TIMEOUT: Final = 10.0


def asr_root(env: Mapping[str, str] | None = None) -> Path:
    e = os.environ if env is None else env
    return Path(e["MT_ASR"]) if e.get("MT_ASR") else Path.home() / ".local" / "share" / "media-transcribe"


class MacAsr:
    """Расшифровка на этом Mac. `root` — корень `MT_ASR`."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def venv(self) -> Path:
        return self.root / "asr-venv"

    @property
    def python(self) -> Path:
        return self.venv / "bin" / "python"

    @property
    def models(self) -> Path:
        return self.root / "models"

    def marker(self, model: str) -> Path:
        return self.root / f"ready-{model}.json"

    def ready(self, model: str) -> str | None:
        if model not in engine.MODELS:
            return f"неизвестная модель {model}: одна из {', '.join(engine.MODELS)}"
        if not self.python.is_file():
            return f"расшифровка на Mac не поставлена ({self.venv}): выполните media-transcribe setup"
        if not self.marker(model).is_file():
            return f"модель {model} не скачана: выполните media-transcribe setup --model {model}"
        if not VAD.is_file():
            return f"нет детектора речи {VAD}: переустановите media-transcribe"
        return None

    def free_memory(self) -> int | None:
        try:
            r = proc.call(["/usr/sbin/sysctl", "-n", "kern.memorystatus_level", "hw.memsize"], timeout=MEMORY_TIMEOUT)
        except OSError, subprocess.TimeoutExpired:
            return None
        return engine.memory_available(r.stdout or "") if r.returncode == 0 else None

    def command(self, *args: str) -> list[str]:
        """Запуск процесса расшифровки: низкий приоритет, свои веса, без сети."""
        return [
            "/usr/bin/nice", "-n", "19", "/usr/bin/env", f"HF_HOME={self.models}", "HF_HUB_OFFLINE=1",
            str(self.python), "-I", str(WORKER), *args,
        ]  # fmt: skip

    def transcribe(self, audio: Path, work: Path, model: str, ctx: StepContext) -> JSON:
        out, progress = work / "words.json", work / "progress.jsonl"
        progress.touch()
        reader = _Progress(progress, ctx)
        cmd = self.command(
            "transcribe", "--model", model, "--audio", str(audio), "--out", str(out), "--progress", str(progress),
            "--vad", str(VAD), "--vad-sha", VAD_SHA256,
        )  # fmt: skip
        try:
            done = proc.run(cmd, ctx, timeout=TIMEOUT, tick=reader.read)
        except subprocess.TimeoutExpired:
            raise MTError(E.INTERNAL, f"расшифровка на Mac не кончилась за {TIMEOUT / 3600:.0f} ч") from None
        reader.read()
        if done.returncode != 0 or not out.is_file():
            tail = (done.stderr or "").strip().splitlines()
            why = tail[-1][:300] if tail else f"код {done.returncode}"
            raise MTError(E.INTERNAL, f"расшифровка на Mac ({model}) не удалась: {why}")
        try:
            data = json.loads(out.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise MTError(E.INTERNAL, f"расшифровка на Mac: итог процесса не JSON ({exc})") from None
        if not isinstance(data, dict):
            raise MTError(E.INTERNAL, "расшифровка на Mac: итог процесса — не объект")
        return data  # pyright: ignore[reportUnknownVariableType] — ответ процесса, а не тип


class _Progress:
    """Новые строки файла хода → `ctx.progress`. Неполная последняя строка ждёт следующего чтения."""

    def __init__(self, path: Path, ctx: StepContext) -> None:
        self._path = path
        self._ctx = ctx
        self._offset = 0

    def read(self) -> None:
        try:
            with self._path.open("rb") as f:
                f.seek(self._offset)
                chunk = f.read()
        except OSError:
            return
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        self._offset += end + 1
        for line in chunk[:end].splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                frac = item.get("progress")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                label = item.get("label")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                fraction = float(frac) if isinstance(frac, int | float) and not isinstance(frac, bool) else None
                self._ctx.progress(fraction, label if isinstance(label, str) else None)
