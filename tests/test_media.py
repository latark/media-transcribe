"""ffprobe, кадры слайдов и yt-dlp: поведение, перенесённое из expert-corpus/add.py.

Перенесено из expert-corpus (tests/test_stages.py, tests/test_legacy_pipeline.py, tests/test_add_broker.py).
Медиа — синтетические, сделанные ffmpeg; yt-dlp подменён: в сеть тест не ходит.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from media_transcribe.adapters import ffmpeg, slide_frames, ytdlp
from media_transcribe.core.errors import MediaError

need_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="нет ffmpeg")


def _make(path: Path, *src: str, seconds: int = 2) -> Path:
    args = ["ffmpeg", "-nostdin", "-v", "error", "-y"]
    for s in src:
        args += ["-f", "lavfi", "-i", s]
    subprocess.run([*args, "-t", str(seconds), str(path)], check=True)
    return path


@need_ffmpeg
def test_probe_accepts_media_and_refuses_junk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    audio = _make(tmp_path / "a.m4a", "sine=frequency=440")
    got = ffmpeg.probe(audio)
    assert got["video"] is False
    assert 1 <= got["duration"] <= 3
    junk = tmp_path / "x.mp4"
    junk.write_text("не видео", encoding="utf-8")
    with pytest.raises(ffmpeg.ProbeError) as e:
        ffmpeg.probe(junk)
    assert e.value.code == "container"
    silent = _make(tmp_path / "v.mp4", "testsrc=size=64x64:rate=5")
    with pytest.raises(ffmpeg.ProbeError) as e:
        ffmpeg.probe(silent)
    assert e.value.code == "no_audio"
    monkeypatch.setattr(ffmpeg, "MAX_SECONDS", 1)
    with pytest.raises(ffmpeg.ProbeError) as e:
        ffmpeg.probe(audio)
    assert e.value.code == "duration"
    (tmp_path / "empty.mp3").write_bytes(b"")
    with pytest.raises(ffmpeg.ProbeError) as e:
        ffmpeg.probe(tmp_path / "empty.mp3")
    assert e.value.code == "size"


def test_probe_error_is_media_error() -> None:
    assert issubclass(ffmpeg.ProbeError, MediaError)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нужен ffmpeg")
def test_slide_frames_cuts_synthetic_video(tmp_path: Path) -> None:
    """Кадры слайдов режет отдельный процесс интерпретатора пакета — так их запускает make_slides."""
    video, out = tmp_path / "video.mp4", tmp_path / "slides"
    out.mkdir()
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=640x360:d=6",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=640x360:d=6",
            "-f",
            "lavfi",
            "-i",
            "color=c=white:s=640x360:d=6",
            "-filter_complex",
            "[0][1][2]concat=n=3:v=1:a=0",
            str(video),
        ],
        check=True,
    )
    assert Path(slide_frames.__file__) == ffmpeg.SLIDES_SCRIPT
    r = subprocess.run(
        [sys.executable, str(ffmpeg.SLIDES_SCRIPT), str(video), str(out)], check=True, capture_output=True, text=True
    )
    assert r.stdout.strip() == "3"
    assert sorted(p.name for p in out.glob("slide_*.jpg")) == ["slide_001.jpg", "slide_002.jpg", "slide_003.jpg"]
    rows = [line.split("\t") for line in (out / "_times.tsv").read_text(encoding="utf-8").splitlines()]
    assert [row[1] for row in rows] == ["0", "6", "12"]
    assert [row[2] for row in rows] == ["00:00:00", "00:00:06", "00:00:12"]  # её читает make_slides для _ocr.txt
    assert not (out / "_tmp").exists()


def test_yt_dlp_ignores_config_and_cookies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """yt-dlp без чужого конфига (там мог бы быть --cookies-from-browser) и без cookie в описании ролика."""
    calls: list[list[str]] = []

    def run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(ytdlp.proc, "call", run)
    ytdlp.youtube_meta("https://www.youtube.com/watch?v=abcdefghijk")
    with pytest.raises(MediaError):
        ytdlp.download_video("https://www.youtube.com/watch?v=abcdefghijk", tmp_path / "dl")
    assert calls
    assert all("--ignore-config" in c for c in calls)
    assert not any(a.startswith("--cookies") for a in calls[0])


def test_same_length_and_norm_title() -> None:
    """Те же правила сравнения роликов, что были в expert-corpus/add.py (find_existing, rutube_mirror)."""
    assert ytdlp.same_length(1000, 1025)
    assert not ytdlp.same_length(1000, 1100)
    assert not ytdlp.same_length(None, 1000)
    assert ytdlp.same_length(100, 119)  # не меньше 20 с
    assert ytdlp.norm_title(None) == ""


def test_rutube_mirror_without_channel_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Без файла людей вызывающего или без ссылки на канал Rutube нет — в сеть не идём."""

    def no_net(*_a: object, **_k: object) -> None:
        pytest.fail("без канала в сеть не ходим")

    monkeypatch.setattr(ytdlp.urllib.request, "urlopen", no_net)
    assert ytdlp.rutube_mirror("Лектор", "Урок", 600) is None
    people = tmp_path / "people.yaml"
    people.write_text("Лектор:\n  links:\n    youtube: https://example.test/x\n", encoding="utf-8")
    assert ytdlp.rutube_mirror("Лектор", "Урок", 600, people_file=people) is None
