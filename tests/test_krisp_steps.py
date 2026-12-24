"""Krisp для службы: журнал загрузок, своя встреча, корзина, мост, перевод ошибок (adapters/krisp_steps.py и др.).

Сети нет: официальный API — подделка `FakeApi` (ответы по методу и пути), мост — подделка транспорта
`FakeBridge` или настоящий unix-сокет с синтетическим хостом. Встречи и имена вымышленные.
"""

import json
import shutil
import socket
import tempfile
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from media_transcribe.adapters import bridge as bridge_mod
from media_transcribe.adapters import krisp_api, krisp_steps
from media_transcribe.adapters.bridge import Bridge
from media_transcribe.adapters.errors import to_mt
from media_transcribe.adapters.ffmpeg import ProbeError
from media_transcribe.adapters.krisp_steps import ImportJournal, KrispCleaner, KrispOps, KrispTranscriber
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MediaError, MTError, StepInterrupted

ROOT = Path(__file__).resolve().parent.parent
NAME = "mt: youtube:AbCdEfGhI_- (2026-12-04)"
MID = "0123456789abcdef0123456789abcdef"
FOREIGN = "fedcba9876543210fedcba9876543210"
SECONDS = 7190.5  # длина куска звука, которую служба передаёт уборке
RENAMED = "Синтетик <> Пример"  # так Krisp сам называет встречу после расшифровки (ИИ-заголовок)

type JSON = dict[str, Any]


class Ctx:
    def __init__(self, cancel_after: int | None = None) -> None:
        self.progress_calls: list[tuple[float | None, str | None]] = []
        self.checks = 0
        self.cancel_after = cancel_after

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        self.progress_calls.append((fraction, label))

    def cancelled(self) -> bool:
        self.checks += 1
        return self.cancel_after is not None and self.checks > self.cancel_after


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s


