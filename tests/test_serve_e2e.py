"""Служба из настоящих адаптеров (`cli.real_ports`) от ссылки и от файла до `done` — на подделках внешнего мира.

Подделки: `ffprobe`, `ffmpeg`, `security` (ключ из Связки) — скрипты в PATH, yt-dlp — пакет `yt_dlp` в PYTHONPATH
(служба зовёт его модулем своего Python, `adapters/common.YTDLP`); HTTP Krisp —
подмена `urllib.request.urlopen` (ответы по методу и адресу, проверка ключа в заголовке); мост — синтетический
хост на unix-сокете `$BRIDGE_DIR/chrome.sock`. Служба — настоящий сокет и планировщик в отдельном потоке, CLI-клиент
— настоящий. Сети, Krisp, cookies и браузера нет; записи, встречи и слова вымышленные.
"""

import asyncio
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from media_transcribe.adapters import fetchers
from media_transcribe.adapters.socket_client import Client
from media_transcribe.adapters.socket_server import serve
from media_transcribe.adapters.store import SQLiteStore
from media_transcribe.app.paths import Paths
from media_transcribe.app.service import Service
from media_transcribe.cli import real_ports

type JSON = dict[str, Any]

API = "https://meeting-api.krisp.ai/v1"
KEY = "krsp_synthetic_test_key"
YT = "https://www.youtube.com/watch?v=AbCdEfGhI_-"

# --- поддельные программы ---

HEAD = f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
LOG = (
    "def log():\n"
    "    with open(os.environ['FAKE_LOG'], 'a') as f:\n"
    "        f.write(json.dumps(sys.argv) + '\\n')\n"
    "log()\n"
)

YTDLP = (
    HEAD
    + LOG
    + """
a = sys.argv[1:]
url = a[-1]
if "-J" in a:
    print(json.dumps({"id": "AbCdEfGhI_-", "title": "Синтетический ролик", "duration": 3.0, "vcodec": "avc1",
                      "language": "en-US"}))
elif "--write-subs" in a:
    print("[info] без субтитров")
    print(json.dumps({"id": "AbCdEfGhI_-", "duration": 3.0, "subtitles": {}, "automatic_captions": {}}))
elif "-f" in a:
    out = Path(a[a.index("-P") + 1])
    (out / "media.mp4").write_bytes(b"synthetic video bytes")
else:
    print("ERROR: нежданный вызов", file=sys.stderr)
    sys.exit(2)
"""
)

FFPROBE = (
    HEAD
    + """
a = sys.argv[1:]
path = a[-1]
video = path.endswith(".mp4")
if "format=format_name,duration:stream=codec_type" in a:
    streams = [{"codec_type": "audio"}] + ([{"codec_type": "video"}] if video else [])
    fmt = "mov,mp4,m4a,3gp,3g2,mj2" if video else "mp3"
    print(json.dumps({"format": {"format_name": fmt, "duration": "3.000000"}, "streams": streams}))
elif "-select_streams" in a:
    print("video" if video else "")
else:
    print("3.000000")
"""
)

FFMPEG = (
    HEAD
    + LOG
    + """
a = sys.argv[1:]
out = a[-1]
if "-vf" in a or "-filter_complex" in a:  # кадры: один кадр и строка showinfo
    from PIL import Image
    Image.new("RGB", (16, 9), (200, 30, 30)).save(out.replace("%05d", "00001"), "JPEG")
    print("[Parsed_showinfo_1 @ 0x0] n:   0 pts:      0 pts_time:0       duration: 1", file=sys.stderr)
    if "-filter_complex" in a:  # slides: проба 320 × 180 ч/б в stdout
        sys.stdout.buffer.write(bytes(320 * 180))
elif "-af" in a:  # паузы в звуке: тишины нет, запись короче предела Krisp — один кусок
    assert a[a.index("-af") + 1].startswith("silencedetect="), a
else:  # звук
    assert a[a.index("-f") + 1] == "mp3", a
    Path(out).write_bytes(b"synthetic mp3")
"""
)

SECURITY = HEAD + LOG + f"print({KEY!r})\n"


