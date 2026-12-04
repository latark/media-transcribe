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
from media_transcribe.core.errors import MediaError, MTError

ROOT = Path(__file__).resolve().parent.parent
NAME = "mt: youtube:AbCdEfGhI_- (2026-12-04)"
MID = "0123456789abcdef0123456789abcdef"
FOREIGN = "fedcba9876543210fedcba9876543210"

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


def tree(mid: str = MID) -> JSON:
    return {
        "id": mid,
        "transcripts": [
            {"id": "t", "status": "uploaded", "language": "ru", "updated_at": "2026-12-04",
             "speech_data": [{"speakerIndex": 0, "speech": {"start": 0, "end": 2, "text": "раз два",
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
        self.tr = KrispTranscriber(
            self.journal, self.bridge, api=self.api, put=self.put, sleep=self.clock.sleep, clock=self.clock.now
        )
        self.cleaner = KrispCleaner(self.journal, self.bridge)

    def put(self, url: str, path: Path, size: int, report: Callable[[int], None]) -> None:
        # журнал уже знает import_id: падение посреди PUT не потеряет встречу
        assert [e["event"] for e in self.journal.entries()][-2:] == ["intent", "import"]
        self.puts.append((url, size))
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
    assert kit.tr.upload(audio, NAME, ctx) == MID
    assert kit.events() == ["intent", "import", "ready"]
    first = next(kit.journal.entries())
    assert first["name"] == NAME and first["size"] == audio.stat().st_size
    assert kit.api.calls[0] == ("POST", "/import", {"title": NAME, "language": "ru", "size": audio.stat().st_size})
    assert kit.puts == [("https://s3.example/put", audio.stat().st_size)]
    assert (1.0, None) in ctx.progress_calls
    # Опрос с нарастающим шагом 30 → 60 с, а не каждую секунду
    assert sum(kit.clock.slept) == 30 + 60
    assert kit.journal.own() == {MID: NAME}


def test_upload_again_returns_journal_meeting(kit: Kit, audio: Path) -> None:
    kit.api.statuses = [{"status": "ready", "meeting_id": MID}]
    kit.tr.upload(audio, NAME, Ctx())
    kit.api.calls.clear()
    assert kit.tr.upload(audio, NAME, Ctx()) == MID
    assert kit.api.calls == []  # повтор шага — без второй загрузки


def test_crash_after_intent_finds_meeting_by_name(kit: Kit, audio: Path) -> None:
    """Сбой между записью намерения и ответом POST /import: встреча могла создаться — ищем по имени."""
    kit.api.fail_import = krisp_api.KrispError("сеть", network=True)
    with pytest.raises(MTError) as e:
        kit.tr.upload(audio, NAME, Ctx())
    assert e.value.code == E.NETWORK
    assert kit.events() == ["intent"]
    kit.api.fail_import = None
    kit.api.meetings = [{"id": FOREIGN, "title": NAME + " (копия)"}, {"id": MID, "title": NAME}]
    kit.api.calls.clear()
    assert kit.tr.upload(audio, NAME, Ctx()) == MID
    assert kit.api.paths() == ["GET /meetings"]  # новой загрузки нет
    query = kit.api.calls[0][1]
    assert "ownership=mine" in query
    assert kit.events() == ["intent", "ready"]
    assert kit.journal.own() == {MID: NAME}


def test_crash_after_intent_not_found_uploads_again(kit: Kit, audio: Path) -> None:
    kit.journal.append({"event": "intent", "name": NAME, "size": 1})
    kit.api.meetings = []
    kit.api.statuses = [{"status": "ready", "meeting_id": MID}]
    assert kit.tr.upload(audio, NAME, Ctx()) == MID
    assert kit.api.paths()[:2] == ["GET /meetings", "POST /import"]


def test_crash_after_import_resumes_waiting(kit: Kit, audio: Path) -> None:
    kit.journal.append({"event": "intent", "name": NAME, "size": 1})
    kit.journal.append({"event": "import", "name": NAME, "import_id": "imp-0"})
    kit.api.statuses = [{"status": "processing"}, {"status": "ready", "meeting_id": MID}]
    assert kit.tr.upload(audio, NAME, Ctx()) == MID
    assert "POST /import" not in kit.api.paths()


def test_abandoned_import_uploads_again(kit: Kit, audio: Path) -> None:
    kit.journal.append({"event": "intent", "name": NAME, "size": 1})
    kit.journal.append({"event": "import", "name": NAME, "import_id": "imp-0"})
    kit.api.statuses = [{"status": "uploading"}, {"status": "ready", "meeting_id": MID}]
    assert kit.tr.upload(audio, NAME, Ctx()) == MID
    assert kit.events() == ["intent", "import", "abandoned", "intent", "import", "ready"]


def test_pieces_journal_each_name_and_retry_skips_ready(kit: Kit, audio: Path) -> None:
    """Куски записи — встречи `mt: <ключ> #n/N (<дата>)`: журнал на каждое имя. Сбой на втором куске, повтор:
    первый берётся из журнала без запросов к Krisp; обе встречи — свои (слова и корзина пускают)."""
    first, second = (f"mt: youtube:AbCdEfGhI_- #{n}/2 (2026-12-04)" for n in (1, 2))
    kit.api.statuses = [{"status": "ready", "meeting_id": MID}]
    assert kit.tr.upload(audio, first, Ctx()) == MID
    kit.api.fail_import = krisp_api.KrispError("POST /import: сеть", status=None)
    with pytest.raises(MTError):
        kit.tr.upload(audio, second, Ctx())
    kit.api.fail_import = None
    kit.api.calls.clear()
    assert kit.tr.upload(audio, first, Ctx()) == MID
    assert kit.api.calls == []  # повтор: первый кусок не загружается заново
    kit.api.meetings = []
    kit.api.statuses = [{"status": "ready", "meeting_id": FOREIGN}]
    assert kit.tr.upload(audio, second, Ctx()) == FOREIGN
    assert kit.journal.own() == {MID: first, FOREIGN: second}
    kit.fb.answers["krisp.trash"] = {"trashed": True}
    kit.cleaner.trash(MID, Ctx())
    kit.cleaner.trash(FOREIGN, Ctx())
    assert kit.fb.calls == [
        ("krisp.trash", {"id": MID, "name": first}),
        ("krisp.trash", {"id": FOREIGN, "name": second}),
    ]


def test_403_on_import_is_no_space(kit: Kit, audio: Path) -> None:
    kit.api.fail_import = krisp_api.KrispError("POST /import: 403 storage", status=403)
    with pytest.raises(MTError) as e:
        kit.tr.upload(audio, NAME, Ctx())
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
        kit.tr.upload(audio, NAME, Ctx())
    assert e.value.code == E.SHAPE


@pytest.mark.parametrize(
    "status",
    [{"status": "новый"}, {"status": "ready", "meeting_id": "не-id"}],
)
def test_import_status_shape(kit: Kit, audio: Path, status: JSON) -> None:
    kit.api.statuses = [status]
    with pytest.raises(MTError) as e:
        kit.tr.upload(audio, NAME, Ctx())
    assert e.value.code == E.SHAPE


def test_import_failed(kit: Kit, audio: Path) -> None:
    kit.api.statuses = [{"status": "failed", "error": "bad file"}]
    with pytest.raises(MTError):
        kit.tr.upload(audio, NAME, Ctx())
    assert kit.events()[-1] == "failed"
    assert kit.journal.state(NAME).phase == "none"  # следующая попытка — новая загрузка


def test_upload_refuses_foreign_name(kit: Kit, audio: Path) -> None:
    with pytest.raises(MTError) as e:
        kit.tr.upload(audio, "Созвон с банком", Ctx())
    assert e.value.code == E.BAD_REQUEST
    assert kit.api.calls == []


def test_wait_backoff_and_cancel(kit: Kit) -> None:
    kit.api.transcripts = [krisp_api.Processing("409", status=409), {"transcript": {"segments": []}},
                           {"transcript": {"segments": [{"text": "раз"}]}}]  # fmt: skip
    kit.tr.wait(MID, Ctx())
    assert sum(kit.clock.slept) == 30 + 60
    assert max(kit.clock.slept) <= 1.0  # спит кусками и проверяет отмену
    kit.api.transcripts = [{"transcript": None}]
    with pytest.raises(MTError) as e:
        kit.tr.wait(MID, Ctx(cancel_after=3))
    assert e.value.code == E.INTERNAL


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


def test_foreign_meeting_never_reaches_bridge(kit: Kit) -> None:
    """Личная встреча владельца (не из журнала) — NOT_ALLOWED, мост не зовётся ни для слов, ни для корзины."""
    own(kit)
    for mid in (FOREIGN, "x"):
        with pytest.raises(MTError) as e:
            kit.tr.words(mid, Ctx())
        assert e.value.code == E.NOT_ALLOWED
        with pytest.raises(MTError) as e:
            kit.cleaner.trash(mid, Ctx())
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
        kit.cleaner.trash(MID, Ctx())
    assert err.value.code == E.NOT_ALLOWED
    assert kit.fb.calls == []


def test_trash_own_meeting_once(kit: Kit) -> None:
    own(kit)
    kit.fb.answers["krisp.trash"] = {"trashed": True, "already": False, "hard_delete_at": "2027-01-03"}
    kit.cleaner.trash(MID, Ctx())
    kit.cleaner.trash(MID, Ctx())  # повтор шага — мост второй раз не зовётся
    assert kit.fb.calls == [("krisp.trash", {"id": MID, "name": NAME})]
    assert kit.events()[-1] == "trashed"


def test_trash_gone_is_ok(kit: Kit) -> None:
    own(kit)
    kit.fb.answers["krisp.trash"] = {"gone": True}
    kit.cleaner.trash(MID, Ctx())
    assert kit.journal.trashed() == {MID}


def test_trash_refused_by_bridge_is_not_allowed(kit: Kit) -> None:
    own(kit)
    kit.fb.answers["krisp.trash"] = MTError(E.NOT_ALLOWED, "мост krisp.trash: REFUSED")
    with pytest.raises(MTError) as e:
        kit.cleaner.trash(MID, Ctx())
    assert e.value.code == E.NOT_ALLOWED
    assert kit.journal.trashed() == set()


def test_trash_answer_shape(kit: Kit) -> None:
    own(kit)
    kit.fb.answers["krisp.trash"] = {"ok": 1}
    with pytest.raises(MTError) as e:
        kit.cleaner.trash(MID, Ctx())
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
