"""Куски для Krisp на синтетическом звуке ffmpeg (lavfi: синус и тишина) и служба с настоящим `FfmpegAudio`.

Предел куска в тестах — секунды (`Service(krisp_chunk=…)`), окно поиска паузы — четверть предела. Krisp —
подделки `tests/fakes.py`: id встреч `meeting-<n>`, слова куска — по id.
"""

import asyncio
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeFetcher, Fakes, QuietCtx

from media_transcribe.adapters import audio as audio_mod
from media_transcribe.adapters import ffmpeg
from media_transcribe.adapters.audio import FfmpegAudio
from media_transcribe.adapters.store import SQLiteStore
from media_transcribe.app.paths import Paths
from media_transcribe.app.ports import JSON, Options, StepContext
from media_transcribe.app.service import RetryPolicy, Service
from media_transcribe.core import chunks
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError, StepInterrupted
from media_transcribe.core.states import State

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нет ffmpeg")

S = State
URL = "https://www.youtube.com/watch?v=AbCdEfGhI_-"
LIMIT = 4.0  # предел куска, с; окно паузы — 1 с
FAST = RetryPolicy(base=0.001, cap=0.002)


def make_audio(dest: Path, parts: list[tuple[str, float]]) -> Path:
    """Звук из участков: ("tone", с) — синус 440 Гц, ("quiet", с) — тишина; mp3 64 кбит/с моно, как у службы."""
    args: list[str] = []
    for kind, seconds in parts:
        src = f"sine=f=440:d={seconds}" if kind == "tone" else f"anullsrc=r=44100:cl=mono:d={seconds}"
        args += ["-f", "lavfi", "-i", src]
    graph = "".join(f"[{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", *args, "-filter_complex", graph, *ffmpeg.AUDIO_ARGS, str(dest)],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return dest


# Паузы 3.2–3.8 и 6.8–7.4 попадают в окна перед пределами 4 и 7.5: резы посередине пауз, 3.5 и 7.1.
PAUSED = [("tone", 3.2), ("quiet", 0.6), ("tone", 3.0), ("quiet", 0.6), ("tone", 3.0)]


@pytest.fixture
def paused(tmp_path: Path) -> Path:
    return make_audio(tmp_path / "paused.mp3", PAUSED)


def test_silences_found(paused: Path) -> None:
    found = FfmpegAudio().silences(paused, QuietCtx())
    assert found.duration == pytest.approx(10.4, abs=0.1)
    assert len(found.spans) == 2
    for (s, e), (want_s, want_e) in zip(found.spans, [(3.2, 3.8), (6.8, 7.4)], strict=True):
        assert s == pytest.approx(want_s, abs=0.1) and e == pytest.approx(want_e, abs=0.1)


def test_three_pieces_cut_in_pauses(paused: Path, tmp_path: Path) -> None:
    found = FfmpegAudio().silences(paused, QuietCtx())
    bounds = chunks.plan(found.duration, found.spans, LIMIT)
    assert len(bounds) == 3
    for cut, (s, e) in zip([b[1] for b in bounds[:-1]], found.spans, strict=True):
        assert s < cut < e  # рез в паузе, а не посреди звука
    assert all(e - s <= LIMIT for s, e in bounds)
    # Куски без перекодирования; их длины сходятся с планом до кадра mp3
    for n, (s, e) in enumerate(bounds, start=1):
        dest = tmp_path / f"audio_{n}.mp3.part"
        FfmpegAudio().cut(paused, s, e, dest, QuietCtx())
        assert ffmpeg.duration(dest) == pytest.approx(e - s, abs=0.1)


def test_no_pause_cuts_at_limit(tmp_path: Path) -> None:
    tone = make_audio(tmp_path / "tone.mp3", [("tone", 10.0)])
    found = FfmpegAudio().silences(tone, QuietCtx())
    assert found.spans == ()
    assert chunks.plan(found.duration, found.spans, LIMIT)[:2] == [(0.0, 4.0), (4.0, 8.0)]


def test_trailing_silence_is_speech_end(tmp_path: Path) -> None:
    rec = make_audio(tmp_path / "tail.mp3", [("tone", 3.0), ("quiet", 4.0)])
    found = FfmpegAudio().silences(rec, QuietCtx())
    assert chunks.speech_end(found.spans, 0.0, found.duration) == pytest.approx(3.0, abs=0.1)


def test_parse_silence_without_end() -> None:
    err = "[silencedetect @ 0x1] silence_start: 1.5\n[silencedetect @ 0x1] silence_end: 2 | silence_duration: 0.5\n"
    assert audio_mod.parse_silences(err + "[silencedetect @ 0x1] silence_start: 8\n", 9.0) == ((1.5, 2.0), (8.0, 9.0))


def test_cut_cancelled(paused: Path, tmp_path: Path) -> None:
    with pytest.raises(StepInterrupted):  # пауза или отмена — не ошибка шага, попытка не пишется
        FfmpegAudio().cut(paused, 0.0, 3.5, tmp_path / "x.part", QuietCtx(cancelled=True))


