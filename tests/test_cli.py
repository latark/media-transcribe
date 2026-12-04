"""CLI: без службы — понятное сообщение; со службой (поток с циклом) — add/status/pause; plist LaunchAgent."""

import asyncio
import json
import plistlib
import shutil
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import Fakes

from media_transcribe.adapters import launchagent
from media_transcribe.adapters.socket_server import Server
from media_transcribe.adapters.store import SQLiteStore
from media_transcribe.app.paths import Paths
from media_transcribe.app.service import Service
from media_transcribe.cli import EXIT_ERROR, EXIT_NOT_RUNNING, main


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = Path(tempfile.mkdtemp(prefix="mt-"))
    monkeypatch.setenv("MT_HOME", str(root / "home"))
    monkeypatch.setenv("MT_OUT", str(root / "out"))
    yield root
    shutil.rmtree(root, ignore_errors=True)


def test_not_running(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status"]) == EXIT_NOT_RUNNING
    err = capsys.readouterr().err
    assert "не запущена" in err
    assert "media-transcribe install" in err


class Background:
    """Служба в отдельном потоке со своим циклом asyncio, как у launchd, но в тесте."""

    def __init__(self, root: Path) -> None:
        self.paths = Paths.from_env()
        self.ready = threading.Event()
        self.loop = asyncio.new_event_loop()
        self.stop: asyncio.Event | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        async def go() -> None:
            self.stop = asyncio.Event()
            store = SQLiteStore(self.paths.db)
            server = Server(Service(store, Fakes().ports, self.paths), self.paths)
            await server.start()
            self.ready.set()
            await self.stop.wait()
            await server.stop()
            store.close()

        self.loop.run_until_complete(go())

    def __enter__(self) -> "Background":
        self.thread.start()
        assert self.ready.wait(5)
        return self

    def __exit__(self, *exc: object) -> None:
        assert self.stop is not None
        self.loop.call_soon_threadsafe(self.stop.set)
        self.thread.join(5)


def test_add_status_pause_through_service(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    media = home / "rec.mp3"
    media.write_bytes(b"synthetic")
    with Background(home):
        assert main(["add", "https://youtu.be/AbCdEfGhI_-", "--frames", "none"]) == 0
        assert "в очереди\tyoutube:AbCdEfGhI_-" in capsys.readouterr().out
        assert main(["add", "https://www.youtube.com/watch?v=AbCdEfGhI_-"]) == 0
        assert "уже в очереди" in capsys.readouterr().out
        assert main(["add", str(media)]) == 0
        assert "file:" in capsys.readouterr().out
        assert main(["pause"]) == 0
        capsys.readouterr()
        assert main(["status"]) == 0
        out = capsys.readouterr().out
        assert out.startswith("очередь: на паузе (user)")
        assert main(["status", "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert len(data["jobs"]) == 2
        assert main(["retry", "1"]) == EXIT_ERROR  # не в failed/dead
        assert "BAD_REQUEST" in capsys.readouterr().err
        assert main(["add", "https://example.org/v"]) == EXIT_ERROR
        assert "NOT_ALLOWED" in capsys.readouterr().err


def test_bad_args_exit_2(home: Path) -> None:
    with pytest.raises(SystemExit) as e:
        main(["add"])
    assert e.value.code == 2


def test_plist(home: Path) -> None:
    paths = Paths.from_env()
    data = plistlib.loads(launchagent.plist_bytes(paths, python="/opt/py/bin/python3"))
    assert data["Label"] == "com.latark.media-transcribe"
    assert data["ProgramArguments"] == ["/opt/py/bin/python3", "-m", "media_transcribe", "serve"]
    assert data["ProcessType"] == "Background"
    assert data["LowPriorityIO"] is True
    assert data["Nice"] == 10
    assert data["KeepAlive"] == {"Crashed": True, "SuccessfulExit": False}
    assert data["RunAtLoad"] is True
    assert data["StandardErrorPath"] == str(paths.log)
    assert "/opt/homebrew/bin" in data["EnvironmentVariables"]["PATH"]
    assert launchagent.plist_path(Path("/u")) == Path("/u/Library/LaunchAgents/com.latark.media-transcribe.plist")
