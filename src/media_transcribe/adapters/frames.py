"""Кадры слайдов: ffmpeg режет по режиму, Pillow считает dHash, `ocrmac` читает текст (порт `app.ports.Frames`).

Правила режимов — `core/frames.py`; здесь только запуск программ. Время кадра берётся из строк `showinfo`
в stderr ffmpeg, имя кадра — `slide_<ЧЧММСС>.jpg`.
"""

import importlib
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from PIL import Image

from ..app.ports import StepContext
from ..core import errors as E
from ..core import frames as core
from ..core.errors import MTError

_PTS = re.compile(r"pts_time:\s*(-?[\d.]+)")
GRACE = 5.0  # отмена: `q` → 5 с → SIGTERM группе → SIGKILL (docs/architecture.md, «Нагрузка»)
TIMEOUT = 6 * 3600

type Ocr = Callable[[Path], str]


def macos_ocr(image: Path) -> str:
    """Текст кадра через Apple Vision (`ocrmac`); пакета нет — понятная ошибка, а не падение импорта."""
    try:
        mod = importlib.import_module("ocrmac.ocrmac")
    except ImportError:
        raise MTError(E.BAD_REQUEST, "режим describe требует ocrmac (только macOS): uv sync на Mac") from None
    found = mod.OCR(str(image), language_preference=["ru-RU", "en-US"]).recognize()
    return "\n".join(str(row[0]) for row in found)


def image_hash(path: Path) -> int:
    with Image.open(path) as img:
        small = img.convert("L").resize((core.HASH_WIDTH, core.HASH_HEIGHT), Image.Resampling.BOX)
        return core.dhash(small.tobytes())


def _run_ffmpeg(cmd: list[str], log: Path, ctx: StepContext) -> None:
    """ffmpeg в своей группе процессов; отмена — по схеме из «Нагрузки». Весь stderr — в `log`."""
    with log.open("wb") as err:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err, start_new_session=True
        )
        deadline = time.monotonic() + TIMEOUT
        while proc.poll() is None:
            if ctx.cancelled() or time.monotonic() > deadline:
                _stop(proc)
                raise MTError(E.INTERNAL, "ffmpeg остановлен (отмена или предел времени)")
            time.sleep(0.2)
    if proc.returncode != 0:
        tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1:] or ["?"]
        code = E.DISK_FULL if "No space left" in tail[0] else E.INTERNAL
        raise MTError(code, f"ffmpeg: {tail[0][:300]}")


def _stop(proc: subprocess.Popen[bytes]) -> None:
    try:
        if proc.stdin:
            proc.stdin.write(b"q")
            proc.stdin.flush()
        proc.wait(GRACE)
    except (subprocess.TimeoutExpired, OSError):
        pass
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, sig)
            proc.wait(GRACE)
        except (ProcessLookupError, subprocess.TimeoutExpired, OSError):
            continue


def cut(media: Path, work: Path, plan: core.Plan, ctx: StepContext) -> list[tuple[float, Path]]:
    """ffmpeg → `work/f_00001.jpg…` и время каждого кадра, по порядку."""
    log = work / "ffmpeg.log"
    cmd = ["ffmpeg", "-nostdin", "-nostats", "-hide_banner", "-loglevel", "info"]
    if plan.keyframes_only:
        cmd += ["-skip_frame", "nokey"]
    cmd += ["-i", str(media), "-an", "-sn", "-vf", core.video_filter(plan), "-fps_mode", "vfr", "-q:v", "4"]
    cmd += ["-y", str(work / "f_%05d.jpg")]
    _run_ffmpeg(cmd, log, ctx)
    times = [float(m.group(1)) for m in _PTS.finditer(log.read_text(encoding="utf-8", errors="replace"))]
    files = sorted(work.glob("f_*.jpg"))
    if len(times) != len(files):
        raise MTError(E.INTERNAL, f"ffmpeg: кадров {len(files)}, времён {len(times)}")
    return list(zip(times, files, strict=True))


class FfmpegFrames:
    """Порт `Frames`: кадры по режиму в пустую папку `dest_dir`; `describe` ещё пишет `_ocr.txt`."""

    def __init__(self, ocr: Ocr = macos_ocr) -> None:
        self._ocr = ocr

    def extract(self, media: Path, dest_dir: Path, mode: str, every: int | None, ctx: StepContext) -> None:
        plan = core.plan(mode, every)
        if plan is None:
            return
        if plan.ocr:
            self._ocr_ready()
        ctx.progress(None, "Кадры: нарезаю")
        work = dest_dir / "_work"  # внутри `slides.part`: оборвётся процесс — папку уберёт повтор шага
        work.mkdir()
        try:
            cut_frames = cut(media, work, plan, ctx)
            ctx.progress(None, f"Кадры: сравниваю {len(cut_frames)}")
            if plan.dedupe:
                cut_frames = core.distinct(cut_frames, lambda tf: image_hash(tf[1]))
            names: set[str] = set()
            kept: list[tuple[str, float, Path]] = []
            for t, src in cut_frames:
                name = core.unique_name(max(t, 0.0), names)
                names.add(name)
                shutil.move(src, dest_dir / name)
                kept.append((name, t, dest_dir / name))
        finally:
            shutil.rmtree(work, ignore_errors=True)
        if plan.ocr:
            self._write_ocr(dest_dir, kept, ctx)

    def _ocr_ready(self) -> None:
        if self._ocr is macos_ocr:
            try:
                importlib.import_module("ocrmac.ocrmac")
            except ImportError:
                raise MTError(E.BAD_REQUEST, "режим describe требует ocrmac (только macOS): uv sync на Mac") from None

    def _write_ocr(self, dest_dir: Path, kept: list[tuple[str, float, Path]], ctx: StepContext) -> None:
        chunks: list[str] = []
        for i, (name, t, path) in enumerate(kept):
            if ctx.cancelled():
                raise MTError(E.INTERNAL, "распознавание остановлено")
            ctx.progress(i / len(kept), "Кадры: читаю текст")
            stamp = core.clock(t)
            chunks.append(f"--- {name} [{stamp[:2]}:{stamp[2:4]}:{stamp[4:]}] ---\n{self._ocr(path).strip()}\n")
        (dest_dir / "_ocr.txt").write_text("\n".join(chunks), encoding="utf-8")
