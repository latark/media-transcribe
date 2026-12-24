"""Адаптер расшифровки на Mac (adapters/local_asr.py), `setup` (adapters/asr_setup.py) и «Krisp подключён» без
процесса модели: вместо него — короткий синтетический скрипт."""

import hashlib
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fakes import QuietCtx

from media_transcribe.adapters import asr_setup, krisp_api, local_asr, proc
from media_transcribe.adapters.bridge import Bridge
from media_transcribe.adapters.krisp_api import configured as real_configured
from media_transcribe.adapters.local_asr import MacAsr, asr_root
from media_transcribe.adapters.youtube_cookies import NO_BRIDGE_LOGIN, YoutubeCookies
from media_transcribe.core import errors as E
from media_transcribe.core import retry
from media_transcribe.core.errors import MTError, StepInterrupted

FAKE_WORKER = """
import json, sys, time
args = dict(zip(sys.argv[2::2], sys.argv[3::2]))
mode = args["--model"]
with open(args["--progress"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"progress": 0.5, "label": "Расшифровываю на Mac: кусок 1 из 2"}) + "\\n")
    f.write("не json\\n")
    f.write('{"progress": 1.0')  # неполная строка: читается следующим разом
    f.flush()
if mode == "fail":
    print("строка 1", file=sys.stderr)
    print("MemoryError: нет памяти", file=sys.stderr)
    sys.exit(3)
if mode == "sleep":
    time.sleep(30)
if mode == "garbage":
    open(args["--out"], "w").write("не json")
    sys.exit(0)
words = [{"w": "да", "s": 0.1, "e": 0.3}]
open(args["--out"], "w", encoding="utf-8").write(json.dumps({"model": mode, "words": words}))
"""


class ScriptAsr(MacAsr):
    def __init__(self, root: Path, script: Path) -> None:
        super().__init__(root)
        self.script = script
        self.commands: list[list[str]] = []

    def command(self, *args: str) -> list[str]:
        self.commands.append(super().command(*args))
        return [sys.executable, "-I", str(self.script), *args]


@pytest.fixture
def asr(tmp_path: Path) -> ScriptAsr:
    script = tmp_path / "scripts" / "worker.py"
    script.parent.mkdir()
    script.write_text(FAKE_WORKER, encoding="utf-8")
    return ScriptAsr(tmp_path / "asr", script)


def run(asr: ScriptAsr, tmp_path: Path, model: str, ctx: QuietCtx | None = None) -> dict[str, object]:
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"\0")
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return asr.transcribe(audio, work, model, ctx or QuietCtx())


def test_transcribe_reads_progress_and_result(asr: ScriptAsr, tmp_path: Path) -> None:
    ctx = QuietCtx()
    got = run(asr, tmp_path, "parakeet", ctx)
    assert got == {"model": "parakeet", "words": [{"w": "да", "s": 0.1, "e": 0.3}]}
    assert ctx.labels == ["Расшифровываю на Mac: кусок 1 из 2"]  # «не json» и неполная строка пропущены
    [cmd] = asr.commands
    assert cmd[:3] == ["/usr/bin/nice", "-n", "19"]
    assert "HF_HUB_OFFLINE=1" in cmd and f"HF_HOME={asr.models}" in cmd
    assert cmd[cmd.index("--vad-sha") + 1] == local_asr.VAD_SHA256


def test_transcribe_failure_names_last_line(asr: ScriptAsr, tmp_path: Path) -> None:
    with pytest.raises(MTError) as err:
        run(asr, tmp_path, "fail")
    assert err.value.code == E.INTERNAL
    assert err.value.message.endswith("MemoryError: нет памяти")


def test_transcribe_garbage_result(asr: ScriptAsr, tmp_path: Path) -> None:
    with pytest.raises(MTError) as err:
        run(asr, tmp_path, "garbage")
    assert "не JSON" in err.value.message


def test_transcribe_cancel_stops_process(asr: ScriptAsr, tmp_path: Path) -> None:
    ctx = QuietCtx()
    timer = threading.Timer(0.5, lambda: setattr(ctx, "stop", True))
    timer.start()
    try:
        with pytest.raises(StepInterrupted):
            run(asr, tmp_path, "sleep", ctx)
    finally:
        timer.cancel()


def test_transcribe_timeout(asr: ScriptAsr, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_asr, "TIMEOUT", 0.3)
    with pytest.raises(MTError) as err:
        run(asr, tmp_path, "sleep")
    assert "не кончилась" in err.value.message


def test_ready_messages(tmp_path: Path) -> None:
    a = MacAsr(tmp_path / "none")
    assert "media-transcribe setup" in str(a.ready("parakeet"))
    assert "неизвестная модель" in str(a.ready("whisper"))
    a.python.parent.mkdir(parents=True)
    a.python.write_text("")
    assert "setup --model gigaam" in str(a.ready("gigaam"))
    a.marker("gigaam").write_text("{}")
    assert a.ready("gigaam") is None


def test_vad_asset_matches_hash() -> None:
    assert hashlib.sha256(local_asr.VAD.read_bytes()).hexdigest() == local_asr.VAD_SHA256
    assert (local_asr.ASSETS / "LICENSE").read_text(encoding="utf-8").startswith("MIT License")


def test_asr_root(monkeypatch: pytest.MonkeyPatch) -> None:
    assert asr_root({"MT_ASR": "/x"}) == Path("/x")
    assert asr_root({}) == Path.home() / ".local" / "share" / "media-transcribe"


