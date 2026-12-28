"""Адаптер расшифровки на Mac (adapters/local_asr.py), `setup` (adapters/asr_setup.py) и «Krisp подключён» без
процесса модели: вместо него — короткий синтетический скрипт, веса — маленькие синтетические файлы."""

import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fakes import QuietCtx

from media_transcribe.adapters import asr_setup, krisp_api, local_asr, proc
from media_transcribe.adapters.bridge import Bridge
from media_transcribe.adapters.krisp_api import configured as real_configured
from media_transcribe.adapters.local_asr import MacAsr, asr_root, hub_cache
from media_transcribe.adapters.youtube_cookies import NO_BRIDGE_LOGIN, YoutubeCookies
from media_transcribe.core import engine, retry
from media_transcribe.core import errors as E
from media_transcribe.core import local_asr as rules
from media_transcribe.core.errors import MTError, OutOfMemory, StepInterrupted

FAKE_WORKER = """
import json, sys, time
args = dict(zip(sys.argv[2::2], sys.argv[3::2]))
mode = args.get("--mode", args.get("--model"))
if sys.argv[1] != "transcribe":
    sys.exit(0)
with open(args["--progress"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"progress": 0.5, "label": "Расшифровываю на Mac: кусок 1 из 2"}) + "\\n")
    f.write("не json\\n")
    f.write('{"progress": 1.0')  # неполная строка: читается следующим разом
    f.flush()
if mode == "oom":
    print("строка 1", file=sys.stderr)
    print("MemoryError: нет памяти", file=sys.stderr)
    sys.exit(3)
if mode == "fail":
    print("ValueError: плохой звук", file=sys.stderr)
    sys.exit(1)
if mode == "sleep":
    time.sleep(30)
if mode == "garbage":
    open(args["--out"], "w").write("не json")
    sys.exit(0)
words = [{"w": "да", "s": 0.1, "e": 0.3}]
open(args["--out"], "w", encoding="utf-8").write(json.dumps({"model": args["--model"], "words": words}))
"""

PARAKEET_W = b"parakeet-weights"
GIGAAM_W = b"gigaam-weights!"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def small(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, bytes]]:
    """Закрепление моделей на маленьких синтетических файлах: размер и sha256 — как у настоящего, только меньше."""
    content = {
        "parakeet": {"config.json": b"{}", "model.safetensors": PARAKEET_W},
        "gigaam": {"v4_rnnt_e2e_vocab.txt": b"a b", "v4_rnnt_encoder.onnx": GIGAAM_W},
        "gigaam-multi": {"config.json": b"{}", "multilingual_v2_rnnt_encoder.onnx.data": GIGAAM_W + b"m"},
    }
    files = {
        "parakeet": {"config.json": (2, None), "model.safetensors": (len(PARAKEET_W), _sha(PARAKEET_W))},
        "gigaam": {"v4_rnnt_e2e_vocab.txt": (3, None), "v4_rnnt_encoder.onnx": (len(GIGAAM_W), _sha(GIGAAM_W))},
        "gigaam-multi": {
            "config.json": (2, None),
            "multilingual_v2_rnnt_encoder.onnx.data": (len(GIGAAM_W) + 1, _sha(GIGAAM_W + b"m")),
        },
    }
    monkeypatch.setattr(rules, "MODEL_FILES", files)
    return content


def put(cache: Path, model: str, content: dict[str, dict[str, bytes]], *, flat: bool = False) -> Path:
    """Снимок как у Hugging Face: файлы в `blobs/<sha>`, в снимке — относительные ссылки на них (`flat` — сами
    файлы в снимке, как в старом кэше без ссылок)."""
    parts = rules.snapshot_parts(model)
    snap = cache.joinpath(*parts)
    snap.mkdir(parents=True, exist_ok=True)
    for name, data in content[model].items():
        if flat:
            (snap / name).write_bytes(data)
            continue
        blob = cache / parts[0] / "blobs" / _sha(data)
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(data)
        (snap / name).symlink_to(os.path.relpath(blob, snap))
    return snap


