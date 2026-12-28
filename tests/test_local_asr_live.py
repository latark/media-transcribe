"""Живая расшифровка на Mac: настоящий процесс модели (`adapters/asr_worker.py`) на синтетической речи `say`.

Идёт только с `MT_LIVE_ASR=1` и поставленным окружением (`media-transcribe setup`; корень — `MT_LIVE_ASR_ROOT`,
по умолчанию `~/.local/share/media-transcribe`): модель грузится несколько секунд и занимает гигабайты памяти.
Модель — `MT_LIVE_ASR_MODEL` (по умолчанию parakeet); GigaAM v4 — русская фраза
голосом Milena, TinyASR — русская и английская (Samantha, с термином), остальным — английская с языком
задания `en`. Обычный прогон тестов её не трогает; процесс модели в
покрытие не входит (pyproject.toml, `coverage.run.omit`).
"""

import os
import shutil
import subprocess
from pathlib import Path
from typing import cast

import pytest
from fakes import QuietCtx

from media_transcribe.adapters import proc
from media_transcribe.adapters.local_asr import MacAsr
from media_transcribe.core import engine

pytestmark = [
    pytest.mark.skipif(os.environ.get("MT_LIVE_ASR") != "1", reason="живая модель: MT_LIVE_ASR=1"),
    pytest.mark.timeout(600),
]

# Три секунды тишины, фраза, ещё тишина: тишину модель получать не должна, слова — со временем от начала записи.
SPEECH = "[[slnc 3000]] Hello world. This is a short test of local speech recognition. [[slnc 2000]]"
SPEECH_AT_ONCE = "Hello world. This is a short test of local speech recognition."
SPEECH_RU = "[[slnc 3000]] Привет, мир. Это короткая проверка распознавания речи на компьютере. [[slnc 2000]]"


def test_live_tinyasr_other_language_is_wordless(tmp_path: Path) -> None:
    """Английская речь с самой первой секунды и языком задания `ru` (файл без `--lang`): процесс кончается успешно,
    слов нет. На это опирается замена модели в службе (`app/steps.transcribing_local`). С тишиной перед фразой
    (`SPEECH`, 3 с) та же модель слова находит — поэтому проба ниже этого случая не видит."""
    root = Path(os.environ.get("MT_LIVE_ASR_ROOT") or Path.home() / ".local" / "share" / "media-transcribe")
    asr = MacAsr(root)
    why = asr.ready(engine.TINYASR)
    if why:
        pytest.skip(why)
    if shutil.which("say") is None:
        pytest.skip("нет say")
    audio = tmp_path / "speech.aiff"
    done = proc.call(["say", "-o", str(audio), "-v", "Samantha", SPEECH_AT_ONCE], timeout=60)
    assert done.returncode == 0, done.stderr
    work = tmp_path / "work"
    work.mkdir()
    assert asr.transcribe(audio, work, engine.TINYASR, QuietCtx(), (), "ru")["words"] == []


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_live_transcribe(tmp_path: Path, lang: str) -> None:
    root = Path(os.environ.get("MT_LIVE_ASR_ROOT") or Path.home() / ".local" / "share" / "media-transcribe")
    model = os.environ.get("MT_LIVE_ASR_MODEL") or engine.PARAKEET
    if model != engine.TINYASR and (lang == "ru") != (model == engine.GIGAAM):
        pytest.skip("эта модель проверяется на другой фразе")
    asr = MacAsr(root)
    why = asr.ready(model)
    if why:
        pytest.skip(why)
    if shutil.which("say") is None:
        pytest.skip("нет say")
    russian = lang == "ru"
    expect = ("привет", "мир") if russian else ("hello", "world")
    voice = ["-v", "Milena", SPEECH_RU] if russian else ["-v", "Samantha", SPEECH]
    audio = tmp_path / "speech.aiff"
    done = proc.call(["say", "-o", str(audio), *voice], timeout=60)
    assert done.returncode == 0, done.stderr
    work = tmp_path / "work"
    work.mkdir()
    ctx = QuietCtx()
    try:
        terms = ("speech recognition",) if model == engine.TINYASR and not russian else ()
        got = asr.transcribe(audio, work, model, ctx, terms, lang)
    except subprocess.TimeoutExpired:  # pragma: no cover — предел самого адаптера
        pytest.fail("процесс модели не кончился")
    raw = got["words"]
    assert isinstance(raw, list) and raw, got
    words = cast(list[dict[str, object]], raw)
    text = " ".join(str(w["w"]).lower() for w in words)
    assert all(w in text for w in expect), text
    starts = [float(str(w["s"])) for w in words]
    assert starts == sorted(starts)
    assert starts[0] >= 2.0, starts  # первые три секунды — тишина
    assert ctx.labels and any("Расшифровываю на Mac" in str(label) for label in ctx.labels)
    assert int(str(got["pieces"])) >= 1
    print(f"живая проба {model}: {len(words)} слов, {got.get('wall_seconds')} с, пик {got.get('peak_bytes')} байт")