# --- служба: куски от звука до корзины ---


class FileFetcher(FakeFetcher):
    """Скачивание — копия синтетического звука."""

    def __init__(self, f: Fakes, src: Path) -> None:
        super().__init__(f)
        self.src = src

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path:
        out = dest_dir / "media.mp3"
        shutil.copyfile(self.src, out)
        self.f.hit("fetch")
        return out


# Слова кусков от начала куска: два слова первого спикера; во втором куске ещё и второй спикер.
PIECE_WORDS: dict[str, list[tuple[str, float, float, str]]] = {
    "meeting-1": [("раз", 0.2, 0.6, "1"), ("два", 2.5, 3.0, "1")],
    "meeting-2": [("три", 0.5, 0.9, "1"), ("четыре", 2.8, 3.2, "2")],
    "meeting-3": [("пять", 0.5, 0.9, "1"), ("шесть", 2.6, 3.1, "1")],
}


def words_for(meeting_id: str) -> JSON:
    return {"engine": "krisp", "language": "ru", "speakers": {},
            "words": [{"w": w, "s": s, "e": e, "sp": sp} for w, s, e, sp in PIECE_WORDS[meeting_id]]}  # fmt: skip


class Env:
    def __init__(self, root: Path, src: Path, fakes: Fakes) -> None:
        self.paths = Paths(home=root / "home", out_root=root / "out")
        self.fakes = fakes
        self.store = SQLiteStore(self.paths.db)
        ports = replace(fakes.ports, fetcher=FileFetcher(fakes, src), audio=FfmpegAudio())
        self.service = Service(self.store, ports, self.paths, policy=FAST, krisp_chunk=LIMIT)
        self.events: list[tuple[str, JSON]] = []
        self.service.subscribe(lambda e, d: self.events.append((e, d)))

    def run(self) -> Any:
        job, _ = asyncio.run(self.service.add(URL, Options(frames="none", subs="off")))
        asyncio.run(self.service.drain())
        done = self.store.get(job.id)
        assert done is not None
        return done


def test_service_three_pieces_to_done(paused: Path, tmp_path: Path) -> None:
    env = Env(tmp_path, paused, Fakes(words_for=words_for))
    done = env.run()
    assert done.state is S.DONE, (done.error_code, done.error_message)
    date = done.created[:10]
    assert env.fakes.uploaded == [f"mt: youtube:AbCdEfGhI_- #{n}/3 ({date}, job {done.id})" for n in (1, 2, 3)]
    assert env.fakes.languages == ["ru"] * 3  # язык — один на задание; площадка языка не назвала — ru
    assert env.fakes.trashed == ["meeting-1", "meeting-2", "meeting-3"]  # корзина — для каждого куска
    # Уборке — длина каждого куска (сверка с длительностью встречи): резы около 3.5 и 7.1 с, запись ~10.6 с
    plan = json.loads((env.paths.job_dir(done.id) / "audio.json").read_text(encoding="utf-8"))
    assert env.fakes.trash_seconds == [pytest.approx(p["end"] - p["start"]) for p in plan["pieces"]]
    assert env.fakes.trash_seconds[0] == pytest.approx(3.5, abs=0.1)
    out = Path(done.result_dir)
    words = json.loads((out / "words.json").read_text(encoding="utf-8"))
    got = [(w["w"], w["sp"]) for w in words["words"]]
    assert got == [("раз", "1:1"), ("два", "1:1"), ("три", "2:1"), ("четыре", "2:2"), ("пять", "3:1"),
                   ("шесть", "3:1")]  # fmt: skip
    # Время сдвинуто на начало куска (резы около 3.5 и 7.1 с)
    starts = {w["w"]: w["s"] for w in words["words"]}
    assert starts["три"] == pytest.approx(3.5 + 0.5, abs=0.1)
    assert starts["шесть"] == pytest.approx(7.1 + 2.6, abs=0.1)
    assert words["speakers"]["2:2"] == "Спикер 2:2"
    md = (out / "transcript.md").read_text(encoding="utf-8")
    assert "**Спикер 2:2 |" in md and "**Спикер 3:1 |" in md
    q = json.loads((out / "quality.json").read_text(encoding="utf-8"))
    assert [p["n"] for p in q["pieces"]] == [1, 2, 3]
    d = env.paths.job_dir(done.id)
    assert not list(d.glob("audio*.mp3")) and not list(d.glob("media.*"))
    # Ждали каждую встречу; ход загрузки — по кускам: доля шага растёт на треть с каждым куском
    assert env.fakes.calls["wait"] == 3
    upload = [
        (e[1]["step_progress"], e[1]["step_label"])
        for e in env.events
        if e[0] == "job.updated" and e[1]["state"] == "uploading" and e[1]["step_progress"] is not None
    ]
    assert [round(f, 3) for f, _ in upload] == [0.333, 0.667, 1.0]
    assert [label for _, label in upload][-1] == "Загружаю в Krisp: кусок 3 из 3"