class FakeApi:
    """Официальный API: обработчик на (метод, путь без параметров); журнал вызовов."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, JSON | None]] = []
        self.statuses: list[JSON] = []
        self.meetings: list[JSON] = []
        self.transcripts: list[JSON | BaseException] = []
        self.fail_import: BaseException | None = None

    def __call__(self, method: str, path: str, body: JSON | None) -> JSON:
        self.calls.append((method, path, body))
        base = path.split("?", 1)[0]
        if method == "POST" and base == "/import":
            if self.fail_import is not None:
                raise self.fail_import
            return {"import_id": "imp-1", "url": "https://s3.example/put", "expires_at": "x"}
        if method == "GET" and base.startswith("/import/") and base.endswith("/status"):
            return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if method == "GET" and base == "/meetings":
            return {"meetings": self.meetings, "next_cursor": None, "total": len(self.meetings)}
        if method == "GET" and base.startswith("/meetings/"):
            item = self.transcripts.pop(0) if len(self.transcripts) > 1 else self.transcripts[0]
            if isinstance(item, BaseException):
                raise item
            return item
        raise AssertionError(f"нежданный вызов {method} {path}")

    def paths(self) -> list[str]:
        return [f"{m} {p.split('?', 1)[0]}" for m, p, _ in self.calls]


class FakeBridge:
    def __init__(self, answers: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, JSON]] = []
        self.answers: dict[str, Any] = answers or {}

    def __call__(self, op: str, args: JSON, timeout: float) -> object:
        self.calls.append((op, args))
        ans = self.answers.get(op)
        if isinstance(ans, BaseException):
            raise ans
        if callable(ans):
            return ans(args)
        return ans


def tree(
    mid: str = MID,
    *,
    name: str = RENAMED,
    source: str | None = "upload",
    app: str | None = "Manual Import",
    duration: object = SECONDS,
) -> JSON:
    """Ответ `krisp.tree` (вымышленная встреча): по умолчанию — ручная загрузка длиной SECONDS (в секундах),
    которую Krisp уже переименовал."""
    return {
        "id": mid,
        "name": name,
        "status": "ready",
        "duration": duration,
        "meeting_source": source,
        "app_name": app,
        "deleted_at": None,
        "hard_delete_at": None,
        "transcripts": [
            {"id": "t", "status": "uploaded", "language": "ru", "updated_at": "2026-12-04",
             "speech_data": [{"speakerIndex": 1, "speech": {"start": 0, "end": 2, "text": "раз два",
                                                            "wordStartTime": [0, 1]}}]},
        ],
        "speakers": None,
    }  # fmt: skip


@pytest.fixture
def audio(tmp_path: Path) -> Path:
    p = tmp_path / "audio.mp3"
    p.write_bytes(b"synthetic audio")
    return p


class Kit:
    def __init__(self, tmp: Path) -> None:
        self.journal = ImportJournal(tmp / "krisp-imports.jsonl")
        self.api = FakeApi()
        self.fb = FakeBridge()
        self.bridge = Bridge(self.fb)
        self.clock = Clock()
        self.puts: list[tuple[str, int]] = []
        self.put_cancelled: list[Callable[[], bool]] = []
        self.tr = KrispTranscriber(
            self.journal, self.bridge, api=self.api, put=self.put, sleep=self.clock.sleep, clock=self.clock.now
        )
        self.cleaner = KrispCleaner(self.journal, self.bridge)

    def put(
        self, url: str, path: Path, size: int, report: Callable[[int], None], cancelled: Callable[[], bool]
    ) -> None:
        # журнал уже знает import_id: падение посреди PUT не потеряет встречу
        assert [e["event"] for e in self.journal.entries()][-2:] == ["intent", "import"]
        self.puts.append((url, size))
        self.put_cancelled.append(cancelled)
        report(size)

    def events(self) -> list[str]:
        return [str(e["event"]) for e in self.journal.entries()]


@pytest.fixture
def kit(tmp_path: Path) -> Kit:
    return Kit(tmp_path)


# --- загрузка: журнал намерений, ожидание, восстановление ---


def test_upload_journal_intent_before_import(kit: Kit, audio: Path) -> None:
    kit.api.statuses = [{"status": "processing"}, {"status": "processing"}, {"status": "ready", "meeting_id": MID}]
    ctx = Ctx()
    assert kit.tr.upload(audio, NAME, "en", ctx) == MID
    assert kit.events() == ["intent", "import", "ready"]
    first = next(kit.journal.entries())
    assert first["name"] == NAME and first["size"] == audio.stat().st_size and first["language"] == "en"
    # язык — от службы (задание), а не зашитый ru: английский ролик иначе приходит русским переводом
    assert kit.api.calls[0] == ("POST", "/import", {"title": NAME, "language": "en", "size": audio.stat().st_size})
    assert kit.puts == [("https://s3.example/put", audio.stat().st_size)]
    assert (1.0, None) in ctx.progress_calls
    # Опрос с нарастающим шагом 30 → 60 с, а не каждую секунду
    assert sum(kit.clock.slept) == 30 + 60
    assert kit.journal.own() == {MID: NAME}


def test_upload_again_returns_journal_meeting(kit: Kit, audio: Path) -> None:
    kit.api.statuses = [{"status": "ready", "meeting_id": MID}]
    kit.tr.upload(audio, NAME, "ru", Ctx())
    kit.api.calls.clear()
    assert kit.tr.upload(audio, NAME, "ru", Ctx()) == MID
    assert kit.api.calls == []  # повтор шага — без второй загрузки


def test_crash_after_intent_finds_meeting_by_name(kit: Kit, audio: Path) -> None:
    """Сбой между записью намерения и ответом POST /import: встреча могла создаться — ищем по имени."""
    kit.api.fail_import = krisp_api.KrispError("сеть", network=True)
    with pytest.raises(MTError) as e:
        kit.tr.upload(audio, NAME, "ru", Ctx())
    assert e.value.code == E.NETWORK
    assert kit.events() == ["intent"]
    kit.api.fail_import = None
    kit.api.meetings = [{"id": FOREIGN, "title": NAME + " (копия)"}, {"id": MID, "title": NAME}]
    kit.api.calls.clear()
    assert kit.tr.upload(audio, NAME, "ru", Ctx()) == MID
    assert kit.api.paths() == ["GET /meetings"]  # новой загрузки нет
    query = kit.api.calls[0][1]
    assert "ownership=mine" in query
    assert kit.events() == ["intent", "ready"]
    assert kit.journal.own() == {MID: NAME}


def test_crash_after_intent_not_found_uploads_again(kit: Kit, audio: Path) -> None:
    kit.journal.append({"event": "intent", "name": NAME, "size": 1})
    kit.api.meetings = []
    kit.api.statuses = [{"status": "ready", "meeting_id": MID}]
    assert kit.tr.upload(audio, NAME, "ru", Ctx()) == MID
    assert kit.api.paths()[:2] == ["GET /meetings", "POST /import"]


def test_crash_after_import_resumes_waiting(kit: Kit, audio: Path) -> None:
    kit.journal.append({"event": "intent", "name": NAME, "size": 1})
    kit.journal.append({"event": "import", "name": NAME, "import_id": "imp-0"})
    kit.api.statuses = [{"status": "processing"}, {"status": "ready", "meeting_id": MID}]
    assert kit.tr.upload(audio, NAME, "ru", Ctx()) == MID
    assert "POST /import" not in kit.api.paths()


def test_abandoned_import_uploads_again(kit: Kit, audio: Path) -> None:
    kit.journal.append({"event": "intent", "name": NAME, "size": 1})
    kit.journal.append({"event": "import", "name": NAME, "import_id": "imp-0"})
    kit.api.statuses = [{"status": "uploading"}, {"status": "ready", "meeting_id": MID}]
    assert kit.tr.upload(audio, NAME, "ru", Ctx()) == MID
    assert kit.events() == ["intent", "import", "abandoned", "intent", "import", "ready"]


def test_pieces_journal_each_name_and_retry_skips_ready(kit: Kit, audio: Path) -> None:
    """Куски записи — встречи `mt: <ключ> #n/N (<дата>)`: журнал на каждое имя. Сбой на втором куске, повтор:
    первый берётся из журнала без запросов к Krisp; обе встречи — свои (слова и корзина пускают)."""
    first, second = (f"mt: youtube:AbCdEfGhI_- #{n}/2 (2026-12-04)" for n in (1, 2))
    kit.api.statuses = [{"status": "ready", "meeting_id": MID}]
    assert kit.tr.upload(audio, first, "ru", Ctx()) == MID
    kit.api.fail_import = krisp_api.KrispError("POST /import: сеть", status=None)
    with pytest.raises(MTError):
        kit.tr.upload(audio, second, "ru", Ctx())
    kit.api.fail_import = None
    kit.api.calls.clear()
    assert kit.tr.upload(audio, first, "ru", Ctx()) == MID
    assert kit.api.calls == []  # повтор: первый кусок не загружается заново
    kit.api.meetings = []
    kit.api.statuses = [{"status": "ready", "meeting_id": FOREIGN}]
    assert kit.tr.upload(audio, second, "ru", Ctx()) == FOREIGN
    assert kit.journal.own() == {MID: first, FOREIGN: second}
    kit.fb.answers["krisp.trash"] = {"trashed": True}

    def by_id(a: JSON) -> JSON:
        return tree(str(a["id"]), name=first if a["id"] == MID else second)

    kit.fb.answers["krisp.tree"] = by_id
    kit.cleaner.trash(MID, SECONDS, Ctx())
    kit.cleaner.trash(FOREIGN, SECONDS, Ctx())
    assert [c for c in kit.fb.calls if c[0] == "krisp.trash"] == [
        ("krisp.trash", {"id": MID, "name": first}),
        ("krisp.trash", {"id": FOREIGN, "name": second}),
    ]


def test_403_on_import_is_no_space(kit: Kit, audio: Path) -> None:
    kit.api.fail_import = krisp_api.KrispError("POST /import: 403 storage", status=403)
    with pytest.raises(MTError) as e:
        kit.tr.upload(audio, NAME, "ru", Ctx())
    assert e.value.code == E.KRISP_NO_SPACE


@pytest.mark.parametrize(
    "answer",
    [{"url": "https://x"}, {"import_id": "i"}, {"import_id": 5, "url": "https://x"}],
)
def test_import_answer_shape(kit: Kit, audio: Path, answer: JSON) -> None:
    kit.api.fail_import = None
    real = kit.api.__call__

    def api(method: str, path: str, body: JSON | None) -> JSON:
        return answer if path == "/import" else real(method, path, body)

    kit.tr.api = api
    with pytest.raises(MTError) as e:
        kit.tr.upload(audio, NAME, "ru", Ctx())
    assert e.value.code == E.SHAPE


@pytest.mark.parametrize(
    "status",
    [{"status": "новый"}, {"status": "ready", "meeting_id": "не-id"}],
)
def test_import_status_shape(kit: Kit, audio: Path, status: JSON) -> None:
    kit.api.statuses = [status]
    with pytest.raises(MTError) as e:
        kit.tr.upload(audio, NAME, "ru", Ctx())
    assert e.value.code == E.SHAPE


def test_import_failed(kit: Kit, audio: Path) -> None:
    kit.api.statuses = [{"status": "failed", "error": "bad file"}]
    with pytest.raises(MTError):
        kit.tr.upload(audio, NAME, "ru", Ctx())
    assert kit.events()[-1] == "failed"
    assert kit.journal.state(NAME).phase == "none"  # следующая попытка — новая загрузка


def test_upload_refuses_foreign_name(kit: Kit, audio: Path) -> None:
    with pytest.raises(MTError) as e:
        kit.tr.upload(audio, "Созвон с банком", "ru", Ctx())
    assert e.value.code == E.BAD_REQUEST
    assert kit.api.calls == []


def test_wait_backoff_and_cancel(kit: Kit) -> None:
    kit.api.transcripts = [krisp_api.Processing("409", status=409), {"transcript": {"segments": []}},
                           {"transcript": {"segments": [{"text": "раз"}]}}]  # fmt: skip
    kit.tr.wait(MID, Ctx())
    assert sum(kit.clock.slept) == 30 + 60
    assert max(kit.clock.slept) <= 1.0  # спит кусками и проверяет отмену
    kit.api.transcripts = [{"transcript": None}]
    with pytest.raises(StepInterrupted):  # пауза или отмена — не ошибка шага: попытка не пишется
        kit.tr.wait(MID, Ctx(cancel_after=3))


def test_put_stops_reading_file_when_job_paused(tmp_path: Path) -> None:
    """PUT в Krisp: задание поставили на паузу посреди загрузки — следующий кусок файла не читается,
    `StepInterrupted` (а не ожидание конца гигабайта и не ошибка сети)."""
    f = tmp_path / "audio.mp3"
    f.write_bytes(b"x" * 10)
    flag = {"stop": False}
    seen: list[int] = []
    with f.open("rb") as fh:
        reader = krisp_steps._Reader(fh, seen.append, lambda: flag["stop"])  # pyright: ignore[reportPrivateUsage]
        assert reader.read(4) == b"xxxx"
        flag["stop"] = True
        with pytest.raises(StepInterrupted):
            reader.read(4)
    assert seen == [4]


def test_upload_gives_put_the_job_cancel_flag(kit: Kit, audio: Path) -> None:
    """Загрузка в Krisp спрашивает об отмене само задание: PUT получает `ctx.cancelled`, а не вечное «нет»."""
    kit.api.statuses = [{"status": "ready", "meeting_id": MID}]
    ctx = Ctx(cancel_after=10**6)
    kit.tr.upload(audio, NAME, "en", ctx)
    [cancelled] = kit.put_cancelled
    assert cancelled() is False
    ctx.cancel_after = 0  # задание поставили на паузу посреди загрузки
    assert cancelled() is True


def test_put_file_passes_interruption_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`put_file` не превращает прерывание в ошибку сети: urlopen читает тело — `StepInterrupted` выходит как есть."""
    f = tmp_path / "audio.mp3"
    f.write_bytes(b"synthetic")

    def urlopen(req: Any, **_kw: object) -> object:
        req.data.read(1 << 20)
        raise AssertionError("тело прочитано при отменённом задании")

    monkeypatch.setattr(krisp_steps.urllib.request, "urlopen", urlopen)
    with pytest.raises(StepInterrupted):
        krisp_steps.put_file("https://s3.example/put", f, 9, lambda n: None, lambda: True)


