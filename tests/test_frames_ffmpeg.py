"""Кадры на синтетическом видео ffmpeg: число кадров по режимам, отбор дублей, OCR, отмена."""

import shutil
import subprocess
import types
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest
from fakes import QuietCtx
from PIL import Image

from media_transcribe.adapters import ffmpeg as ff
from media_transcribe.adapters import frames as ad
from media_transcribe.adapters import ocr as ocr_mod
from media_transcribe.core.errors import BAD_REQUEST, MTError

need_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нет ffmpeg")


def _bar(bg: int, x: int, seconds: int) -> str:
    """Сегмент: фон яркости `bg`, чёрная полоса с левым краем `x`."""
    return f"color=c=0x{bg:02x}{bg:02x}{bg:02x}:s=320x240:r=10:d={seconds},drawbox=x={x}:y=0:w=80:h=240:c=black:t=fill"


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, capture_output=True, timeout=120)


@pytest.fixture
def slides_video(tmp_path: Path) -> Path:
    """18 с: A (0–6) → A2 (6–12, тот же рисунок, но фон темнее: сцена сменилась, хеш тот же) → B (12–18)."""
    out = tmp_path / "slides.mp4"
    segs = [_bar(255, 20, 6), _bar(110, 20, 6), _bar(255, 200, 6)]
    args: list[str] = []
    for s in segs:
        args += ["-f", "lavfi", "-i", s]
    _ffmpeg(
        *args,
        "-filter_complex",
        "[0][1][2]concat=n=3:v=1:a=0",
        "-force_key_frames",
        "expr:gte(t,n_forced*6)",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(out),
    )
    return out


@pytest.fixture
def screen_video(tmp_path: Path) -> Path:
    """65 с записи экрана: белый экран, по нему ползёт курсор 4 × 4 пикселя, смен нет."""
    out = tmp_path / "screen.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=white:s=320x240:r=2:d=65",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=4x4:r=2:d=65",
        "-filter_complex",
        "[0][1]overlay=x='4*t'",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(out),
    )
    return out


class _FractionCtx(QuietCtx):
    def __init__(self) -> None:
        super().__init__()
        self.fractions: list[float] = []

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        if fraction is not None:
            self.fractions.append(fraction)


def _spy_cmd(monkeypatch_target: str, work: Path, call: Callable[[Path, Path], object]) -> list[str]:
    """Команда ffmpeg, с которой `detect` или `cut` пошли бы в `_popen` / `_run_ffmpeg`, — без запуска."""
    seen: list[list[str]] = []

    class Stop(Exception):
        pass

    def spy(cmd: list[str], *_: object) -> None:
        seen.append(cmd)
        raise Stop

    original = getattr(ad, monkeypatch_target)
    setattr(ad, monkeypatch_target, spy)
    try:
        with pytest.raises(Stop):
            call(Path("in.mp4"), work)
    finally:
        setattr(ad, monkeypatch_target, original)
    return seen[0]


def _detect_cmd(work: Path) -> list[str]:
    return _spy_cmd("_popen", work, lambda m, w: ad.detect(m, w, QuietCtx()))


def _cut_cmd(work: Path) -> list[str]:
    plan = ad.core.plan("interval", 5)
    assert plan is not None
    return _spy_cmd("_run_ffmpeg", work, lambda m, w: ad.cut(m, w, plan, QuietCtx()))


def _run(media: Path, tmp_path: Path, mode: str, every: int | None = None, ocr: ad.Ocr | None = None) -> list[str]:
    dest = tmp_path / "slides"
    dest.mkdir()
    frames = ad.FfmpegFrames(ocr) if ocr else ad.FfmpegFrames()
    frames.extract(media, dest, mode, every, QuietCtx())
    assert not (dest / "_work").exists()
    return sorted(p.name for p in dest.glob("slide_*.jpg"))


def _text_line(seed: int) -> str:
    """Слайд 640 × 360: белый фон и «строка текста» — чёрные штрихи 2–8 px на одной высоте, рисунок от `seed`."""
    rng = np.random.default_rng(seed)
    boxes: list[str] = []
    x = 40
    while x < 600:
        w = int(rng.integers(2, 9))
        boxes.append(f"drawbox=x={x}:y=80:w={w}:h=30:c=black:t=fill")
        x += w + int(rng.integers(4, 15))
    return ",".join(boxes)


def _text_slides(out: Path, seeds: list[int], seconds: int, extra: str = "") -> Path:
    """Слайды, у которых меняется только строка текста на том же месте; ключевой кадр — один, в начале.

    `-g 1000 -sc_threshold 0`: прежний поиск сцены по ключевым кадрам видел бы только первый слайд.
    `extra` — фильтр поверх (голова в углу, шум).
    """
    args: list[str] = []
    for s in seeds:
        args += ["-f", "lavfi", "-i", f"color=c=white:s=640x360:r=10:d={seconds},{_text_line(s)}"]
    chain = "".join(f"[{i}]" for i in range(len(seeds))) + f"concat=n={len(seeds)}:v=1:a=0"
    _ffmpeg(*args, "-filter_complex", chain + extra, "-c:v", "libx264", "-g", "1000", "-sc_threshold", "0",
            "-pix_fmt", "yuv420p", str(out))  # fmt: skip
    return out


