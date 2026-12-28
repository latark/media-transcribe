"""Потерянная речь (core/quality.py, порт `Speech`): предупреждение вместо провала и дорасшифровка пропуска
(core/refill.py, ADR 0011).

Синтетика: слова и тишина — числа, детектор речи — подделка; настоящий детектор на синтетической речи — живой тест
в конце (`MT_LIVE_ASR=1`).
"""

import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from fakes import FakeAudio, Fakes, QuietCtx
from test_service import Env

from media_transcribe.adapters import proc
from media_transcribe.adapters.audio import FfmpegAudio
from media_transcribe.adapters.local_asr import MacAsr
from media_transcribe.adapters.speech import SileroSpeech
from media_transcribe.app import show_ops
from media_transcribe.app.ports import Ports, Silences, StepContext
from media_transcribe.cli import format_show, format_status
from media_transcribe.core import engine, quality, refill
from media_transcribe.core import errors as E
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


def checked(words: dict[str, Any], seconds: float, speech_end: float | None = None, pieces: Any = ()) -> dict[str, Any]:
    """`quality.check` с непроверенными детектором промежутками, как у службы без окружения расшифровки."""
    gaps = [quality.Gap(a, b, None) for a, b in quality.suspects(words, seconds)]
    return quality.check(words, seconds, speech_end, pieces, gaps)


def lost_spans(report: dict[str, Any]) -> list[tuple[float, float]]:
    return [(g["start"], g["end"]) for g in report["missing"]]


def test_heard_joins_short_pauses_only() -> None:
    speech = [(0.0, 8.0), (10.0, 19.0), (40.0, 46.0), (60.0, 61.0)]
    assert quality.heard((0.0, 90.0), speech) == 17.0  # пауза 2 с блок не рвёт
    assert quality.heard((12.0, 45.0), speech) == 7.0  # только внутри промежутка; пауза 21 с — разные блоки
    assert quality.heard((70.0, 90.0), speech) == 0.0
    # выкрики раз в 10 с посреди музыки в блок не складываются
    assert quality.heard((0.0, 600.0), [(t, t + 2.0) for t in range(0, 600, 10)]) == 2.0


def test_check_warns_on_heard_gap_and_keeps_the_rest() -> None:
    report = quality.check(LAST_FIVE, 25.0, gaps=[quality.Gap(0.0, 20.0, 19.97)])
    assert report["ok"] is True and lost_spans(report) == [(0.0, 20.0)]
    assert quality.warnings_of(report) == [
        {"code": "missing_speech", "start": 0.0, "end": 20.0, "speech_seconds": 19.97, "message": "пропуск 0:00–0:20"}
    ]
    report = quality.check(LAST_FIVE, 25.0, gaps=[quality.Gap(0.0, 20.0, 0.5), quality.Gap(0.0, 20.0, None)])
    assert [g["speech_seconds"] for g in report["gaps"]] == [0.5, None]
    assert report["missing"] == [] and quality.warnings_of(report) == []
    assert quality.check(said((0, 25)), 25.0)["gaps"] == []
    assert quality.warnings_of({}) == []
    assert quality.clock(3725) == "1:02:05"


def test_tail_is_judged_by_speech_not_by_end_of_audio() -> None:
    """«Повторите за мной»: после последнего слова 38 с звука, а речи в них — короткие реплики на 11 с."""
    words = said((0, 200))
    bursts = [(202.0 + 3 * i, 203.0 + 3 * i) for i in range(12)]
    found = quality.heard((200.0, 238.0), bursts)
    assert found == 12.0
    report = quality.check(words, 240.0, 238.0, gaps=[quality.Gap(200.0, 240.0, found)])
    assert report["missing"] == []


def run(tmp_path: Path, words: dict[str, Any], seconds: float, **fakes: Any) -> tuple[Env, int]:
    env = Env(tmp_path, Fakes(words={"language": "ru", "speakers": {}, **words}, audio_seconds=seconds, **fakes))
    job = env.add()
    env.drain()
    return env, job.id


def read(env: Env, job_id: int, name: str) -> dict[str, Any]:
    return json.loads((Path(env.job(job_id).result_dir or "") / name).read_text(encoding="utf-8"))


def warned(env: Env, job_id: int) -> list[str]:
    job = env.job(job_id)
    assert job.state is State.DONE, (job.state, job.error_code, job.error_message)
    view = env.service.job_view(job)
    return [w["message"] for w in cast(list[dict[str, str]], view["warnings"])]


