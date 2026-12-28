"""Кадры слайдов: ffmpeg режет по режиму, numpy и Pillow сравнивают, `ocrmac` читает текст (порт `app.ports.Frames`).

Правила режимов — `core/frames.py`; здесь только запуск программ. Время кадра берётся из строк `showinfo`
в stderr ffmpeg, имя кадра — `slide_<ЧЧММСС>.jpg`.

- slides, describe (`Plan.detect`): один проход ffmpeg, кадр в секунду в две ветки — ч/б проба в stdout
  (`core.SlideDetector` решает, новый ли слайд) и jpg в `_work`; кадры не-слайдов удаляются по ходу.
  describe ещё отбрасывает кадр, текст которого почти тот же, что у предыдущего (`core.same_text`).
- screen — то же, что slides (`SlideDetector`): запись экрана меняет текст на одном фоне, оценка сцены ffmpeg и
  dHash этого не видят (замеры 10.12: 0,006–0,008 и 0–1);
- interval: кадр каждые N с.

Разбор видео — `-skip_frame noref -threads 4` перед `-i`: декодер пропускает кадры, на которые никто не
ссылается (B-кадры), и работает в 4 потока. Проба (кадр в секунду) и jpg от этого не меняются: сверено на
синтетике 5 мин 1080p с `-bf 2` (байты проб те же, CPU 26 → 18 с).
"""

import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO

import numpy as np
from PIL import Image

from ..app.ports import StepContext
from ..core import errors as E
from ..core import frames as core
from ..core.errors import MTError
from . import ffmpeg
from .ocr import macos_ocr, ready
from .proc import Proc, release, spawn
from .proc import stop as stop_group

_PTS = re.compile(r"pts_time:\s*(-?[\d.]+)")
GRACE = 5.0  # отмена: `q` → 5 с → SIGTERM группе → SIGKILL (docs/architecture.md, «Нагрузка»)
TIMEOUT = 6 * 3600
_HEAD = ["ffmpeg", "-nostdin", "-nostats", "-hide_banner", "-loglevel", "info"]
_DECODE = ["-skip_frame", "noref", "-threads", "4"]  # опции входа: стоят перед `-i`
PROGRESS_EVERY = 5.0  # с: как часто detect сообщает ход шага
TEXT_FRAMES = 40  # кадров на сбор терминов: около 0,15 с на кадр

type Ocr = Callable[[Path], str]


def image_hash(path: Path) -> int:
    with Image.open(path) as img:
        small = img.convert("L").resize((core.HASH_WIDTH, core.HASH_HEIGHT), Image.Resampling.BOX)
        return core.dhash(small.tobytes())


def _popen(cmd: list[str], err: IO[bytes], stdout: int) -> Proc:
    return spawn(cmd, stdin=subprocess.PIPE, stdout=stdout, stderr=err)  # своя группа, запись в журнал групп


def _close_pipes(p: Proc) -> None:
    """Закрыть трубы ffmpeg (stdin всегда, stdout у detect): иначе файловые объекты висят до сборки мусора.
    Кончившийся ffmpeg уходит из журнала групп (`proc.release`)."""
    for pipe in (p.stdin, p.stdout):
        if pipe is not None:
            pipe.close()
    release(p)


def _check_exit(proc: Proc, log: Path) -> None:
    """Код ffmpeg не 0 — последняя строка его stderr в сообщении; «No space left» — DISK_FULL."""
    if proc.returncode != 0:
        tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1:] or ["?"]
        code = E.DISK_FULL if "No space left" in tail[0] else E.INTERNAL
        raise MTError(code, f"ffmpeg: {tail[0][:300]}")