@need_ffmpeg
def test_slides_catches_text_only_change(tmp_path: Path) -> None:
    # баг 08.12: смена только текста на белом фоне — оценка сцены 0,02, dHash почти не меняется
    media = _text_slides(tmp_path / "text.mp4", [1, 2, 3], 5)
    assert _run(media, tmp_path, "slides") == ["slide_000000.jpg", "slide_000005.jpg", "slide_000010.jpg"]


@need_ffmpeg
def test_slides_same_picture_with_noise_is_one_frame(tmp_path: Path) -> None:
    media = _text_slides(tmp_path / "noise.mp4", [1, 1, 1], 5, ",noise=alls=8:allf=t")
    assert _run(media, tmp_path, "slides") == ["slide_000000.jpg"]


@need_ffmpeg
def test_slides_ignore_talking_head_in_corner(tmp_path: Path) -> None:
    head = ";testsrc2=s=160x120:r=10:d=30[h];[v][h]overlay=x=470:y=230"  # движется каждый кадр
    media = _text_slides(tmp_path / "head.mp4", [1, 2], 15, "[v]" + head)
    assert _run(media, tmp_path, "slides") == ["slide_000000.jpg", "slide_000015.jpg"]


@need_ffmpeg
def test_detect_deletes_jpgs_of_non_slides(tmp_path: Path) -> None:
    # jpg несостоявшихся кадров удаляются по ходу: на 2-часовой записи `_work` не копит 7200 файлов
    media = _text_slides(tmp_path / "text.mp4", [1, 2], 40)
    work = tmp_path / "work"
    work.mkdir()
    got = ad.detect(media, work, QuietCtx())
    assert [(t, p.name) for t, p in got] == [(0.0, "f_00001.jpg"), (40.0, "f_00041.jpg")]
    assert sorted(p.name for p in work.glob("f_*.jpg")) == ["f_00001.jpg", "f_00041.jpg"]


@need_ffmpeg
def test_slides_keep_scene_with_new_background(slides_video: Path, tmp_path: Path) -> None:
    # фон стал темнее (6 с) — сменилась вся картинка, это новый кадр (dHash режима screen счёл бы его дублем)
    assert _run(slides_video, tmp_path, "slides") == ["slide_000000.jpg", "slide_000006.jpg", "slide_000012.jpg"]
    assert not list((tmp_path / "slides").glob("f_*"))


@need_ffmpeg
def test_interval_every_n_seconds_without_dedupe(slides_video: Path, tmp_path: Path) -> None:
    names = _run(slides_video, tmp_path, "interval", every=5)
    assert names == ["slide_000000.jpg", "slide_000005.jpg", "slide_000010.jpg", "slide_000015.jpg"]


@need_ffmpeg
def test_screen_catches_every_text_change_on_same_background(tmp_path: Path) -> None:
    # ревизия 10.12: смена текста на одном фоне — оценка сцены 0,006–0,008, dHash 0–1; прежний screen брал кадры
    # только «не реже 30 с». Теперь 9 смен — 9 кадров, ни одного дубля.
    media = _text_slides(tmp_path / "text.mp4", list(range(1, 10)), 4)
    names = _run(media, tmp_path, "screen")
    assert names == [f"slide_{4 * i:06d}.jpg" for i in range(9)]


@need_ffmpeg
def test_screen_cursor_only_is_one_frame(screen_video: Path, tmp_path: Path) -> None:
    # курсор без смен текста — один слайд; прежнее «кадр не реже 30 с» больше не действует
    assert _run(screen_video, tmp_path, "screen") == ["slide_000000.jpg"]


@need_ffmpeg
def test_detect_reports_progress_by_duration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    media = _text_slides(tmp_path / "text.mp4", [1, 2], 6)
    monkeypatch.setattr(ad, "PROGRESS_EVERY", 0.0)
    ctx = _FractionCtx()
    work = tmp_path / "work"
    work.mkdir()
    ad.detect(media, work, ctx)
    assert ctx.fractions and ctx.fractions == sorted(ctx.fractions)
    assert 0 < ctx.fractions[0] <= ctx.fractions[-1] <= 1


def test_decode_options_come_before_input(tmp_path: Path) -> None:
    # `-skip_frame noref -threads 4` — опции входа: после `-i` они уже относились бы к выходу
    for cmd in (_detect_cmd(tmp_path), _cut_cmd(tmp_path)):
        assert cmd.index("-skip_frame") < cmd.index("-i") and cmd[cmd.index("-skip_frame") + 1] == "noref"
        assert cmd.index("-threads") < cmd.index("-i") and cmd[cmd.index("-threads") + 1] == "4"