class ScriptAsr(MacAsr):
    def __init__(self, root: Path, script: Path, cache: Path) -> None:
        super().__init__(root, cache)
        self.script = script
        self.mode = ""
        self.commands: list[list[str]] = []

    def command(self, *args: str, cache: Path | None = None, offline: bool = True) -> list[str]:
        self.commands.append(super().command(*args, cache=cache, offline=offline))
        return [sys.executable, "-I", str(self.script), *args, *(["--mode", self.mode] if self.mode else [])]


@pytest.fixture
def asr(tmp_path: Path) -> ScriptAsr:
    script = tmp_path / "scripts" / "worker.py"
    script.parent.mkdir()
    script.write_text(FAKE_WORKER, encoding="utf-8")
    return ScriptAsr(tmp_path / "asr", script, tmp_path / "hub")


def run(asr: ScriptAsr, tmp_path: Path, mode: str = "", ctx: QuietCtx | None = None) -> dict[str, object]:
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"\0")
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    asr.mode = mode
    return asr.transcribe(audio, work, "parakeet", ctx or QuietCtx())


def test_transcribe_reads_progress_and_result(asr: ScriptAsr, tmp_path: Path) -> None:
    ctx = QuietCtx()
    got = run(asr, tmp_path, ctx=ctx)
    assert got == {"model": "parakeet", "words": [{"w": "да", "s": 0.1, "e": 0.3}]}
    assert ctx.labels == ["Расшифровываю на Mac: кусок 1 из 2"]  # «не json» и неполная строка пропущены
    [cmd] = asr.commands
    assert cmd[:3] == ["/usr/bin/nice", "-n", "19"]
    assert "HF_HUB_OFFLINE=1" in cmd and f"HF_HUB_CACHE={asr.cache}" in cmd
    assert not any(a.startswith("HF_HOME=") for a in cmd)  # в HF_HOME токен — процессу его не даём
    assert cmd[cmd.index("--vad-sha") + 1] == local_asr.VAD_SHA256
    assert cmd[cmd.index("--model-dir") + 1] == str(asr.snapshot("parakeet"))


def test_transcribe_takes_cache_from_marker(asr: ScriptAsr, tmp_path: Path) -> None:
    """Служба под launchd без переменных оболочки: кэш — тот, что записал `setup`."""
    asr.marker("parakeet").parent.mkdir(parents=True, exist_ok=True)
    asr.marker("parakeet").write_text(json.dumps({"cache": str(tmp_path / "other")}), encoding="utf-8")
    run(asr, tmp_path)
    [cmd] = asr.commands
    assert f"HF_HUB_CACHE={tmp_path / 'other'}" in cmd
    assert cmd[cmd.index("--model-dir") + 1].startswith(str(tmp_path / "other"))


def test_transcribe_out_of_memory(asr: ScriptAsr, tmp_path: Path) -> None:
    with pytest.raises(OutOfMemory) as err:
        run(asr, tmp_path, "oom")
    assert err.value.reason == "не хватило памяти"
    assert err.value.message.endswith("MemoryError: нет памяти")


def test_transcribe_failure_names_last_line(asr: ScriptAsr, tmp_path: Path) -> None:
    with pytest.raises(MTError) as err:
        run(asr, tmp_path, "fail")
    assert not isinstance(err.value, OutOfMemory)
    assert err.value.code == E.INTERNAL
    assert err.value.message.endswith("ValueError: плохой звук")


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


