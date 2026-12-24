"""ffprobe и флаги yt-dlp: поведение, перенесённое из expert-corpus/add.py.

Перенесено из expert-corpus (tests/test_stages.py, tests/test_legacy_pipeline.py, tests/test_add_broker.py).
Медиа — синтетические, сделанные ffmpeg; yt-dlp подменён: в сеть тест не ходит.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from media_transcribe.adapters import fetchers, ffmpeg, subtitles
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


def test_yt_dlp_ignores_config_and_cookies(tmp_path: Path) -> None:
    """yt-dlp службы без чужого конфига (там мог бы быть --cookies-from-browser) и без cookies у гостя."""
    url = "https://www.youtube.com/watch?v=abcdefghijk"
    calls = [fetchers.probe_command(url, None), fetchers.fetch_command(url, tmp_path, None),
             subtitles.command(url, tmp_path, False, None)]  # fmt: skip
    assert all("--ignore-config" in c for c in calls)
    assert not any(a.startswith("--cookies") for c in calls for a in c)