@need_ffmpeg
def test_none_makes_no_frames(slides_video: Path, tmp_path: Path) -> None:
    assert _run(slides_video, tmp_path, "none") == []


@need_ffmpeg
def test_frames_are_images(slides_video: Path, tmp_path: Path) -> None:
    _run(slides_video, tmp_path, "slides")
    with Image.open(tmp_path / "slides" / "slide_000000.jpg") as img:
        assert img.size == (1280, 960)


@need_ffmpeg
def test_describe_writes_ocr_text(slides_video: Path, tmp_path: Path) -> None:
    names = _run(slides_video, tmp_path, "describe", ocr=lambda p: f"текст {p.name}"[:18])  # короче SAME_TEXT_MIN
    assert names == ["slide_000000.jpg", "slide_000006.jpg", "slide_000012.jpg"]
    ocr = (tmp_path / "slides" / "_ocr.txt").read_text(encoding="utf-8")
    assert "--- slide_000012.jpg [00:00:12] ---\nтекст slide_000012" in ocr
    assert ocr.index("slide_000000") < ocr.index("slide_000006") < ocr.index("slide_000012")


@need_ffmpeg
def test_describe_drops_frame_with_same_text(slides_video: Path, tmp_path: Path) -> None:
    # кадр в 6 с — тот же слайд на тёмном фоне: OCR тот же — кадр выброшен вместе с файлом
    texts = {"slide_000000.jpg": "Торги: задаток двадцать процентов", "slide_000012.jpg": "Риски покупателя на торгах"}
    texts["slide_000006.jpg"] = texts["slide_000000.jpg"]
    names = _run(slides_video, tmp_path, "describe", ocr=lambda p: texts[p.name])
    assert names == ["slide_000000.jpg", "slide_000012.jpg"]
    ocr = (tmp_path / "slides" / "_ocr.txt").read_text(encoding="utf-8")
    assert "slide_000006" not in ocr
    assert "--- slide_000012.jpg [00:00:12] ---\nРиски покупателя на торгах" in ocr


def test_describe_without_ocrmac_is_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(name: str) -> None:
        raise ImportError(name)

    monkeypatch.setattr(ocr_mod, "importlib", types.SimpleNamespace(import_module=boom))
    dest = tmp_path / "slides"
    dest.mkdir()
    with pytest.raises(MTError) as e:
        ad.FfmpegFrames().extract(tmp_path / "нет.mp4", dest, "describe", None, QuietCtx())
    assert e.value.code == BAD_REQUEST
    assert "ocrmac" in e.value.message
    assert list(dest.iterdir()) == []  # до ffmpeg не дошло


def test_unknown_mode_is_bad_request(tmp_path: Path) -> None:
    with pytest.raises(MTError) as e:
        ad.FfmpegFrames().extract(tmp_path / "x.mp4", tmp_path, "всё", None, QuietCtx())
    assert e.value.code == BAD_REQUEST


def test_ffmpeg_failure_names_reason(tmp_path: Path) -> None:
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"not a video")
    if not shutil.which("ffmpeg"):
        pytest.skip("нет ffmpeg")
    dest = tmp_path / "slides"
    dest.mkdir()
    with pytest.raises(MTError) as e:
        ad.FfmpegFrames().extract(junk, dest, "slides", None, QuietCtx())
    assert e.value.code == "INTERNAL"
    assert e.value.message.startswith("ffmpeg: ")


def test_cancel_stops_process_group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ad, "GRACE", 0.3)
    with pytest.raises(MTError, match="остановлен"):
        ad._run_ffmpeg(["sleep", "60"], tmp_path / "log", QuietCtx(cancelled=True))  # pyright: ignore[reportPrivateUsage]


def test_make_slides_reads_text_with_apple_vision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Старый `make_slides` (библиотека) читает кадры тем же движком, что и служба, — Tesseract не нужен."""
    script = tmp_path / "frames.py"
    script.write_text(
        "import sys, pathlib\n"
        "o = pathlib.Path(sys.argv[2])\n"
        "(o / 'slide_000001.jpg').write_bytes(b'x')\n"
        "(o / '_times.tsv').write_text('slide_000001.jpg\\t2\\t00:00:02\\n')\n",
        encoding="utf-8",
    )

    def fake_ocr(image: Path) -> str:
        return f"текст {image.name}\n"

    monkeypatch.setattr(ff, "macos_ocr", fake_ocr)
    monkeypatch.setattr(ff, "ready", lambda: None)
    out = tmp_path / "out"
    assert ff.make_slides(tmp_path / "v.mp4", out, log=lambda _m: None, script=script) == 1
    assert (out / "_ocr.txt").read_text(
        encoding="utf-8"
    ) == "--- slide_000001.jpg [00:00:02] ---\nтекст slide_000001.jpg\n"