def test_ready_and_verify(tmp_path: Path, small: dict[str, dict[str, bytes]]) -> None:
    cache = tmp_path / "hub"
    a = MacAsr(tmp_path / "none", cache)
    assert "media-transcribe setup" in str(a.ready("parakeet"))
    assert "неизвестная модель" in str(a.ready("whisper"))
    a.python.parent.mkdir(parents=True)
    a.python.write_text("")
    assert a.ready("gigaam") == "модель gigaam не готова, запустите media-transcribe setup"
    snap = put(cache, "gigaam", small)
    a.marker("gigaam").write_text(json.dumps({"revision": "старая", "cache": str(cache)}))
    assert a.ready("gigaam") is not None  # отметка другой ревизии
    a.marker("gigaam").write_text(json.dumps({"revision": rules.MODEL_REPOS["gigaam"][1], "cache": str(cache)}))
    assert a.ready("gigaam") is None
    assert a.verify("gigaam") is None
    # битый blob того же размера: ready (дёшево) не видит, verify — видит
    blob = (snap / "v4_rnnt_encoder.onnx").resolve()
    blob.write_bytes(b"x" * len(GIGAAM_W))
    assert a.ready("gigaam") is None
    assert a.verify("gigaam") == "v4_rnnt_encoder.onnx: sha256 не совпал с закреплённым"
    st = blob.stat()
    known = {"v4_rnnt_encoder.onnx": [st.st_size, st.st_mtime_ns]}
    assert a.verify("gigaam", known=known) is None  # не менялся с отметки — не читается заново
    blob.write_bytes(b"x")
    assert a.ready("gigaam") is not None
    assert a.verify("gigaam", known=known) == f"v4_rnnt_encoder.onnx: 1 байт вместо {len(GIGAAM_W)}"
    (snap / "v4_rnnt_e2e_vocab.txt").unlink()
    assert a.verify("gigaam") == "нет файла v4_rnnt_e2e_vocab.txt"


def test_vad_asset_matches_hash() -> None:
    assert hashlib.sha256(local_asr.VAD.read_bytes()).hexdigest() == local_asr.VAD_SHA256
    assert (local_asr.ASSETS / "LICENSE").read_text(encoding="utf-8").startswith("MIT License")


def test_asr_root() -> None:
    assert asr_root({"MT_ASR": "/x"}) == Path("/x")
    assert asr_root({}) == Path.home() / ".local" / "share" / "media-transcribe"


def test_hub_cache_order() -> None:
    """Тот же порядок, что у huggingface_hub: HF_HUB_CACHE, HUGGINGFACE_HUB_CACHE, HF_HOME/hub, XDG_CACHE_HOME."""
    full = {"HF_HUB_CACHE": "/a", "HUGGINGFACE_HUB_CACHE": "/b", "HF_HOME": "/c", "XDG_CACHE_HOME": "/d"}
    assert hub_cache(full) == Path("/a")
    assert hub_cache({**full, "HF_HUB_CACHE": ""}) == Path("/b")
    assert hub_cache({"HF_HOME": "/c", "XDG_CACHE_HOME": "/d"}) == Path("/c/hub")
    assert hub_cache({"XDG_CACHE_HOME": "/d"}) == Path("/d/huggingface/hub")
    assert hub_cache({}) == Path.home() / ".cache" / "huggingface" / "hub"
    assert hub_cache({"HF_HOME": "~/hf"}) == Path.home() / "hf" / "hub"


VM_STAT = "Mach Virtual Memory Statistics: (page size of 4096 bytes)\nPages free: 10.\nPages inactive: 20.\n" + (
    "Pages speculative: 5.\n"
)