def test_wait_shape(kit: Kit) -> None:
    kit.api.transcripts = [{"transcript": {"segments": "раз"}}]
    with pytest.raises(MTError) as e:
        kit.tr.wait(MID, Ctx())
    assert e.value.code == E.SHAPE


# --- своя встреча: слова и корзина ---


def own(kit: Kit, mid: str = MID, name: str = NAME) -> None:
    kit.journal.append({"event": "intent", "name": name, "size": 1})
    kit.journal.append({"event": "import", "name": name, "import_id": "i"})
    kit.journal.append({"event": "ready", "name": name, "import_id": "i", "meeting_id": mid})


def test_words_via_bridge_for_own_meeting(kit: Kit) -> None:
    own(kit)
    kit.fb.answers["krisp.tree"] = tree()
    w = kit.tr.words(MID, Ctx())
    assert [x["w"] for x in w["words"]] == ["раз", "два"]
    assert kit.fb.calls == [("krisp.tree", {"id": MID})]
    # что Krisp показал о встрече — в журнал: имя журнала, имя Krisp сейчас, источник и длительность
    seen = list(kit.journal.entries())[-1]
    keys = ("event", "name", "meeting_id", "krisp_name", "meeting_source", "app_name", "duration")
    assert {k: seen[k] for k in keys} == {
        "event": "seen", "name": NAME, "meeting_id": MID, "krisp_name": RENAMED, "meeting_source": "upload",
        "app_name": "Manual Import", "duration": SECONDS}  # fmt: skip
    assert kit.journal.own() == {MID: NAME}  # событие seen своей встречи не создаёт