@pytest.mark.parametrize(
    ("words", "seconds", "speech", "where"),
    [
        (LAST_FIVE, 25.0, [(0.0, 25.0)], "0:00–0:20"),
        (said((0, 30), (60, 90)), 90.0, [(30.0, 60.0)], "0:30–1:00"),
        (said((0, 30)), 60.0, [(30.0, 60.0)], "0:30–1:00"),
    ],
    ids=["начало", "середина", "конец"],
)
def test_service_lost_speech_is_done_with_warning_without_model(
    tmp_path: Path, words: dict[str, Any], seconds: float, speech: list[tuple[float, float]], where: str
) -> None:
    env, job_id = run(tmp_path, words, seconds, speech=speech)
    assert warned(env, job_id) == [f"пропуск {where}"]
    assert env.fakes.trashed == ["meeting-1"] and env.fakes.calls["local"] == 0
    d = env.paths.job_dir(job_id)
    assert not (d / "vad.part").exists() and not (d / "refill.json").exists()
    out = Path(env.job(job_id).result_dir or "")
    assert (out / "transcript.md").is_file()
    view = show_ops.result_view(out)
    assert view is not None and view["refilled"] == []
    assert [w["message"] for w in view["warnings"]] == [f"пропуск {where}"]
    text = format_show({"key": "k", "job": None, "registry": None, "result": view})
    assert f"проверьте: пропуск {where}" in text and f"без слов: {where}" not in text
    status = {"jobs": [env.service.job_view(env.job(job_id))], "queue": env.service.queue_view()}
    assert f"проверьте: пропуск {where}" in format_status(status)


def spoken(count: int, *, start: float = 0.0, step: float = 0.5) -> list[dict[str, Any]]:
    """Слова процесса модели: время от начала вырезанного куска."""
    return [{"w": f"новое{i}", "s": start + i * step, "e": start + i * step + 0.4} for i in range(count)]


@pytest.mark.parametrize(
    ("words", "seconds", "speech", "window", "gap"),
    [
        (LAST_FIVE, 25.0, [(0.0, 25.0)], (0.0, 22.5), (0.0, 20.0)),
        (said((0, 30), (60, 90)), 90.0, [(30.0, 60.0)], (27.5, 62.5), (30.0, 60.0)),
    ],
    ids=["начало", "середина"],
)
def test_service_gap_is_refilled(  # noqa: PLR0913, PLR0917 — случай параметризации
    tmp_path: Path,
    words: dict[str, Any],
    seconds: float,
    speech: list[tuple[float, float]],
    window: tuple[float, float],
    gap: tuple[float, float],
) -> None:
    env = Env(tmp_path, Fakes(words={"language": "ru", "speakers": {}, **words}, audio_seconds=seconds,
                              speech=speech, local=True))  # fmt: skip
    length = window[1] - window[0]
    env.fakes.local_words = spoken(int(length * 2))  # весь кусок, вместе с полями
    job = env.add(engine="krisp")
    env.drain()
    assert warned(env, job.id) == []
    assert env.fakes.cuts == [window] and env.fakes.calls["local"] == 1
    got = read(env, job.id, "words.json")["words"]
    added = [w for w in got if w.get("refill")]
    assert len(got) == len(words["words"]) + len(added)
    assert all(w["refill"] == "parakeet" and w["sp"] == "1" for w in added)
    assert all(gap[0] <= (w["s"] + w["e"]) / 2 <= gap[1] for w in added)  # слова из полей не задвоены
    assert len(added) == int((gap[1] - gap[0]) * 2)
    assert [w["s"] for w in got] == sorted(w["s"] for w in got)
    q = read(env, job.id, "quality.json")
    refilled = [{"start": gap[0], "end": gap[1], "words": len(added), "model": "parakeet"}]
    assert q["refilled"] == refilled and q["missing"] == []
    out = Path(env.job(job.id).result_dir or "")
    assert added[0]["w"] in (out / "transcript.md").read_text(encoding="utf-8")
    view = show_ops.result_view(out)
    assert view is not None and view["refilled"] == refilled
    assert "дорасшифровано на Mac" in format_show({"key": "k", "job": None, "registry": None, "result": view})
    assert not (env.paths.job_dir(job.id) / "refill.part").exists()
    assert env.fakes.trashed == ["meeting-1"]


@pytest.mark.parametrize("trouble", ["модель не готова", "мало памяти", "модель упала"])
def test_service_gap_stays_when_model_cannot(tmp_path: Path, trouble: str) -> None:
    env = Env(tmp_path, Fakes(words={"language": "ru", "speakers": {}, **LAST_FIVE}, audio_seconds=25.0,
                              speech=[(0.0, 25.0)], local=True))  # fmt: skip
    if trouble == "модель не готова":
        env.fakes.local_ready = "не поставлена"
    elif trouble == "мало памяти":
        env.fakes.available = 1024**3 // 4
    else:
        env.fakes.fail["local"] = [MTError(E.UNAVAILABLE, "процесс модели упал")]
    job = env.add(engine="krisp")
    env.drain()
    assert warned(env, job.id) == ["пропуск 0:00–0:20"]
    assert env.fakes.calls["local"] == (1 if trouble == "модель упала" else 0)
    assert "refilled" not in read(env, job.id, "quality.json")


