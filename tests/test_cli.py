"""CLI: без службы — понятное сообщение; со службой (поток с циклом) — add/status/pause; plist LaunchAgent."""

import asyncio
import inspect
import json
import plistlib
import sys
import threading
from pathlib import Path

import pytest
from fakes import Fakes

from media_transcribe import cli
from media_transcribe.adapters import launchagent
from media_transcribe.adapters.socket_client import Client
from media_transcribe.adapters.socket_server import Server
from media_transcribe.adapters.store import SQLiteStore
from media_transcribe.app.paths import Paths
from media_transcribe.app.ports import JSON
from media_transcribe.app.service import Service
from media_transcribe.cli import EXIT_ERROR, EXIT_NOT_RUNNING, journal_listener, main

MEETING = "0123456789abcdef0123456789abcdef"


def test_not_running(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status"]) == EXIT_NOT_RUNNING
    err = capsys.readouterr().err
    assert "не запущена" in err
    assert "media-transcribe install" in err


class Background:
    """Служба в отдельном потоке со своим циклом asyncio, как у launchd, но в тесте."""

    def __init__(self, root: Path, fakes: Fakes | None = None, *, workers: bool = False) -> None:
        self.paths = Paths.from_env()
        self.workers = workers  # с исполнителями задания идут до `done`, как под launchd
        self.fakes = fakes or Fakes()
        self.ready = threading.Event()
        self.loop = asyncio.new_event_loop()
        self.stop: asyncio.Event | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        async def go() -> None:
            self.stop = asyncio.Event()
            store = SQLiteStore(self.paths.db)
            service = Service(store, self.fakes.ports, self.paths)
            server = Server(service, self.paths)
            await server.start()
            task = asyncio.create_task(service.run(self.stop)) if self.workers else None
            self.ready.set()
            await self.stop.wait()
            if task:
                await task
            await server.stop()
            store.close()

        self.loop.run_until_complete(go())

    def __enter__(self) -> Background:
        self.thread.start()
        assert self.ready.wait(5)
        return self

    def __exit__(self, *exc: object) -> None:
        assert self.stop is not None
        self.loop.call_soon_threadsafe(self.stop.set)
        self.thread.join(5)
        if not self.thread.is_alive():
            self.loop.close()


def test_add_status_pause_through_service(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    media = home / "rec.mp3"
    media.write_bytes(b"synthetic")
    with Background(home):
        assert main(["add", "https://youtu.be/AbCdEfGhI_-", "--frames", "none"]) == 0
        assert "в очереди\tyoutube:AbCdEfGhI_-" in capsys.readouterr().out
        assert main(["add", "https://www.youtube.com/watch?v=AbCdEfGhI_-"]) == 0
        assert "уже в очереди" in capsys.readouterr().out
        assert main(["add", str(media), "--lang", "en"]) == 0
        assert "file:" in capsys.readouterr().out
        assert main(["add", "https://youtu.be/KKKKKKKKKKK", "--keep-media"]) == 0
        capsys.readouterr()
        assert main(["add", "https://youtu.be/ZZZZZZZZZZZ", "--lang", "english"]) == EXIT_ERROR
        assert "BAD_REQUEST" in capsys.readouterr().err
        assert main(["pause"]) == 0
        capsys.readouterr()
        assert main(["status"]) == 0
        out = capsys.readouterr().out
        assert out.startswith("очередь: на паузе (user)")
        assert main(["status", "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert len(data["jobs"]) == 3
        assert {j["key"]: j["keep_media"] for j in data["jobs"]}["youtube:KKKKKKKKKKK"] is True
        assert [j["keep_media"] for j in data["jobs"]].count(True) == 1
        assert sorted(str(j["lang"]) for j in data["jobs"]) == [
            "None",
            "None",
            "en",
        ]  # язык ссылки выберут на шаге сведений
        assert main(["retry", "1"]) == EXIT_ERROR  # не в failed/dead
        assert "BAD_REQUEST" in capsys.readouterr().err
        assert main(["add", "https://example.org/v"]) == EXIT_ERROR
        assert "NOT_ALLOWED" in capsys.readouterr().err


def test_forget_command(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home):
        assert main(["add", "https://youtu.be/AbCdEfGhI_-"]) == 0
        capsys.readouterr()
        assert main(["forget", "1"]) == EXIT_ERROR  # ждёт расшифровки — убирать нельзя
        assert "BAD_REQUEST" in capsys.readouterr().err
        assert main(["forget", "999"]) == EXIT_ERROR
        assert "NOT_FOUND" in capsys.readouterr().err
        assert main(["cancel", "1"]) == 0
        capsys.readouterr()
        assert main(["forget", "1"]) == 0
        assert "убрано из списка" in capsys.readouterr().out
        assert main(["status", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["jobs"] == []


def test_bad_args_exit_2(home: Path) -> None:
    with pytest.raises(SystemExit) as e:
        main(["add"])
    assert e.value.code == 2


def test_plist(home: Path) -> None:
    paths = Paths.from_env()
    data = plistlib.loads(launchagent.plist_bytes(paths, python="/opt/py/bin/python3"))
    assert data["Label"] == "com.latark.media-transcribe"
    assert data["ProgramArguments"] == ["/opt/py/bin/python3", "-P", "-m", "media_transcribe", "serve"]
    assert data["ProcessType"] == "Standard"
    assert data["LowPriorityIO"] is True
    assert data["Nice"] == 10
    assert data["KeepAlive"] == {"Crashed": True, "SuccessfulExit": False}
    assert data["RunAtLoad"] is True
    assert data["StandardErrorPath"] == data["StandardOutPath"] == str(paths.log)
    assert data["WorkingDirectory"] == str(paths.home)
    env = data["EnvironmentVariables"]
    assert "/opt/homebrew/bin" in env["PATH"]
    assert (env["MT_HOME"], env["MT_OUT"]) == (str(paths.home), str(paths.out_root))
    assert launchagent.plist_path(Path("/u")) == Path("/u/Library/LaunchAgents/com.latark.media-transcribe.plist")


def test_plist_defaults_python_and_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без подмен: python — тот, кем запущен install (`uv run` → .venv проекта), журнал — ~/Library/Logs."""
    for name in ("MT_HOME", "MT_OUT", "MT_LOGS"):
        monkeypatch.delenv(name, raising=False)
    paths = Paths.from_env()
    data = plistlib.loads(launchagent.plist_bytes(paths))
    assert data["ProgramArguments"] == [sys.executable, "-P", "-m", "media_transcribe", "serve"]
    assert Path(data["StandardOutPath"]) == Path.home() / "Library/Logs/media-transcribe/service.log"
    assert Path(data["WorkingDirectory"]) == Path.home() / "Library/Application Support/media-transcribe"
    assert Paths.from_env({"MT_LOGS": "/l"}).log == Path("/l/service.log")


class Ops:
    def __init__(self) -> None:
        self.probed: list[str] = []

    def probe(self, meeting_id: str) -> JSON:
        self.probed.append(meeting_id)
        return {"ok": True, "words": 3}

    def space(self, limit_bytes: int | None) -> JSON:
        return {"used_bytes": 2_500_000_000, "meetings": 4, "limit_bytes": limit_bytes}


def test_krisp_probe_and_space(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ops = Ops()
    with Background(home, Fakes(krisp=ops)):
        assert main(["krisp", "probe"]) == EXIT_ERROR  # тестовой встречи нет — проба не идёт
        assert "--set" in capsys.readouterr().out
        assert main(["status", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["queue"]["krisp"]["last_probe"] is None
        assert main(["krisp", "probe", "--set", "zz"]) == EXIT_ERROR
        assert "BAD_REQUEST" in capsys.readouterr().err
        assert main(["krisp", "probe", "--set", MEETING]) == 0
        assert "в порядке" in capsys.readouterr().out
        assert ops.probed == [MEETING]
        assert main(["status", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["queue"]["krisp"]["last_probe"]
        assert main(["krisp", "space"]) == 0
        assert capsys.readouterr().out.strip() == "Krisp: занято 2.50 ГБ из 10 ГБ, встреч 4"


def test_krisp_space_cli_always_fresh(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ops = Ops()
    with Background(home, Fakes(krisp=ops)):
        calls: list[int] = []
        real = ops.space

        def counted(limit_bytes: int | None) -> JSON:
            calls.append(1)
            return real(limit_bytes)

        ops.space = counted  # type: ignore[method-assign]
        assert main(["krisp", "space"]) == 0
        assert main(["krisp", "space"]) == 0
        assert len(calls) == 2  # кэш службы консоль не устраивает: `fresh`


def test_timeout_and_socket_errors_are_plain_messages(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Slow:
        def __init__(self, *a: object, **k: object) -> None:
            self.timeout = k.get("timeout")

        def __enter__(self) -> Slow:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def request(self, *a: object, **k: object) -> JSON:
            raise TimeoutError("timed out")

    monkeypatch.setattr(cli, "Client", Slow)
    assert main(["krisp", "space"]) == EXIT_ERROR
    err = capsys.readouterr().err
    assert "не ответила за 60 секунд" in err
    assert "Traceback" not in err

    class Broken(Slow):
        def request(self, *a: object, **k: object) -> JSON:
            raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(cli, "Client", Broken)
    assert main(["status"]) == EXIT_ERROR
    err = capsys.readouterr().err
    assert "связь со службой оборвалась" in err
    assert "Traceback" not in err


def test_client_default_timeout_is_a_minute() -> None:
    assert inspect.signature(Client).parameters["timeout"].default == 60.0


def test_journal_listener_prints_state_changes(capsys: pytest.CaptureFixture[str]) -> None:
    on = journal_listener()
    job = {"id": 1, "state": "fetching", "step": "fetching", "key": "youtube:x", "error": None}
    on("job.updated", job)
    on("job.updated", {**job, "step_progress": 0.5})  # ход шага — не строка журнала
    on("job.updated", {**job, "state": "failed", "error": {"code": "NETWORK", "message": "обрыв"}})
    on("alert", {"level": "critical", "code": "NO_BRIDGE", "title": "Очередь на паузе", "body": "мост"})
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3
    assert lines[0].endswith("задание 1 fetching (шаг fetching) youtube:x")
    assert lines[1].endswith("— NETWORK: обрыв")
    assert "critical NO_BRIDGE" in lines[2]