def test_free_memory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    answers = [subprocess.CompletedProcess([], 0, "50\n1000\n", ""), subprocess.CompletedProcess([], 1, "", "")]

    def call(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        return answers.pop(0)

    monkeypatch.setattr(proc, "call", call)
    a = MacAsr(tmp_path)
    assert a.free_memory() == 500
    assert a.free_memory() is None

    def boom(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(proc, "call", boom)
    assert a.free_memory() is None


# --- setup ---


class Recorder:
    def __init__(self) -> None:
        self.cmds: list[list[str]] = []
        self.fail: str | None = None

    def __call__(self, cmd: list[str], timeout: float, what: str) -> None:
        self.cmds.append(cmd)
        if self.fail and self.fail in what:
            raise MTError(E.INTERNAL, f"{what}: код 1 (вывод выше)")
        if cmd[1:2] == ["venv"]:
            py = Path(cmd[-1]) / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("")


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    r = Recorder()
    monkeypatch.setattr(asr_setup, "_visible", r)
    monkeypatch.setattr(asr_setup, "_uv", lambda: "/bin/uv")
    return r


def test_setup_installs_then_is_idempotent(tmp_path: Path, rec: Recorder) -> None:
    a = MacAsr(tmp_path / "asr")
    said: list[str] = []
    got = asr_setup.setup(a, "parakeet", said.append)
    assert got == {"model": "parakeet", "root": str(a.root), "installed": True}
    venv, pip, prepare = rec.cmds
    assert venv == ["/bin/uv", "venv", "--allow-existing", "--python", "3.12", str(a.venv)]
    assert pip[:5] == ["/bin/uv", "pip", "install", "--python", str(a.python)]
    assert "parakeet-mlx==0.8.2" in pip and "onnx-asr[cpu,hub]==0.13.0" in pip
    assert "HF_HUB_OFFLINE=1" not in prepare  # скачивание — с сетью
    assert prepare[-3:] == ["prepare", "--model", "parakeet"]
    assert a.ready("parakeet") is None
    assert json.loads(a.marker("parakeet").read_text())["model"] == "parakeet"
    rec.cmds.clear()
    assert asr_setup.setup(a, "parakeet", said.append)["installed"] is False
    assert rec.cmds == []
    # Вторая модель: окружение уже стоит — только её веса.
    asr_setup.setup(a, "gigaam", said.append)
    assert [c[-3:] for c in rec.cmds] == [["prepare", "--model", "gigaam"]]
    assert said[-1].startswith("Готово")


def test_setup_failure_leaves_no_marker(tmp_path: Path, rec: Recorder) -> None:
    a = MacAsr(tmp_path / "asr")
    rec.fail = "модель"
    with pytest.raises(MTError):
        asr_setup.setup(a, "parakeet", lambda _: None)
    assert not a.marker("parakeet").exists()
    assert a.ready("parakeet") is not None


def test_setup_checks_disk_and_model(tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    a = MacAsr(tmp_path / "asr")
    with pytest.raises(MTError) as err:
        asr_setup.setup(a, "whisper", lambda _: None)
    assert err.value.code == E.BAD_REQUEST
    monkeypatch.setattr(asr_setup, "_free", lambda p: 1 << 30)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    with pytest.raises(MTError) as err:
        asr_setup.setup(a, "parakeet", lambda _: None)
    assert err.value.code == E.DISK_FULL
    assert rec.cmds == []


def test_setup_free_of_missing_dir(tmp_path: Path) -> None:
    assert asr_setup._free(tmp_path / "a" / "b") > 0  # pyright: ignore[reportPrivateUsage]


def test_uv_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(asr_setup.shutil, "which", lambda name: None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(asr_setup, "UV_PLACES", (tmp_path / "uv",))
    with pytest.raises(MTError) as err:
        asr_setup._uv()  # pyright: ignore[reportPrivateUsage]
    assert "uv" in err.value.message


def test_visible_runs_and_reports_code(tmp_path: Path) -> None:
    asr_setup._visible([sys.executable, "-I", "-c", "pass"], 30, "проба")  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(MTError) as err:
        asr_setup._visible([sys.executable, "-I", "-c", "raise SystemExit(4)"], 30, "проба")  # pyright: ignore[reportPrivateUsage]
    assert err.value.message == "проба: код 4 (вывод выше)"
    with pytest.raises(MTError) as err:
        asr_setup._visible([sys.executable, "-I", "-c", "import time; time.sleep(30)"], 0.3, "проба")  # pyright: ignore[reportPrivateUsage]
    assert "не кончилось" in err.value.message


# --- Krisp подключён? ---


def test_krisp_configured_checks_both_names(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    codes = [44, 0]

    def call(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, codes.pop(0), "", "")

    monkeypatch.setattr(proc, "call", call)
    assert real_configured() is True
    assert [c[3] for c in seen] == [krisp_api.KEYCHAIN_SERVICE, krisp_api.KEYCHAIN_SERVICE_OLD]
    assert all("-w" not in c and "-g" not in c for c in seen)  # значение ключа не читается
    codes[:] = [44, 44]
    assert real_configured() is False

    def slow(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(proc, "call", slow)
    assert real_configured() is False


# --- YouTube без моста ---


def test_youtube_login_without_bridge_fails_only_this_job(tmp_path: Path) -> None:
    """Нет моста вовсе: «подтвердите, что не бот» — постоянная ошибка задания (UNAVAILABLE), а не пауза очереди."""
    yt = YoutubeCookies(Bridge(), tmp_path / "t", installed=lambda: False)
    with pytest.raises(MTError) as err, yt.file():
        pass
    assert (err.value.code, err.value.message) == (E.UNAVAILABLE, NO_BRIDGE_LOGIN)
    assert err.value.code not in retry.SYSTEM_CODES