def test_memory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[list[str]] = []
    answers = {"vm_stat": (0, VM_STAT), "sysctl": (0, "17179869184\n2\n")}

    def call(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        code, out = answers[Path(cmd[0]).name]
        return subprocess.CompletedProcess(cmd, code, out, "")

    monkeypatch.setattr(proc, "call", call)
    a = MacAsr(tmp_path)
    assert a.memory() == engine.Memory(35 * 4096, 17179869184, 2)
    assert ["/usr/sbin/sysctl", "-n", "hw.memsize", "kern.memorystatus_vm_pressure_level"] in seen
    answers["vm_stat"] = (1, VM_STAT)
    assert a.memory().available is None  # код не 0 — неизвестно, а не цифры из вывода

    def boom(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(proc, "call", boom)
    assert a.memory() == engine.Memory(None, None, None)


# --- setup ---


class Recorder:
    """Вместо программ `setup`: окружение «ставится», `fetch` кладёт снимок в кэш (как snapshot_download)."""

    def __init__(self, cache: Path, content: dict[str, dict[str, bytes]]) -> None:
        self.cmds: list[list[str]] = []
        self.fail: str | None = None
        self.cache = cache
        self.content = content

    def __call__(self, cmd: list[str], timeout: float, what: str) -> None:
        self.cmds.append(cmd)
        if self.fail and self.fail in what:
            raise MTError(E.INTERNAL, f"{what}: код 1 (вывод выше)")
        if cmd[1:2] == ["venv"]:
            py = Path(cmd[-1]) / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("")
        if "fetch" in cmd:
            model = cmd[cmd.index("--model") + 1]
            snap = self.cache.joinpath(*rules.snapshot_parts(model))
            if snap.exists():
                for f in snap.iterdir():
                    f.unlink()
            put(self.cache, model, self.content)


def steps(rec: Recorder) -> list[str]:
    """Какие программы позвал setup: venv, pip, fetch <модель>, prepare <модель>."""
    out: list[str] = []
    for c in rec.cmds:
        if c[1:2] in (["venv"], ["pip"]):
            out.append(c[1])
        else:
            i = next(i for i, a in enumerate(c) if a in ("fetch", "prepare"))
            out.append(f"{c[i]} {c[c.index('--model') + 1]}")
    return out


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, small: dict[str, dict[str, bytes]]) -> Recorder:
    r = Recorder(tmp_path / "hub", small)
    monkeypatch.setattr(asr_setup, "_visible", r)
    monkeypatch.setattr(asr_setup, "_uv", lambda: "/bin/uv")
    monkeypatch.setattr(rules, "TINYASR_CLI_SHA256", None)  # TinyASR в наборе по умолчанию — tests/test_tinyasr.py
    return r


def test_setup_installs_then_is_idempotent(tmp_path: Path, rec: Recorder) -> None:
    a = MacAsr(tmp_path / "asr", rec.cache)
    said: list[str] = []
    got = asr_setup.setup(a, ["parakeet"], said.append)
    assert steps(rec) == ["venv", "pip", "fetch parakeet", "prepare parakeet"]
    venv, pip, fetch, prepare = rec.cmds
    assert venv == ["/bin/uv", "venv", "--allow-existing", "--python", "3.12", str(a.venv)]
    assert pip[:5] == ["/bin/uv", "pip", "install", "--python", str(a.python)]
    assert "parakeet-mlx==0.8.2" in pip and "onnx-asr[cpu,hub]==0.13.0" in pip
    assert "HF_HUB_OFFLINE=1" not in fetch and "--force" not in fetch  # скачивание — с сетью
    assert f"HF_HUB_CACHE={rec.cache}" in fetch
    assert "HF_HUB_OFFLINE=1" in prepare  # проверка загрузки — без сети
    assert prepare[prepare.index("--model-dir") + 1] == str(a.snapshot("parakeet", rec.cache))
    assert got["installed"] is True and got["cache"] == str(rec.cache)
    assert got["models"] == [{"model": "parakeet", "dir": str(a.snapshot("parakeet", rec.cache)), "downloaded": True,
                              "moved": False, "bytes": 2 + len(PARAKEET_W)}]  # fmt: skip
    assert a.ready("parakeet") is None
    mark = json.loads(a.marker("parakeet").read_text())
    assert (mark["revision"], mark["cache"]) == (rules.MODEL_REPOS["parakeet"][1], str(rec.cache))
    rec.cmds.clear()
    again = asr_setup.setup(a, ["parakeet"], said.append)
    assert again["installed"] is False
    assert steps(rec) == ["prepare parakeet"]  # веса не качаются: «модель уже есть»
    assert f"модель уже есть: {a.snapshot('parakeet', rec.cache)}, не скачиваю" in said
    # Без --model — все: окружение уже стоит, Parakeet есть — качаются только GigaAM v4 и Multilingual.
    rec.cmds.clear()
    asr_setup.setup(a, [], said.append)
    assert steps(rec) == [
        "prepare parakeet", "fetch gigaam", "prepare gigaam",
    ]  # fmt: skip
    assert said[-1].startswith("Готово")


def test_setup_finds_model_of_another_program(
    tmp_path: Path, rec: Recorder, small: dict[str, dict[str, bytes]]
) -> None:
    """Та же ревизия уже в общем кэше (её скачала другая программа) — не качается, отметка указывает на неё."""
    put(rec.cache, "gigaam", small)
    a = MacAsr(tmp_path / "asr", rec.cache)
    got = asr_setup.setup(a, ["gigaam"], lambda _: None)
    assert steps(rec) == ["venv", "pip", "prepare gigaam"]
    assert got["models"][0]["downloaded"] is False  # type: ignore[index]
    assert a.ready("gigaam") is None


def test_setup_redownloads_broken_snapshot(tmp_path: Path, rec: Recorder, small: dict[str, dict[str, bytes]]) -> None:
    snap = put(rec.cache, "gigaam", small)
    (snap / "v4_rnnt_encoder.onnx").resolve().write_bytes(b"y" * len(GIGAAM_W))  # битый blob того же размера
    a = MacAsr(tmp_path / "asr", rec.cache)
    asr_setup.setup(a, ["gigaam"], lambda _: None)
    fetch = rec.cmds[2]
    assert "fetch" in fetch and "--force" in fetch
    assert a.verify("gigaam") is None


def test_setup_moves_old_weights_without_copy(
    tmp_path: Path, rec: Recorder, small: dict[str, dict[str, bytes]]
) -> None:
    """Свои веса до 25.12.2026 (`<MT_ASR>/models/hub`) переезжают в общий кэш переименованием, старая папка — удаляется
    после сверки sha256; скачивания нет."""
    a = MacAsr(tmp_path / "asr", rec.cache)
    old = put(a.old_models / "hub", "parakeet", small)
    weights = (old / "model.safetensors").resolve()
    inode = weights.stat().st_ino
    (a.old_models / "hub" / "version.txt").write_text("1")  # чужой для снимка файл старой папки — тоже наш
    said: list[str] = []
    got = asr_setup.setup(a, ["parakeet"], said.append)
    assert steps(rec) == ["venv", "pip", "prepare parakeet"]
    moved = (a.snapshot("parakeet", rec.cache) / "model.safetensors").resolve()
    assert moved.stat().st_ino == inode  # тот же файл, а не копия
    assert moved.parent.name == "blobs" and (a.snapshot("parakeet", rec.cache) / "model.safetensors").is_symlink()
    assert not a.old_models.exists()
    sizes = got["sizes"]
    assert isinstance(sizes, dict)
    assert sizes["old_before"] == 2 + len(PARAKEET_W) + 1
    assert sizes["old_after"] == 0 and sizes["old_removed"] == 1  # перенесённое не удалялось: удалён только version.txt
    assert sizes["shared"] == 2 + len(PARAKEET_W)
    assert any(line.startswith("Удалил старую папку моделей") for line in said)


def test_setup_keeps_old_folder_until_every_model_is_shared(
    tmp_path: Path, rec: Recorder, small: dict[str, dict[str, bytes]]
) -> None:
    a = MacAsr(tmp_path / "asr", rec.cache)
    put(a.old_models / "hub", "parakeet", small)
    put(a.old_models / "hub", "gigaam", small)
    said: list[str] = []
    asr_setup.setup(a, ["gigaam"], said.append)
    assert a.old_models.is_dir()  # parakeet из старой папки ещё не в общем кэше: папку не трогаем
    assert any("пока не удаляю: parakeet" in line for line in said)
    asr_setup.setup(a, ["parakeet"], said.append)
    assert not a.old_models.exists()


def test_setup_broken_old_copy_is_not_moved(tmp_path: Path, rec: Recorder, small: dict[str, dict[str, bytes]]) -> None:
    """Старая копия не сошлась по sha256 — не переносится: веса качаются, старая папка уходит после сверки общей."""
    a = MacAsr(tmp_path / "asr", rec.cache)
    old = put(a.old_models / "hub", "parakeet", small, flat=True)
    (old / "model.safetensors").write_bytes(b"z" * len(PARAKEET_W))
    said: list[str] = []
    asr_setup.setup(a, ["parakeet"], said.append)
    assert steps(rec) == ["venv", "pip", "fetch parakeet", "prepare parakeet"]
    assert not any(line.startswith("Перенёс") for line in said)  # битое в общий кэш не переносится
    assert "--force" not in rec.cmds[2]  # в общем кэше не было битого — обычная загрузка
    assert a.verify("parakeet", rec.cache) is None
    assert not a.old_models.exists()


def test_setup_replaces_partial_shared_entry(tmp_path: Path, rec: Recorder, small: dict[str, dict[str, bytes]]) -> None:
    """В общем кэше от прерванной загрузки — ссылка снимка на неполный blob: его место занимает целый файл старой
    копии, лишнего не создаётся, чужие файлы кэша на месте."""
    a = MacAsr(tmp_path / "asr", rec.cache)
    put(a.old_models / "hub", "parakeet", small)
    snap = put(rec.cache, "parakeet", small)
    blob = (snap / "model.safetensors").resolve()
    blob.write_bytes(b"part")
    other = rec.cache / "models--x--y" / "blobs" / "abc"
    other.parent.mkdir(parents=True)
    other.write_bytes("чужое".encode())
    asr_setup.setup(a, ["parakeet"], lambda _: None)
    assert steps(rec) == ["venv", "pip", "prepare parakeet"]
    assert blob.read_bytes() == PARAKEET_W and (snap / "model.safetensors").resolve() == blob
    assert other.read_bytes() == "чужое".encode()


def test_setup_failure_leaves_no_marker(tmp_path: Path, rec: Recorder) -> None:
    a = MacAsr(tmp_path / "asr", rec.cache)
    rec.fail = "модель"
    with pytest.raises(MTError):
        asr_setup.setup(a, ["parakeet"], lambda _: None)
    assert not a.marker("parakeet").exists()
    assert a.ready("parakeet") is not None


def test_setup_download_mismatch_is_error(tmp_path: Path, rec: Recorder, small: dict[str, dict[str, bytes]]) -> None:
    small["gigaam"]["v4_rnnt_encoder.onnx"] = b"q" * len(GIGAAM_W)  # «скачалось» не то
    a = MacAsr(tmp_path / "asr", rec.cache)
    with pytest.raises(MTError) as err:
        asr_setup.setup(a, ["gigaam"], lambda _: None)
    assert "не сошлась с закреплённой" in err.value.message
    assert not a.marker("gigaam").exists()


def test_setup_checks_disk_and_model(tmp_path: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    a = MacAsr(tmp_path / "asr", rec.cache)
    with pytest.raises(MTError) as err:
        asr_setup.setup(a, ["whisper"], lambda _: None)
    assert err.value.code == E.BAD_REQUEST
    monkeypatch.setattr(asr_setup, "_free", lambda p: 1 << 20)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    with pytest.raises(MTError) as err:
        asr_setup.setup(a, ["parakeet"], lambda _: None)
    assert err.value.code == E.DISK_FULL
    assert rec.cmds == []


def test_tree_and_snapshot_bytes(tmp_path: Path, small: dict[str, dict[str, bytes]]) -> None:
    """Ссылки снимка не считаются дважды: blob — где лежит сам файл (`du` по папке модели ссылки не считает)."""
    snap = put(tmp_path / "hub", "parakeet", small)
    assert asr_setup.tree_bytes(tmp_path / "hub") == 2 + len(PARAKEET_W)
    assert asr_setup.snapshot_bytes(snap, "parakeet") == 2 + len(PARAKEET_W)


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


def test_transcribe_passes_hotwords(asr: ScriptAsr, tmp_path: Path) -> None:
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"\0")
    work = tmp_path / "work"
    work.mkdir()
    asr.transcribe(audio, work, "parakeet", QuietCtx(), ["Kubernetes", "Claude Code"])
    run(asr, tmp_path)  # без терминов — флагов нет
    with_terms, plain = asr.commands
    assert with_terms[with_terms.index("--vad-sha") + 2 :] == [
        "--lang", "ru", "--hotword", "Kubernetes", "--hotword", "Claude Code",
    ]  # fmt: skip
    assert "--hotword" not in plain