def test_foreign_meeting_never_reaches_bridge(kit: Kit) -> None:
    """Личная встреча владельца (не из журнала) — NOT_ALLOWED, мост не зовётся ни для слов, ни для корзины."""
    own(kit)
    for mid in (FOREIGN, "x"):
        with pytest.raises(MTError) as e:
            kit.tr.words(mid, Ctx())
        assert e.value.code == E.NOT_ALLOWED
        with pytest.raises(MTError) as e:
            kit.cleaner.trash(mid, SECONDS, Ctx())
        assert e.value.code == E.NOT_ALLOWED
    assert kit.fb.calls == []


@pytest.mark.parametrize(
    "entries",
    [
        # ready без intent (строку дописали руками или другой инструмент)
        [{"event": "ready", "name": NAME, "meeting_id": MID}],
        # имя не службы
        [{"event": "intent", "name": "Созвон", "size": 1}, {"event": "ready", "name": "Созвон", "meeting_id": MID}],
        # intent другого имени
        [{"event": "intent", "name": NAME + "x", "size": 1}, {"event": "ready", "name": NAME, "meeting_id": MID}],
        # только упоминание в других событиях
        [{"event": "intent", "name": NAME, "size": 1}, {"event": "trashed", "name": NAME, "meeting_id": MID}],
    ],
)
def test_own_needs_intent_and_ready_with_service_name(kit: Kit, entries: list[JSON]) -> None:
    for e in entries:
        kit.journal.append(e)
    assert kit.journal.own() == {}
    with pytest.raises(MTError) as err:
        kit.cleaner.trash(MID, SECONDS, Ctx())
    assert err.value.code == E.NOT_ALLOWED
    assert kit.fb.calls == []


