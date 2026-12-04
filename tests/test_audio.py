"""Порт `Audio` службы (adapters/audio.py): параметры как у make_audio, формат mp3 явно, коды ошибок ffmpeg."""

import os
from pathlib import Path

import pytest
from fakes import QuietCtx

from media_transcribe.adapters import audio, ffmpeg
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError


def test_command_same_args_as_make_audio() -> None:
    cmd = audio.command(Path("/j/media.mp4"), Path("/j/audio.mp3.part"))
    assert cmd[cmd.index("-i") + 1] == "/j/media.mp4"
    i = cmd.index("-vn")
    assert tuple(cmd[i : i + len(ffmpeg.AUDIO_ARGS)]) == ffmpeg.AUDIO_ARGS == ("-vn", "-ac", "1", "-b:a", "64k")
    assert cmd[-3:] == ["-f", "mp3", "/j/audio.mp3.part"]  # во временный .part: формат по имени не угадать


def test_cut_and_silence_commands() -> None:
    """Кусок — без перекодирования (`-c copy`) и в mp3 явно (пишется во временный .part); паузы — silencedetect."""
    cmd = audio.cut_command(Path("/j/audio.mp3"), 3.5, 7.1, Path("/j/audio_2.mp3.part"))
    assert cmd[cmd.index("-c") + 1] == "copy"
    assert cmd[cmd.index("-ss") + 1] == "3.500" and cmd[cmd.index("-t") + 1] == "3.600"
    assert cmd[-3:] == ["-f", "mp3", "/j/audio_2.mp3.part"]
    sil = audio.silence_command(Path("/j/audio.mp3"))
    assert sil[sil.index("-af") + 1] == f"silencedetect=noise={audio.NOISE}:d={audio.MIN_PAUSE}"


def fake_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    d = tmp_path / "bin"
    d.mkdir()
    (d / "ffmpeg").write_text("#!/bin/sh\n" + body, encoding="utf-8")
    (d / "ffmpeg").chmod(0o755)
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ.get('PATH', '')}")


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ('echo "audio.mp3.part: No space left on device" >&2; exit 1\n', E.DISK_FULL),
        ('echo "Invalid data found when processing input" >&2; exit 1\n', E.INTERNAL),
        ("exit 0\n", E.INTERNAL),  # без ошибки, но файла нет
    ],
)
def test_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, code: str) -> None:
    fake_ffmpeg(tmp_path, monkeypatch, body)
    with pytest.raises(MTError) as e:
        audio.FfmpegAudio().extract(tmp_path / "media.mp4", tmp_path / "audio.mp3.part", QuietCtx())
    assert e.value.code == code


def test_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ffmpeg(tmp_path, monkeypatch, 'for last; do :; done; printf mp3 > "$last"\n')
    dest = tmp_path / "audio.mp3.part"
    audio.FfmpegAudio().extract(tmp_path / "media.mp4", dest, QuietCtx())
    assert dest.read_bytes() == b"mp3"