def write_bin(d: Path) -> None:
    for name, text in (("ffprobe", FFPROBE), ("ffmpeg", FFMPEG), ("security", SECURITY)):
        p = d / name
        p.write_text(text, encoding="utf-8")
        p.chmod(0o755)


def write_ytdlp(pylib: Path) -> None:
    """Поддельный пакет `yt_dlp`: `python -m yt_dlp …` идёт в `__main__.py`, `sys.argv[0]` — путь к нему."""
    pkg = pylib / "yt_dlp"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(YTDLP, encoding="utf-8")


def is_ytdlp(argv: list[str]) -> bool:
    return Path(argv[0]).parent.name == "yt_dlp"


# --- подделка HTTP Krisp ---


class Resp(io.BytesIO):
    def __enter__(self) -> Resp:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class FakeKrisp:
    """Официальный API и PUT в S3: импорт → готов → текст есть. Ключ в каждом запросе к API."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.imports: dict[str, str] = {}  # import_id → meeting_id
        self.languages: list[str] = []  # язык каждого POST /import
        self.put_bytes = 0
        self._lock = threading.Lock()

    def __call__(self, req: urllib.request.Request, *args: object, **kw: object) -> Resp:
        method, url = req.get_method(), req.full_url
        with self._lock:
            self.calls.append(f"{method} {url}")
            if url.startswith("https://s3.example/"):
                body = cast(Any, req.data)
                while chunk := body.read(1 << 16):
                    self.put_bytes += len(chunk)
                return Resp(b"")
            assert url.startswith(API), url
            assert req.get_header("Authorization") == f"Bearer {KEY}"
            path = url[len(API) :]
            if method == "POST" and path == "/import":
                self.languages.append(json.loads(cast(bytes, req.data))["language"])
                n = len(self.imports) + 1
                iid = f"imp-{n}"
                self.imports[iid] = f"{n:032x}"
                return Resp(json.dumps({"import_id": iid, "url": f"https://s3.example/{iid}"}).encode())
            if method == "GET" and path.startswith("/import/") and path.endswith("/status"):
                iid = path.split("/")[2]
                return Resp(json.dumps({"status": "ready", "meeting_id": self.imports[iid]}).encode())
            if method == "GET" and path.startswith("/meetings/"):
                return Resp(json.dumps({"transcript": {"segments": [{"text": "раз два"}]}}).encode())
        raise AssertionError(f"нежданный запрос {method} {url}")


# --- подделка моста ---


def tree(mid: str) -> JSON:
    """Встреча после расшифровки: Krisp её уже переименовал; ручная загрузка длиной в синтетический звук (3 с)."""
    return {
        "id": mid,
        "name": f"Синтетик {mid[-2:]}",
        "status": "ready",
        "duration": 3.0,
        "meeting_source": "upload",
        "app_name": "Manual Import",
        "transcripts": [
            {"id": "t", "status": "uploaded", "language": "ru", "updated_at": "2026-12-04",
             "speech_data": [{"speakerIndex": 1, "speech": {"start": 0, "end": 2.8, "text": "раз два три",
                                                            "wordStartTime": [0, 1, 2]}}]},
        ],
        "speakers": None,
    }  # fmt: skip


class FakeBridge:
    """Хост моста: строка JSON на соединение, ответ строкой (как browser-bridge)."""

    def __init__(self, path: Path) -> None:
        self.calls: list[JSON] = []
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(str(path))
        self.srv.listen(4)
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            with conn:
                buf = b""
                while b"\n" not in buf:
                    buf += conn.recv(4096)
                req = json.loads(buf.split(b"\n", 1)[0])
                self.calls.append(req)
                op, args = req["op"], req["args"]
                if op == "krisp.tree":
                    res: JSON = {"id": 1, "ok": True, "result": tree(args["id"])}
                elif op == "youtube.login":
                    res = {"id": 1, "ok": True, "result": {"logged_in": True, "count": 3}}
                elif op == "krisp.trash":
                    res = {"id": 1, "ok": True, "result": {"trashed": True, "already": False, "hard_delete_at": None}}
                else:
                    res = {"id": 1, "ok": False, "error": f"нет операции {op}", "code": "BAD_REQUEST"}
                conn.sendall((json.dumps(res, ensure_ascii=False) + "\n").encode())

    def close(self) -> None:
        self.srv.close()


# --- служба в потоке ---


class Running:
    def __init__(self, paths: Paths) -> None:
        self.paths = paths
        self.ready = threading.Event()
        self.loop = asyncio.new_event_loop()
        self.stop: asyncio.Event | None = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        async def go() -> None:
            self.stop = asyncio.Event()
            store = SQLiteStore(self.paths.db)
            try:
                self.loop.call_later(0.05, self.ready.set)
                await serve(Service(store, real_ports(self.paths), self.paths), self.paths, self.stop)
            finally:
                store.close()

        try:
            self.loop.run_until_complete(go())
        except BaseException as exc:
            self.error = exc
            self.ready.set()

    def __enter__(self) -> Running:
        self.thread.start()
        assert self.ready.wait(10)
        assert self.error is None, self.error
        return self

    def __exit__(self, *exc: object) -> None:
        if self.stop is not None:
            self.loop.call_soon_threadsafe(self.stop.set)
        self.thread.join(15)
        if not self.thread.is_alive():
            self.loop.close()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, Paths, FakeKrisp]]:
    root = Path(tempfile.mkdtemp(prefix="mte-"))  # коротко: путь сокета до 103 байт
    (root / "bin").mkdir()
    (root / "bridge").mkdir()
    write_bin(root / "bin")
    write_ytdlp(root / "pylib")
    monkeypatch.setenv("PATH", f"{root / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("PYTHONPATH", str(root / "pylib"))
    monkeypatch.setenv("FAKE_LOG", str(root / "calls.jsonl"))
    monkeypatch.setenv("BRIDGE_DIR", str(root / "bridge"))
    monkeypatch.delenv("BRIDGE_BROWSER", raising=False)
    krisp = FakeKrisp()
    monkeypatch.setattr(urllib.request, "urlopen", krisp)
    paths = Paths(home=root / "home", out_root=root / "out", logs=root / "logs")
    paths.ensure_home()
    yield root, paths, krisp
    shutil.rmtree(root, ignore_errors=True)


def calls(root: Path) -> list[list[str]]:
    log = root / "calls.jsonl"
    if not log.is_file():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def wait_done(client: Client, ids: list[int], timeout: float = 60) -> dict[int, JSON]:
    end = time.monotonic() + timeout
    while True:
        jobs = {int(j["id"]): cast(JSON, j) for j in client.request("status")["jobs"]}
        states = {i: jobs[i]["state"] for i in ids}
        if all(s in ("done", "dead", "cancelled") for s in states.values()):
            return jobs
        assert time.monotonic() < end, json.dumps(jobs, ensure_ascii=False)
        time.sleep(0.1)


def test_serve_youtube_and_file_to_done(world: tuple[Path, Paths, FakeKrisp]) -> None:
    root, paths, krisp = world
    bridge = FakeBridge(root / "bridge" / "chrome.sock")
    media = root / "лекция.mp3"
    media.write_bytes(b"synthetic audio file")
    try:
        with Running(paths), Client(paths.socket) as client:
            yt = client.request("add", {"target": YT, "frames": "slides"})["job"]
            f = client.request("add", {"target": str(media)})["job"]
            jobs = wait_done(client, [yt["id"], f["id"]])
            for jid in (yt["id"], f["id"]):
                assert jobs[jid]["state"] == "done", jobs[jid]
            status = client.request("status")
    finally:
        bridge.close()

    # ссылка: yt-dlp вёл сведения, субтитры и скачивание; кадры есть
    out_yt = Path(jobs[yt["id"]]["out_dir"])
    assert jobs[yt["id"]]["title"] == "Синтетический ролик"
    words = json.loads((out_yt / "words.json").read_text(encoding="utf-8"))
    assert words["engine"] == "krisp" and [w["w"] for w in words["words"]] == ["раз", "два", "три"]
    # Спикер: номер в words.json, его имя в speakers и подпись transcript.md — одно и то же (speakerIndex 0 Krisp);
    # язык подписи — язык задания (ролик английский: «Speaker», файл — «Спикер»)
    assert {w["sp"] for w in words["words"]} == {"1"} and words["speakers"] == {"1": "Speaker 1"}
    assert (out_yt / "transcript.md").read_text(encoding="utf-8").startswith("**Speaker 1 | 00:00:00**\n")
    out_f = Path(jobs[f["id"]]["out_dir"])
    assert (out_f / "transcript.md").read_text(encoding="utf-8").startswith("**Спикер 1 | 00:00:00**\n")
    assert sorted(p.name for p in (out_yt / "slides").iterdir()) == ["slide_000000.jpg"]
    # файл: yt-dlp не звали (субтитров у файла нет), картинки нет — кадров нет
    out_f = Path(jobs[f["id"]]["out_dir"])
    assert json.loads((out_f / "words.json").read_text(encoding="utf-8"))["engine"] == "krisp"
    assert not (out_f / "slides").exists()
    assert media.read_bytes() == b"synthetic audio file"  # исходник владельца цел

    ytdlp_runs = [c for c in calls(root) if is_ytdlp(c)]
    assert all(c[-1] == YT for c in ytdlp_runs)
    assert sum("-J" in c for c in ytdlp_runs) == 1
    assert sum("--write-subs" in c for c in ytdlp_runs) == 1
    assert sum("-f" in c for c in ytdlp_runs) == 1
    assert not any(a.startswith("--cookies") for c in ytdlp_runs for a in c)  # гость справился — cookies не трогали
    assert "youtube.cookies" not in [c["op"] for c in bridge.calls]  # и мост за ними не ходил

    # Krisp: две загрузки, обе встречи — свои, слова и корзина через мост; медиа после уборки удалены
    assert len(krisp.imports) == 2 and krisp.put_bytes == 2 * len(b"synthetic mp3")
    ops = [c["op"] for c in bridge.calls]
    # krisp.tree — на словах и перед корзиной; корзине — текущее имя встречи (Krisp переименовал её сам)
    assert ops.count("krisp.tree") == 4 and ops.count("krisp.trash") == 2
    assert {c["args"]["name"] for c in bridge.calls if c["op"] == "krisp.trash"} == {
        f"Синтетик {m[-2:]}" for m in krisp.imports.values()
    }
    # язык: ролик — en (en-US площадки, обрезан до ISO 639-1), файл — ru; в задании и в meta.json
    assert sorted(krisp.languages) == ["en", "ru"]
    assert (jobs[yt["id"]]["lang"], jobs[f["id"]]["lang"]) == ("en", "ru")
    meta = json.loads((paths.job_dir(yt["id"]) / "meta.json").read_text(encoding="utf-8"))
    assert (meta["language"], meta["lang"]) == ("en-US", "en")
    for jid in (yt["id"], f["id"]):
        assert not list(paths.job_dir(jid).glob("media.*"))
        assert not (paths.job_dir(jid) / "audio.mp3").exists()
    # без тестовой встречи проба не идёт и это видно в status
    assert status["queue"]["krisp"]["last_probe"] is None
    assert status["queue"]["paused"] is False


def test_real_ports_without_network_or_key(
    world: tuple[Path, Paths, FakeKrisp], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сборка служебных адаптеров ничего не запускает: ни программ, ни сети, ни моста; ключ — при первом запросе."""
    root, paths, _ = world

    def forbidden(*a: object, **kw: object) -> object:
        raise AssertionError(f"сборка не должна ничего запускать: {a[:1]}")

    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", forbidden)
        m.setattr(subprocess, "run", forbidden)
        m.setattr(urllib.request, "urlopen", forbidden)
        m.setattr(socket, "socket", forbidden)
        ports = real_ports(paths)
    assert isinstance(ports.fetcher, fetchers.MediaFetcher)
    assert ports.krisp is not None
    assert ports.youtube is not None
    assert calls(root) == []  # `security` (ключ Krisp) не вызывался
    # первый запрос к API берёт ключ
    with contextlib.suppress(Exception):
        ports.transcriber.wait("0" * 32, _Cancelled())
    assert [Path(c[0]).name for c in calls(root)] == ["security"]


class _Cancelled:
    def progress(self, fraction: float | None, label: str | None = None) -> None:
        pass

    def cancelled(self) -> bool:
        return True