def test_trash_own_meeting_once(kit: Kit) -> None:
    own(kit)
    kit.fb.answers["krisp.tree"] = tree(name=NAME)
    kit.fb.answers["krisp.trash"] = {"trashed": True, "already": False, "hard_delete_at": "2027-01-03"}
    kit.cleaner.trash(MID, SECONDS, Ctx())
    kit.cleaner.trash(MID, SECONDS, Ctx())  # повтор шага — мост второй раз не зовётся
    assert kit.fb.calls == [("krisp.tree", {"id": MID}), ("krisp.trash", {"id": MID, "name": NAME})]
    assert kit.events()[-1] == "trashed"


def test_trash_renamed_meeting_passes_current_name(kit: Kit) -> None:
    """Живая проба 05.12.2026: Krisp сам переименовал кусок после расшифровки, мост сверяет текущее имя. id — из
    своего журнала, мосту — имя, которое у встречи сейчас; в журнале остаётся имя загрузки."""
    own(kit)
    kit.fb.answers["krisp.tree"] = tree()
    kit.fb.answers["krisp.trash"] = {"trashed": True, "already": False, "hard_delete_at": "2027-01-04"}
    kit.cleaner.trash(MID, SECONDS, Ctx())
    assert kit.fb.calls == [("krisp.tree", {"id": MID}), ("krisp.trash", {"id": MID, "name": RENAMED})]
    last = list(kit.journal.entries())[-1]
    assert (last["event"], last["name"], last["krisp_name"], last["unit"]) == ("trashed", NAME, RENAMED, "s")
    assert kit.journal.trashed() == {MID}


