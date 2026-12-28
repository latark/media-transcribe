"""Участки без слов: речь потеряна в начале или середине, а конец на месте (core/quality.py, порт `Speech`).

Синтетика: слова и тишина — числа, детектор речи — подделка; настоящий детектор на синтетической речи — живой тест
в конце (`MT_LIVE_ASR=1`).
"""

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from fakes import Fakes, QuietCtx
from test_service import Env

from media_transcribe.adapters import proc
from media_transcribe.adapters.speech import SileroSpeech
from media_transcribe.app import show_ops
from media_transcribe.cli import format_show
from media_transcribe.core import errors as E
from media_transcribe.core import quality
from media_transcribe.core.errors import MTError
from media_transcribe.core.states import State


def said(*spans: tuple[float, float], per_second: int = 2, engine: str = "krisp") -> dict[str, Any]:
    """Слова подряд внутри участков `spans`."""
    words = [
        {"w": "слово", "s": a + i / per_second, "e": a + (i + 1) / per_second, "sp": "1"}
        for a, b in spans
        for i in range(int((b - a) * per_second))
    ]
    return {"engine": engine, "words": words}


# Как в замере 28.12.2026: 25 с сплошной речи, а Krisp вернул слова только за последние 5 с.
LAST_FIVE = said((20.0, 25.0))


@pytest.mark.parametrize(
    ("words", "seconds", "silences", "expected"),
    [
        (LAST_FIVE, 25.0, [], [(0.0, 20.0)]),  # начало
        (said((0, 30), (60, 90)), 90.0, [], [(30.0, 60.0)]),  # середина
        (said((0, 30)), 60.0, [], [(30.0, 60.0)]),  # хвост
        (said((0, 30), (60, 90)), 90.0, [(31.0, 59.0)], []),  # дыра тихая
        (said((0, 30), (60, 90)), 90.0, [(31.0, 40.0)], [(30.0, 60.0)]),  # звука в дыре всё ещё 21 с
        (said((0, 30), (45, 90)), 90.0, [], []),  # 15 с — допустимо
        (said((0, 30), (60, 90), engine="subtitles"), 90.0, [], []),
        (said((0, 30)), None, [], []),
        ({"engine": "krisp", "words": "нет"}, 90.0, [], []),
        ({"engine": "krisp", "words": ["мусор", {"s": None}]}, 90.0, [], []),
    ],
)
def test_suspects(
    words: dict[str, Any], seconds: float | None, silences: list[tuple[float, float]], expected: list[Any]
) -> None:
    assert quality.suspects(words, seconds, silences) == expected


def test_heard_joins_short_pauses_only() -> None:
    speech = [(0.0, 8.0), (10.0, 19.0), (40.0, 46.0), (60.0, 61.0)]
    assert quality.heard((0.0, 90.0), speech) == 17.0  # пауза 2 с блок не рвёт
    assert quality.heard((12.0, 45.0), speech) == 7.0  # только внутри промежутка; пауза 21 с — разные блоки
    assert quality.heard((70.0, 90.0), speech) == 0.0
    # выкрики раз в 10 с посреди музыки в блок не складываются
    assert quality.heard((0.0, 600.0), [(t, t + 2.0) for t in range(0, 600, 10)]) == 2.0


def test_check_fails_on_heard_gap_and_keeps_the_rest() -> None:
    with pytest.raises(MTError, match=r"речь без слов: 0:00–0:20 \(речи 20 с\)") as err:
        quality.check(LAST_FIVE, 25.0, gaps=[quality.Gap(0.0, 20.0, 19.97)])
    assert err.value.code == E.QUALITY
    report = quality.check(LAST_FIVE, 25.0, gaps=[quality.Gap(0.0, 20.0, 0.5), quality.Gap(0.0, 20.0, None)])
    assert report["ok"] is True
    assert [g["speech_seconds"] for g in report["gaps"]] == [0.5, None]
    assert quality.check(said((0, 25)), 25.0)["gaps"] == []
    assert quality.clock(3725) == "1:02:05"


def run(tmp_path: Path, words: dict[str, Any], seconds: float, **fakes: Any) -> tuple[Env, int]:
    env = Env(tmp_path, Fakes(words={"language": "ru", "speakers": {}, **words}, audio_seconds=seconds, **fakes))
    job = env.add()
    env.drain()
    return env, job.id


