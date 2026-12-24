"""Команда `media-transcribe setup`: окружение и модель для расшифровки на Mac (ADR 0009, docs/install.md).

Шаги (повтор безопасен: сделанное пропускается):
1. Место на диске: под окружение и веса нужно `DISK_NEED` байт; меньше — отказ до скачивания.
2. Окружение `<MT_ASR>/asr-venv` на Python 3.12 через `uv` (`uv venv`, `uv pip install DEPS`): версии закреплены,
   отметка `.mt-deps` в окружении — набор уже стоит, не ставим заново.
3. Веса модели — первым запуском процесса (`asr_worker.py prepare`): ход скачивания виден в терминале. После —
   отметка `ready-<модель>.json`: служба по ней знает, что модель готова (`MacAsr.ready`).

Сеть нужна только здесь; расшифровка потом идёт без неё. Программы — через `proc` (своя группа, предел времени).
"""

import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from ..core import engine
from ..core import errors as E
from ..core.errors import MTError
from . import proc
from .local_asr import MacAsr

PYTHON: Final = "3.12"
# Закреплённые версии (замер 25.12.2026, ~/ai/workshop/probes-2026-12-25/asr-long-ru): обе модели в одном окружении.
DEPS: Final[tuple[str, ...]] = ("parakeet-mlx==0.8.2", "onnx-asr[cpu,hub]==0.13.0", "onnxruntime==1.32.0")
GB: Final = engine.GB
# Окружение ~1,5 ГБ; веса Parakeet v3 ~2,5 ГБ, GigaAM v3 ~1 ГБ; запас под временные файлы скачивания.
DISK_NEED: Final[dict[str, int]] = {engine.PARAKEET: 6 * GB, engine.GIGAAM: 4 * GB}
INSTALL_TIMEOUT: Final = 1800.0
PREPARE_TIMEOUT: Final = 3600.0
UV_PLACES: Final = (Path.home() / ".local/bin/uv", Path("/opt/homebrew/bin/uv"), Path("/usr/local/bin/uv"))

type Say = Callable[[str], None]


def _uv() -> str:
    found = shutil.which("uv") or next((str(p) for p in UV_PLACES if p.is_file()), None)
    if found is None:
        raise MTError(E.UNAVAILABLE, "нужен uv (https://docs.astral.sh/uv/): brew install uv, затем setup ещё раз")
    return found


def _free(path: Path) -> int:
    p = path
    while not p.exists():
        p = p.parent
    return shutil.disk_usage(p).free


def _visible(cmd: list[str], timeout: float, what: str) -> None:
    """Программа с выводом в терминал (ход установки и скачивания виден); не 0 — `MTError` с кодом."""
    p = proc.spawn(cmd, stdin=subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr)
    try:
        code = p.wait(timeout)
    except subprocess.TimeoutExpired:
        proc.stop(p)
        raise MTError(E.INTERNAL, f"{what}: не кончилось за {timeout / 60:.0f} мин") from None
    except BaseException:
        proc.stop(p)
        raise
    finally:
        proc.release(p)
    if code != 0:
        raise MTError(E.INTERNAL, f"{what}: код {code} (вывод выше)")


def setup(asr: MacAsr, model: str, say: Say) -> dict[str, object]:
    """Поставить окружение и модель `model`; вернёт сводку для `--json`. Уже готово — ничего не качает."""
    if model not in engine.MODELS:
        raise MTError(E.BAD_REQUEST, f"модель — одна из: {', '.join(engine.MODELS)}")
    if asr.ready(model) is None:
        say(f"Готово: модель {model} уже стоит ({asr.root})")
        return {"model": model, "root": str(asr.root), "installed": False}
    free = _free(asr.root)
    need = DISK_NEED[model]
    if free < need:
        raise MTError(E.DISK_FULL, f"нужно {need / GB:.0f} ГБ на диске, свободно {free / GB:.1f} ГБ ({asr.root})")
    asr.root.mkdir(parents=True, exist_ok=True)
    stamp = asr.venv / ".mt-deps"
    deps = " ".join(DEPS)
    if not asr.python.is_file() or not stamp.is_file() or stamp.read_text(encoding="utf-8") != deps:
        uv = _uv()
        say(f"Ставлю окружение Python {PYTHON} в {asr.venv}")
        _visible([uv, "venv", "--allow-existing", "--python", PYTHON, str(asr.venv)], INSTALL_TIMEOUT, "uv venv")
        _visible([uv, "pip", "install", "--python", str(asr.python), *DEPS], INSTALL_TIMEOUT, "uv pip install")
        stamp.write_text(deps, encoding="utf-8")
    say(f"Скачиваю и проверяю модель {model} (веса — в {asr.models})")
    cmd = [a for a in asr.command("prepare", "--model", model) if a != "HF_HUB_OFFLINE=1"]  # здесь сеть нужна
    _visible(cmd, PREPARE_TIMEOUT, f"модель {model}")
    at = datetime.now(UTC).isoformat(timespec="seconds")
    asr.marker(model).write_text(json.dumps({"model": model, "deps": list(DEPS), "at": at}) + "\n", encoding="utf-8")
    say(f"Готово: модель {model} стоит. Расшифровка на Mac включена (настройка engine: auto или local)")
    return {"model": model, "root": str(asr.root), "installed": True}