@pytest.mark.parametrize(
    ("krisp_duration", "unit"),
    [
        (SECONDS, "s"),
        (round(SECONDS), "s"),  # целые секунды
        (SECONDS * 1000, "ms"),  # единицы duration не разведаны: миллисекунды тоже
        (SECONDS + 200, "s"),  # в допуске 3 % (215 с у двух часов)
        (SECONDS * 1000 - 200_000, "ms"),
    ],
)
def test_trash_duration_in_seconds_or_ms(kit: Kit, krisp_duration: float, unit: str) -> None:
    own(kit)
    kit.fb.answers["krisp.tree"] = tree(duration=krisp_duration)
    kit.fb.answers["krisp.trash"] = {"trashed": True}
    kit.cleaner.trash(MID, SECONDS, Ctx())
    assert list(kit.journal.entries())[-1]["unit"] == unit


@pytest.mark.parametrize(
    ("answer", "seconds", "why"),
    [
        (tree(source="app"), SECONDS, "не ручная загрузка"),  # запись созвона
        (tree(app="Zoom"), SECONDS, "не ручная загрузка"),
        (tree(source=None, app=None), SECONDS, "не ручная загрузка"),
        (tree(duration=SECONDS + 300), SECONDS, "не совпала"),  # вне 3 %
        (tree(duration=SECONDS / 2), SECONDS, "не совпала"),  # чужой кусок того же ролика
        (tree(duration=SECONDS * 1000 + 300_000), SECONDS, "не совпала"),
        (tree(duration=60.0), 60.0 * 1000, "не совпала"),  # секунды против мс не путаются
        (tree(duration=None), SECONDS, "длительность"),
        (tree(duration="7190"), SECONDS, "длительность"),
        (tree(duration=True), SECONDS, "длительность"),
        (tree(), None, "длина куска неизвестна"),
        (tree(), 0.0, "длина куска неизвестна"),
        (tree(name=""), SECONDS, "нет имени"),
    ],
)
def test_trash_refuses_not_manual_or_other_duration(kit: Kit, answer: JSON, seconds: float | None, why: str) -> None:
    """Перед корзиной — свежий krisp.tree: не ручная загрузка или длительность не та — NOT_ALLOWED (задание dead),
    мост krisp.trash не зовётся, встреча остаётся в Krisp."""
    own(kit)
    kit.fb.answers["krisp.tree"] = answer
    kit.fb.answers["krisp.trash"] = {"trashed": True}
    with pytest.raises(MTError) as e:
        kit.cleaner.trash(MID, seconds, Ctx())
    assert e.value.code == E.NOT_ALLOWED and why in e.value.message
    assert [op for op, _ in kit.fb.calls] == ["krisp.tree"]
    assert kit.journal.trashed() == set()


def test_trash_tree_of_other_meeting_is_shape(kit: Kit) -> None:
    own(kit)
    kit.fb.answers["krisp.tree"] = tree(FOREIGN)
    with pytest.raises(MTError) as e:
        kit.cleaner.trash(MID, SECONDS, Ctx())
    assert e.value.code == E.SHAPE
    assert [op for op, _ in kit.fb.calls] == ["krisp.tree"]


def test_trash_gone_is_ok(kit: Kit) -> None:
    own(kit)
    kit.fb.answers["krisp.tree"] = tree()
    kit.fb.answers["krisp.trash"] = {"gone": True}
    kit.cleaner.trash(MID, SECONDS, Ctx())
    assert kit.journal.trashed() == {MID}


