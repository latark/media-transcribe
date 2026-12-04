"""Кадры на синтетическом видео ffmpeg: число кадров по режимам, отбор дублей, OCR, отмена."""

import shutil
import subprocess
import types
from pathlib import Path

import pytest
from fakes import QuietCtx
from PIL import Image

from media_transcribe.adapters import frames as ad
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
    """65 с записи экрана: полоса ползёт слева направо, резких смен нет."""
    out = tmp_path / "screen.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=white:s=320x240:r=2:d=65",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=40x240:r=2:d=65",
        "-filter_complex",
        "[0][1]overlay=x='4*t'",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(out),
    )
    return out


def _run(media: Path, tmp_path: Path, mode: str, every: int | None = None, ocr: ad.Ocr | None = None) -> list[str]:
    dest = tmp_path / "slides"
    dest.mkdir()
    frames = ad.FfmpegFrames(ocr) if ocr else ad.FfmpegFrames()
    frames.extract(media, dest, mode, every, QuietCtx())
    assert not (dest / "_work").exists()
    return sorted(p.name for p in dest.glob("slide_*.jpg"))


@need_ffmpeg
def test_slides_dedupes_same_picture(slides_video: Path, tmp_path: Path) -> None:
    # сцена менялась трижды (кадры в 0, 6 и 12 с), но кадр в 6 с — тот же слайд на тёмном фоне
    assert _run(slides_video, tmp_path, "slides") == ["slide_000000.jpg", "slide_000012.jpg"]


@need_ffmpeg
def test_interval_every_n_seconds_without_dedupe(slides_video: Path, tmp_path: Path) -> None:
    names = _run(slides_video, tmp_path, "interval", every=5)
    assert names == ["slide_000000.jpg", "slide_000005.jpg", "slide_000010.jpg", "slide_000015.jpg"]


@need_ffmpeg
def test_screen_at_least_one_frame_per_30_seconds(screen_video: Path, tmp_path: Path) -> None:
    assert _run(screen_video, tmp_path, "screen") == ["slide_000000.jpg", "slide_000030.jpg", "slide_000100.jpg"]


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
    names = _run(slides_video, tmp_path, "describe", ocr=lambda p: f"текст {p.name}")
    assert names == ["slide_000000.jpg", "slide_000012.jpg"]
    ocr = (tmp_path / "slides" / "_ocr.txt").read_text(encoding="utf-8")
    assert "--- slide_000012.jpg [00:00:12] ---\nтекст slide_000012.jpg" in ocr
    assert ocr.index("slide_000000") < ocr.index("slide_000012")


def test_describe_without_ocrmac_is_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(name: str) -> None:
        raise ImportError(name)

    monkeypatch.setattr(ad, "importlib", types.SimpleNamespace(import_module=boom))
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