@pytest.mark.parametrize(
    ("words", "seconds", "speech"),
    [
        (said((30, 90)), 90.0, []),  # заставка с музыкой
        (said((0, 36)), 56.0, [(38.0 + 3 * i, 39.0 + 3 * i) for i in range(5)]),  # паузы и короткие реплики
    ],
    ids=["музыкальная заставка", "повторите за мной"],
)
def test_service_no_false_alarm(
    tmp_path: Path, words: dict[str, Any], seconds: float, speech: list[tuple[float, float]]
) -> None:
    env = Env(tmp_path, Fakes(words={"language": "ru", "speakers": {}, **words}, audio_seconds=seconds,
                              speech=speech, local=True))  # fmt: skip
    job = env.add(engine="krisp")
    env.drain()
    assert warned(env, job.id) == []
    assert env.fakes.calls["local"] == 0 and env.fakes.calls["cut"] == 0


def test_splice_takes_only_gap_words_and_is_repeatable() -> None:
    words = [
        {"w": "до", "s": 9.0, "e": 9.8, "sp": "1"},
        {"w": "после", "s": 30.1, "e": 30.8, "sp": "2"},
    ]
    found = [
        {"w": "До.", "s": 1.8, "e": 2.6},  # то же слово, что «до», чуть позже
        {"w": "первое", "s": 3.0, "e": 3.4, "c": 0.5},
        {"w": "последнее", "s": 21.0, "e": 21.4},
        {"w": "после", "s": 22.7, "e": 23.3},  # в поле за пропуском
    ]
    gap, offset = (9.8, 30.1), 7.3
    out, added = refill.splice(words, found, gap, offset, "gigaam")
    assert added == 2
    assert [(w["w"], w["sp"]) for w in out] == [("до", "1"), ("первое", "1"), ("последнее", "2"), ("после", "2")]
    assert out[1] == {"w": "первое", "s": 10.3, "e": 10.7, "sp": "1", "c": 0.5, "refill": "gigaam"}
    again, added = refill.splice(out, found, gap, offset, "gigaam")
    assert (again, added) == (out, 2)
    assert refill.splice([], found[1:2], (0.0, 20.0), 0.0, "parakeet")[0][0]["sp"] == "1"
    assert refill.window((1.0, 20.0), 21.0) == (0.0, 21.0)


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


@pytest.mark.skipif(os.environ.get("MT_LIVE_ASR") != "1", reason="живая дорасшифровка: MT_LIVE_ASR=1")
@pytest.mark.timeout(600)
def test_live_refill_of_lost_beginning(tmp_path: Path) -> None:
    """25 с сплошной речи, а «Krisp» (подделка) отдал слова только за последние 5 с: детектор речи и модель на Mac —
    настоящие. Запись — `MT_LIVE_ASR_AUDIO` (в репозитории её нет), без неё — голос `say`."""
    root = Path(os.environ.get("MT_LIVE_ASR_ROOT") or Path.home() / ".local" / "share" / "media-transcribe")
    asr, detector = MacAsr(root), SileroSpeech(root)
    if not detector.python.is_file() or asr.ready(engine.PARAKEET) or shutil.which("ffmpeg") is None:
        pytest.skip("нет окружения расшифровки, модели или ffmpeg")
    audio = os.environ.get("MT_LIVE_ASR_AUDIO")
    if audio:
        source = Path(audio)
    elif shutil.which("say") is None:
        pytest.skip("нет say")
    else:
        source = tmp_path / "voice.aiff"
        text = "This is a long continuous sentence about testing the speech detector, and it goes on and on. " * 5
        assert proc.call(["say", "-o", str(source), text], timeout=60).returncode == 0
    real = FfmpegAudio()

    class Sound(FakeAudio):
        def extract(self, media: Path, dest: Path, ctx: StepContext) -> None:
            real.extract(source, dest, ctx)

        def silences(self, audio: Path, ctx: StepContext) -> Silences:
            return real.silences(audio, ctx)

        def cut(self, audio: Path, start: float, end: float, dest: Path, ctx: StepContext) -> None:
            real.cut(audio, start, end, dest, ctx)

    seconds = real.silences(source, QuietCtx()).duration
    last = said((seconds - 5.0, seconds - 0.1))

    class Real(Fakes):
        @property
        def ports(self) -> Ports:
            return replace(super().ports, audio=Sound(self), local=asr, speech=detector)

    env = Env(tmp_path, Real(words={"language": "ru", "speakers": {"1": "Спикер 1"}, **last}))
    job = env.add(engine="krisp")
    env.drain()
    assert warned(env, job.id) == []
    words = read(env, job.id, "words.json")["words"]
    early = [w for w in words if w["s"] < seconds - 5.0]
    assert len(early) > 20 and all(w["refill"] == engine.PARAKEET for w in early)
    print(f"живая дорасшифровка: {len(early)} слов за 0–{seconds - 5.0:.0f} с из {len(words)}:")
    print(" ".join(w["w"] for w in words))