def _run_ffmpeg(cmd: list[str], log: Path, ctx: StepContext) -> None:
    """ffmpeg в своей группе процессов; отмена — по схеме из «Нагрузки». Весь stderr — в `log`."""
    with log.open("wb") as err:
        proc = _popen(cmd, err, subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + TIMEOUT
            while proc.poll() is None:
                if ctx.cancelled() or time.monotonic() > deadline:
                    _stop(proc)
                    raise MTError(E.INTERNAL, "ffmpeg остановлен (отмена или предел времени)")
                time.sleep(0.2)
        finally:
            _close_pipes(proc)
    _check_exit(proc, log)


def _stop(proc: Proc) -> None:
    """`q` ffmpeg (дописать файл и выйти), через `GRACE` секунд — `proc.stop`: SIGTERM группе, затем SIGKILL."""
    try:
        if proc.stdin:
            proc.stdin.write(b"q")
            proc.stdin.flush()
        proc.wait(GRACE)
    except subprocess.TimeoutExpired, OSError:
        pass
    if proc.poll() is None:
        stop_group(proc)


def _times(log: Path) -> list[float]:
    return [float(m.group(1)) for m in _PTS.finditer(log.read_text(encoding="utf-8", errors="replace"))]


def cut(media: Path, work: Path, plan: core.Plan, ctx: StepContext) -> list[tuple[float, Path]]:
    """interval (план без `detect`): ffmpeg → `work/f_00001.jpg…` и время каждого кадра, по порядку."""
    log = work / "ffmpeg.log"
    cmd = [
        *_HEAD,
        *_DECODE,
        "-i",
        str(media),
        "-an",
        "-sn",
        "-vf",
        core.video_filter(plan),
        "-fps_mode",
        "vfr",
        "-q:v",
        "4",
    ]
    cmd += ["-y", str(work / "f_%05d.jpg")]
    _run_ffmpeg(cmd, log, ctx)
    times = _times(log)
    files = sorted(work.glob("f_*.jpg"))
    if len(times) != len(files):
        raise MTError(E.INTERNAL, f"ffmpeg: кадров {len(files)}, времён {len(times)}")
    return list(zip(times, files, strict=True))


def detect(media: Path, work: Path, ctx: StepContext) -> list[tuple[float, Path]]:
    """slides, screen, describe: кадр в секунду, `core.SlideDetector` на пробах → кадры новых слайдов и их время.

    Ход шага — `ctx.progress(проб / длительность)` раз в `PROGRESS_EVERY` с; длительность неизвестна — без доли."""
    log = work / "ffmpeg.log"
    total = ffmpeg.duration(media) or 0.0
    next_report = time.monotonic() + PROGRESS_EVERY
    cmd = [*_HEAD, *_DECODE, "-i", str(media), "-an", "-sn", "-filter_complex", core.detect_filter()]
    cmd += ["-map", "[probe]", "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"]
    cmd += ["-map", "[jpg]", "-fps_mode", "passthrough", "-q:v", "4", "-y", str(work / "f_%05d.jpg")]
    size = core.PROBE_WIDTH * core.PROBE_HEIGHT
    detector = core.SlideDetector()
    kept: list[int] = []
    seen = 0  # проб прочитано
    decided = 0  # проб с решением: кадры не-слайдов среди них удаляются сразу, `_work` не растёт

    def settle(picked: list[int], upto: int) -> None:
        nonlocal decided
        kept.extend(picked)
        keep = set(picked)
        for n in range(decided, upto):
            if n not in keep:
                (work / f"f_{n + 1:05d}.jpg").unlink(missing_ok=True)
        decided = upto

    with log.open("wb") as err:
        proc = _popen(cmd, err, subprocess.PIPE)
        try:
            stdout = proc.stdout
            if stdout is None:  # pragma: no cover — Popen с PIPE всегда даёт поток
                raise MTError(E.INTERNAL, "ffmpeg: нет stdout")
            deadline = time.monotonic() + TIMEOUT
            while len(buf := stdout.read(size)) == size:
                if ctx.cancelled() or time.monotonic() > deadline:
                    _stop(proc)
                    raise MTError(E.INTERNAL, "ffmpeg остановлен (отмена или предел времени)")
                frame = np.frombuffer(buf, dtype=np.uint8).reshape(core.PROBE_HEIGHT, core.PROBE_WIDTH)
                seen += 1
                settle(detector.push(frame), max(0, seen - core.LIVE_WINDOW))
                if total > 0 and time.monotonic() >= next_report:
                    ctx.progress(seen / core.PROBE_FPS / total, "Кадры: нарезаю")
                    next_report = time.monotonic() + PROGRESS_EVERY
            proc.wait()
        finally:
            _close_pipes(proc)
    _check_exit(proc, log)
    settle(detector.finish(), seen)
    times = _times(log)
    if len(times) != seen:
        raise MTError(E.INTERNAL, f"ffmpeg: проб {seen}, времён {len(times)}")
    out: list[tuple[float, Path]] = []
    for n in kept:
        path = work / f"f_{n + 1:05d}.jpg"
        if not path.exists():
            raise MTError(E.INTERNAL, f"ffmpeg: нет кадра {path.name} (проба {n + 1} из {seen})")
        out.append((times[n], path))
    return out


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
            if plan.detect:
                cut_frames = detect(media, work, ctx)
            else:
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

    def text(self, slides: Path) -> str:
        """`_ocr.txt`, если он есть (describe); иначе распознать не больше `TEXT_FRAMES` кадров, взятых равномерно."""
        ready_text = slides / "_ocr.txt"
        if ready_text.is_file():
            return ready_text.read_text(encoding="utf-8", errors="replace")
        frames = sorted(slides.glob("*.jpg"))
        step = max(1, -(-len(frames) // TEXT_FRAMES))
        out: list[str] = []
        for frame in frames[::step]:
            try:
                out.append(self._ocr(frame))
            except MTError:  # ocrmac нет — термины соберутся из остальных источников
                break
        return "\n".join(out)

    def _ocr_ready(self) -> None:
        if self._ocr is macos_ocr:
            ready()

    def _write_ocr(self, dest_dir: Path, kept: list[tuple[str, float, Path]], ctx: StepContext) -> None:
        """Текст кадров в `_ocr.txt`; кадр с почти тем же текстом, что у предыдущего оставленного, удаляется."""
        chunks: list[str] = []
        last: str | None = None
        for i, (name, t, path) in enumerate(kept):
            if ctx.cancelled():
                raise MTError(E.INTERNAL, "распознавание остановлено")
            ctx.progress(i / len(kept), "Кадры: читаю текст")
            text = self._ocr(path).strip()
            if last is not None and core.same_text(last, text):
                path.unlink()
                continue
            last = text
            stamp = core.clock(t)
            chunks.append(f"--- {name} [{stamp[:2]}:{stamp[2:4]}:{stamp[4:]}] ---\n{text}\n")
        (dest_dir / "_ocr.txt").write_text("\n".join(chunks), encoding="utf-8")