def test_trash_meeting_missing_in_tree_is_gone(kit: Kit) -> None:
    """Встречи уже нет (krisp.tree — NOT_FOUND моста → UNAVAILABLE): отметка trashed с gone, корзина не зовётся."""
    own(kit)
    kit.fb.answers["krisp.tree"] = MTError(E.UNAVAILABLE, "мост krisp.tree: встречи нет")
    kit.cleaner.trash(MID, SECONDS, Ctx())
    assert [op for op, _ in kit.fb.calls] == ["krisp.tree"]
    assert kit.journal.trashed() == {MID}
    assert list(kit.journal.entries())[-1]["gone"] is True


def test_trash_tree_other_errors_pass_through(kit: Kit) -> None:
    own(kit)
    kit.fb.answers["krisp.tree"] = MTError(E.NETWORK, "мост: обрыв")
    with pytest.raises(MTError) as e:
        kit.cleaner.trash(MID, SECONDS, Ctx())
    assert e.value.code == E.NETWORK
    assert kit.journal.trashed() == set()


def test_trash_refused_by_bridge_is_not_allowed(kit: Kit) -> None:
    own(kit)
    kit.fb.answers["krisp.tree"] = tree()
    kit.fb.answers["krisp.trash"] = MTError(E.NOT_ALLOWED, "мост krisp.trash: REFUSED")
    with pytest.raises(MTError) as e:
        kit.cleaner.trash(MID, SECONDS, Ctx())
    assert e.value.code == E.NOT_ALLOWED
    assert kit.journal.trashed() == set()


def test_trash_answer_shape(kit: Kit) -> None:
    own(kit)
    kit.fb.answers["krisp.tree"] = tree()
    kit.fb.answers["krisp.trash"] = {"ok": 1}
    with pytest.raises(MTError) as e:
        kit.cleaner.trash(MID, SECONDS, Ctx())
    assert e.value.code == E.SHAPE


def test_journal_skips_torn_line(kit: Kit) -> None:
    own(kit)
    with kit.journal.path.open("a", encoding="utf-8") as f:
        f.write('{"event": "ready", "name": "mt: обры')
    assert kit.journal.own() == {MID: NAME}


def test_no_delete_forever_in_service_code() -> None:
    """Только корзина: «навсегда» и очистку корзины код службы и мост-клиент не вызывают никогда."""
    for rel in ("adapters/krisp_steps.py", "adapters/bridge.py", "adapters/krisp_api.py", "app/service.py"):
        src = (ROOT / "src" / "media_transcribe" / rel).read_text(encoding="utf-8")
        code = src.split('"""', 2)[2] if src.lstrip().startswith(('"""', "#")) and '"""' in src else src
        low = code.lower()
        for bad in ("forever", "trash/empty", "empty_trash", "emptytrash", "empty trash", "hard_delete("):
            assert bad not in low, (rel, bad)


# --- проба и место ---


def test_probe_ok_and_shape(kit: Kit) -> None:
    ops = KrispOps(kit.bridge)
    kit.fb.answers["krisp.tree"] = tree()
    assert ops.probe(MID) == {"ok": True, "words": 2}
    kit.fb.answers["krisp.tree"] = {**tree(), "transcripts": "?"}
    with pytest.raises(MTError) as e:
        ops.probe(MID)
    assert e.value.code == E.SHAPE


def test_space_pages(kit: Kit) -> None:
    pages = {1: [{"id": "a", "storage_size": 10}, {"id": "b", "storage_size": 20}], 2: [{"id": "c", "storage_size": 5}]}

    def page(a: JSON) -> JSON:
        return {"rows": pages.get(int(a["page"]), [])}

    kit.fb.answers["krisp.list"] = page
    ops = KrispOps(kit.bridge, list_limit=2)
    assert ops.space(100) == {"used_bytes": 35, "meetings": 3, "limit_bytes": 100}
    kit.fb.answers["krisp.list"] = {"items": []}
    with pytest.raises(MTError) as e:
        ops.space(100)
    assert e.value.code == E.SHAPE


# --- перевод ошибок ---