@pytest.mark.parametrize(
    ("words", "seconds", "speech", "where"),
    [
        (LAST_FIVE, 25.0, [(0.0, 25.0)], "0:00–0:20"),
        (said((0, 30), (60, 90)), 90.0, [(30.0, 60.0)], "0:30–1:00"),
    ],
    ids=["начало", "середина"],
)
def test_service_lost_speech_is_dead_and_meeting_stays(
    tmp_path: Path, words: dict[str, Any], seconds: float, speech: list[tuple[float, float]], where: str
) -> None:
    env, job_id = run(tmp_path, words, seconds, speech=speech)
    dead = env.job(job_id)
    assert (dead.state, dead.error_code) == (State.DEAD, E.QUALITY)
    assert where in (dead.error_message or "")
    assert env.fakes.trashed == []
    d = env.paths.job_dir(job_id)
    assert (d / "audio.mp3").is_file() and not (d / "quality.json").exists() and not (d / "vad.part").exists()


@pytest.mark.parametrize(
    ("speech", "heard", "note"),
    [([], 0.0, "речи 0 с — не пропуск"), (None, None, "речь не проверена")],
    ids=["музыка без речи", "детектора нет"],
)
def test_service_gap_without_proof_passes_and_shows(
    tmp_path: Path, speech: list[tuple[float, float]] | None, heard: float | None, note: str
) -> None:
    env, job_id = run(tmp_path, said((0, 30), (60, 90)), 90.0, speech=speech)
    done = env.job(job_id)
    assert done.state is State.DONE, (done.error_code, done.error_message)
    out = Path(done.result_dir or "")
    q = json.loads((out / "quality.json").read_text(encoding="utf-8"))
    assert q["gaps"] == [{"start": 30.0, "end": 60.0, "speech_seconds": heard}]
    view = show_ops.result_view(out)
    assert view is not None and view["gaps"] == q["gaps"]
    text = format_show({"key": "k", "job": None, "registry": None, "result": view})
    assert f"без слов: 0:30–1:00 ({note})" in text


def test_service_silent_gap_never_calls_detector(tmp_path: Path) -> None:
    env, job_id = run(tmp_path, said((0, 30), (60, 90)), 90.0, silences=((30.5, 59.5),), speech=[(0.0, 90.0)])
    assert env.job(job_id).state is State.DONE
    assert env.fakes.speech_asked == []


def fake_python(root: Path, script: str) -> SileroSpeech:
    """Окружение расшифровки, где вместо Python — сценарий оболочки: путь `--out` — предпоследние аргументы."""
    python = root / "asr-venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nwhile [ "$1" != "--out" ]; do shift; done\nout="$2"\n{script}\n', encoding="utf-8")
    python.chmod(0o755)
    return SileroSpeech(root)


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ('echo "[[1.0, 2.5]]" > "$out"', [(1.0, 2.5)]),
        ("echo беда >&2; exit 1", None),
        ('echo "не json" > "$out"', None),
    ],
)
def test_speech_adapter(tmp_path: Path, script: str, expected: list[tuple[float, float]] | None) -> None:
    detector = fake_python(tmp_path, script)
    assert detector.speech(tmp_path / "a.mp3", [(0.0, 20.0)], tmp_path, QuietCtx()) == expected


def test_speech_adapter_without_environment(tmp_path: Path) -> None:
    assert SileroSpeech(tmp_path).speech(tmp_path / "a.mp3", [(0.0, 20.0)], tmp_path, QuietCtx()) is None


@pytest.mark.skipif(os.environ.get("MT_LIVE_ASR") != "1", reason="живой детектор речи: MT_LIVE_ASR=1")
def test_live_speech_tells_voice_from_tone(tmp_path: Path) -> None:
    root = Path(os.environ.get("MT_LIVE_ASR_ROOT") or Path.home() / ".local" / "share" / "media-transcribe")
    detector = SileroSpeech(root)
    if not detector.python.is_file() or shutil.which("say") is None or shutil.which("ffmpeg") is None:
        pytest.skip("нет окружения расшифровки, say или ffmpeg")
    voice, mixed = tmp_path / "voice.aiff", tmp_path / "mixed.wav"
    text = "This is a long continuous sentence about testing the speech detector, and it goes on and on. " * 5
    assert proc.call(["say", "-o", str(voice), text], timeout=60).returncode == 0
    done = proc.call(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=30", "-i", str(voice),
         "-filter_complex", "[0]aresample=16000[a];[1]aresample=16000[b];[a][b]concat=n=2:v=0:a=1", str(mixed)],
        timeout=60,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    found = detector.speech(mixed, [(0.0, 30.0), (30.0, 50.0)], tmp_path, QuietCtx())
    assert found is not None
    assert quality.heard((0.0, 30.0), found) == 0.0  # тон — не речь
    assert quality.heard((30.0, 50.0), found) > quality.GAP_SECONDS