def test_retry_after_failure_on_second_piece_keeps_first(paused: Path, tmp_path: Path) -> None:
    fakes = Fakes(words_for=words_for)
    fakes.fail["upload"] = [None, MTError(E.NETWORK, "обрыв на втором куске")]
    fakes.fail["words"] = [None, MTError(E.NETWORK, "обрыв на словах второго куска")]
    fakes.fail["trash"] = [None, MTError(E.NETWORK, "обрыв на корзине второго куска")]
    env = Env(tmp_path, paused, fakes)
    done = env.run()
    assert done.state is S.DONE
    names = env.fakes.uploaded
    assert len(names) == 3 and len(set(names)) == 3  # каждый кусок загружен один раз
    assert env.fakes.calls["upload"] == 4  # 1-й, сбой на 2-м, затем только 2-й и 3-й
    assert env.fakes.calls["words"] == 4  # слова 1-го куска при повторе — из words_1.json
    assert env.fakes.trashed == ["meeting-1", "meeting-2", "meeting-3"]  # 1-я встреча в корзину не дважды


def test_retry_after_dead_on_cleaning_trashes_rest(paused: Path, tmp_path: Path) -> None:
    """Уборка второго куска отказала (NOT_ALLOWED — например, встреча не прошла сверку): задание dead, первая
    встреча уже в корзине. После retry убираются только оставшиеся — первая второй раз не трогается."""
    fakes = Fakes(words_for=words_for)
    fakes.fail["trash"] = [None, MTError(E.NOT_ALLOWED, "встреча meeting-2: длительность не совпала")]
    env = Env(tmp_path, paused, fakes)
    dead = env.run()
    assert (dead.state, dead.step, dead.error_code) == (S.DEAD, S.CLEANING, E.NOT_ALLOWED)
    assert "длительность не совпала" in (dead.error_message or "")
    assert env.fakes.trashed == ["meeting-1"]  # второй вызов отказал — в корзину не ушла
    env.service.retry(dead.id)
    asyncio.run(env.service.drain())
    done = env.store.get(dead.id)
    assert done is not None and done.state is S.DONE
    assert env.fakes.trashed == ["meeting-1", "meeting-2", "meeting-3"]  # первая — не второй раз
    assert env.fakes.calls["trash"] == 4


def test_short_record_one_piece_without_extra_files(tmp_path: Path) -> None:
    src = make_audio(tmp_path / "short.mp3", [("tone", 3.0)])
    env = Env(tmp_path, src, Fakes())
    job, _ = asyncio.run(env.service.add(URL, Options(frames="none", subs="off")))
    asyncio.run(env.service.drain(5))  # до загрузки: сведения, скачивание, звук
    d = env.paths.job_dir(job.id)
    assert not list(d.glob("audio_*")) and env.fakes.calls["cut"] == 0
    plan = json.loads((d / "audio.json").read_text(encoding="utf-8"))
    assert [p["file"] for p in plan["pieces"]] == ["audio.mp3"]
    asyncio.run(env.service.drain())
    done = env.store.get(job.id)
    assert done is not None and done.state is S.DONE
    assert env.fakes.uploaded == [f"mt: youtube:AbCdEfGhI_- ({done.created[:10]}, job {done.id})"]  # без «#n/N»


def test_silent_piece_not_uploaded(tmp_path: Path) -> None:
    """Тишина до конца записи после реза: кусок без речи в Krisp не уходит, проверка качества его пропускает."""
    src = make_audio(tmp_path / "tail.mp3", [("tone", 3.2), ("quiet", 0.6), ("tone", 2.9), ("quiet", 4.0)])
    env = Env(tmp_path, src, Fakes(words_for=words_for))
    done = env.run()
    assert done.state is S.DONE, (done.error_code, done.error_message)
    assert [n.split(" #")[1][:3] for n in env.fakes.uploaded] == ["1/3", "2/3"]
    assert env.fakes.trashed == ["meeting-1", "meeting-2"]


def test_service_trailing_silence_passes_quality(tmp_path: Path) -> None:
    """3 с речи и 30 с тишины: слова до 2.7 с. По концу звука — пропуск 30 с (dead), по концу речи — ок."""
    src = make_audio(tmp_path / "tail.mp3", [("tone", 3.0), ("quiet", 30.0)])
    # 12 слов за 3 с речи — 240 в минуту (слова в минуту считаются по концу речи, core/quality.py)
    words = [{"w": f"слово{i}", "s": i * 0.24, "e": i * 0.24 + 0.1, "sp": "1"} for i in range(12)]
    env = Env(tmp_path, src, Fakes(words={"engine": "krisp", "language": "ru", "speakers": {}, "words": words}))
    env.service = Service(env.store, env.service.ports, env.paths, policy=FAST)  # предел — настоящий, 2 ч
    done = env.run()
    assert done.state is S.DONE, (done.error_code, done.error_message)
    q = json.loads((Path(done.result_dir) / "quality.json").read_text(encoding="utf-8"))
    assert q["speech_end_seconds"] == pytest.approx(3.0, abs=0.1)
    assert q["audio_seconds"] == pytest.approx(33.0, abs=0.1)