@pytest.mark.parametrize(
    ("exc", "import_call", "code"),
    [
        (krisp_api.KrispError("нет ключа в Связке"), False, E.NOT_LOGGED_IN),
        (krisp_api.KrispError("сеть", network=True), False, E.NETWORK),
        (krisp_api.KrispError("403", status=403), True, E.KRISP_NO_SPACE),
        (krisp_api.KrispError("403", status=403), False, E.NOT_LOGGED_IN),
        (krisp_api.KrispError("429", status=429), False, E.NETWORK),
        (krisp_api.KrispError("404", status=404), False, E.UNAVAILABLE),
        (ProbeError("нет звука"), False, E.UNAVAILABLE),
        (MediaError("ERROR: Sign in to confirm you're not a bot"), False, E.NOT_LOGGED_IN),
        (MediaError("ERROR: Video unavailable"), False, E.UNAVAILABLE),
        (MediaError("обрыв"), False, E.NETWORK),
        (OSError(28, "No space left on device"), False, E.DISK_FULL),
        (ValueError("баг"), False, E.INTERNAL),
        (krisp_api.NotConfigured("нет ключа"), False, E.KRISP_NOT_CONFIGURED),
    ],
)
def test_to_mt(exc: BaseException, import_call: bool, code: str) -> None:
    assert to_mt(exc, import_call=import_call).code == code


# --- мост по настоящему unix-сокету ---


@pytest.fixture
def sock_dir() -> Iterator[Path]:
    d = Path(tempfile.mkdtemp(prefix="mtb-"))  # tmp_path на macOS длиннее предела пути сокета
    yield d
    shutil.rmtree(d, ignore_errors=True)


def serve_once(path: Path, reply: Callable[[JSON], bytes]) -> tuple[threading.Thread, list[JSON]]:
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(1)
    got: list[JSON] = []

    def run() -> None:
        conn, _ = srv.accept()
        with conn:
            buf = b""
            while b"\n" not in buf:
                buf += conn.recv(4096)
            req = json.loads(buf.split(b"\n", 1)[0])
            got.append(req)
            conn.sendall(reply(req))
        srv.close()

    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th, got


def test_socket_ok_and_codes(sock_dir: Path) -> None:
    path = sock_dir / "chrome.sock"
    th, got = serve_once(path, lambda r: (json.dumps({"id": r["id"], "ok": True, "result": {"x": 1}}) + "\n").encode())
    assert bridge_mod.socket_call("krisp.tree", {"id": MID}, 5, sock_path=path) == {"x": 1}
    th.join(5)
    assert got[0]["op"] == "krisp.tree" and got[0]["args"] == {"id": MID} and got[0]["timeoutMs"] == 5000
    path.unlink()
    for code, want in (("NOT_LOGGED_IN", E.NOT_LOGGED_IN), ("SHAPE", E.SHAPE), ("REFUSED", E.NOT_ALLOWED)):
        th, _ = serve_once(
            path, lambda r, c=code: (json.dumps({"id": 1, "ok": False, "error": "x", "code": c}) + "\n").encode()
        )
        with pytest.raises(MTError) as e:
            bridge_mod.socket_call("krisp.trash", {}, 5, sock_path=path)
        assert e.value.code == want
        th.join(5)
        path.unlink()


def test_socket_garbage_is_shape_and_silence_is_network(sock_dir: Path) -> None:
    path = sock_dir / "chrome.sock"
    th, _ = serve_once(path, lambda r: b"not json\n")
    with pytest.raises(MTError) as e:
        bridge_mod.socket_call("krisp.tree", {}, 5, sock_path=path)
    assert e.value.code == E.SHAPE
    th.join(5)
    path.unlink()
    th, _ = serve_once(path, lambda r: b"")
    with pytest.raises(MTError) as e:
        bridge_mod.socket_call("krisp.tree", {}, 5, sock_path=path)
    assert e.value.code == E.NETWORK
    th.join(5)


def test_no_bridge(sock_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DIR", str(sock_dir))
    monkeypatch.delenv("BRIDGE_BROWSER", raising=False)
    with pytest.raises(MTError) as e:
        Bridge().krisp_tree(MID)
    assert e.value.code == E.NO_BRIDGE
    assert "chrome.sock" in e.value.message


def test_from_home(tmp_path: Path) -> None:
    tr, cl, ops = krisp_steps.from_home(tmp_path)
    assert tr.journal is cl.journal
    assert tr.journal.path == tmp_path / "krisp-imports.jsonl"
    assert isinstance(ops, KrispOps)
