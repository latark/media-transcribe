"""TinyASR (adapters/tinyasr.py, adapters/local_asr.py, `setup`): без модели и без сети — вместо бинаря короткий
скрипт, веса — синтетические `.gz`, скачивание подменено."""

import gzip
import hashlib
import io
import sys
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import cast

import pytest
from fakes import QuietCtx

from media_transcribe.adapters import asr_setup, tinyasr
from media_transcribe.adapters.local_asr import MacAsr
from media_transcribe.core import errors as E
from media_transcribe.core import local_asr as rules
from media_transcribe.core.errors import MTError, OutOfMemory

BINARY = f"""#!{sys.executable}
import json, sys
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
if args["--lang"] == "uk":
    print("memory allocation of 1 bytes failed", file=sys.stderr)
    sys.exit(3)
if "--progress" in args:
    with open(args["--progress"], "a", encoding="utf-8") as f:
        f.write(json.dumps({{"progress": 0.5, "label": "Расшифровываю на Mac: 50 %"}}) + "\\n")
words = [{{"w": "да", "s": 0.1, "e": 0.3}}]
open(args["--out"], "w", encoding="utf-8").write(json.dumps({{"model": "tinyasr", "words": words, "argv": sys.argv}}))
"""


def _gz(data: bytes) -> bytes:
    return gzip.compress(data, mtime=0)


def _pin(data: bytes) -> tuple[int, str]:
    return len(data), hashlib.sha256(data).hexdigest()


FILES = {
    rules.tinyasr_file("en-es-it-pt"): _gz(b"en pack"),
    rules.tinyasr_file("en-ru-uk"): _gz(b"ru pack"),
    rules.tinyasr_file("fr-de"): _gz(b"de pack"),
    rules.TINYASR_VAD: _gz(b"vad"),
}
DEFAULT = tuple(n for n in FILES if n != rules.tinyasr_file("fr-de"))


class FakeWorker(MacAsr):
    """`fetch` кладёт файлы в кэш (как snapshot_download); всё остальное — настоящие программы теста."""

    def __init__(self, root: Path, cache: Path, *, spoil: bool = False) -> None:
        super().__init__(root, cache)
        self.spoil = spoil
        self.fetched: list[str] = []

    def command(self, *args: str, cache: Path | None = None, offline: bool = True) -> list[str]:
        if args[0] != "fetch":
            return super().command(*args, cache=cache, offline=offline)
        assert not offline
        name = args[args.index("--file") + 1]
        self.fetched.append(name)
        dest = self.snapshot("tinyasr", cache) / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x" if self.spoil else FILES[name])
        return ["/usr/bin/true"]


def _copy_wav(audio: Path, dest: Path) -> list[str]:
    return ["/bin/cp", str(audio), str(dest)]


@pytest.fixture(autouse=True)
def small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "MODEL_FILES", {**rules.MODEL_FILES, "tinyasr": {n: _pin(FILES[n]) for n in DEFAULT}})
    monkeypatch.setattr(rules, "TINYASR_PACKS", {**rules.TINYASR_PACKS, "fr-de": _pin(FILES["models/fr-de.tzf.gz"])})
    monkeypatch.setattr(tinyasr, "wav_command", _copy_wav)


def install(asr: MacAsr) -> None:
    """Готовая TinyASR: бинарь-скрипт и распакованные пакеты по умолчанию."""
    path = tinyasr.binary(asr.root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(BINARY, encoding="utf-8")
    path.chmod(0o755)
    for name in DEFAULT:
        unpacked = tinyasr.unpacked(asr.root, name)
        unpacked.parent.mkdir(parents=True, exist_ok=True)
        unpacked.write_bytes(gzip.decompress(FILES[name]))


def recognize(
    asr: MacAsr, tmp_path: Path, lang: str, hotwords: tuple[str, ...] = ()
) -> tuple[dict[str, object], list[str]]:
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"\0")
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    ctx = QuietCtx()
    got = asr.transcribe(audio, work, "tinyasr", ctx, hotwords, lang)
    return dict(got), [str(label) for label in ctx.labels]


def test_transcribe_runs_binary_with_pack_terms_and_progress(tmp_path: Path) -> None:
    asr = FakeWorker(tmp_path / "asr", tmp_path / "hub")
    install(asr)
    got, labels = recognize(asr, tmp_path, "ru", ("Claude Code", "--x"))
    argv = cast("list[str]", got["argv"])
    assert argv[argv.index("--model") + 1].endswith("en-ru-uk.tzf")
    assert argv[argv.index("--vad") + 1].endswith("silero_vad.onnx")
    assert argv[argv.index("--lang") + 1] == "ru"
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--hotword"] == ["Claude Code", "--x"]
    assert got["words"] == [{"w": "да", "s": 0.1, "e": 0.3}] and "Расшифровываю на Mac: 50 %" in labels
    assert asr.fetched == []


def test_pack_of_another_language_is_downloaded_once(tmp_path: Path) -> None:
    asr = FakeWorker(tmp_path / "asr", tmp_path / "hub")
    install(asr)
    _, labels = recognize(asr, tmp_path, "de")
    assert asr.fetched == ["models/fr-de.tzf.gz"] and "Скачиваю пакет языка TinyASR fr-de" in labels
    assert tinyasr.unpacked(asr.root, "models/fr-de.tzf.gz").read_bytes() == b"de pack"
    recognize(asr, tmp_path, "de")
    assert len(asr.fetched) == 1


def test_broken_download_is_not_unpacked(tmp_path: Path) -> None:
    asr = FakeWorker(tmp_path / "asr", tmp_path / "hub", spoil=True)
    install(asr)
    with pytest.raises(MTError):
        recognize(asr, tmp_path, "de")
    assert not tinyasr.unpacked(asr.root, "models/fr-de.tzf.gz").exists()


def test_binary_failures(tmp_path: Path) -> None:
    asr = FakeWorker(tmp_path / "asr", tmp_path / "hub")
    install(asr)
    with pytest.raises(OutOfMemory):
        recognize(asr, tmp_path, "uk")
    tinyasr.binary(asr.root).write_bytes(b"\0\1 not a program")
    with pytest.raises(MTError) as err:
        recognize(asr, tmp_path, "ru")
    assert err.value.code == E.INTERNAL


def _cargo(_: str) -> str:
    return "/bin/cargo"


def _no_cargo(_: str) -> None:
    return None


def _nothing(cmd: list[str], timeout: float, what: str) -> None:
    pass


class Programs:
    """Вместо программ `setup`: окружение «ставится», cargo «собирает», проверка пакета проходит."""

    def __init__(self) -> None:
        self.cmds: list[list[str]] = []

    def __call__(self, cmd: list[str], timeout: float, what: str) -> None:
        self.cmds.append(cmd)
        if cmd[1:2] == ["venv"]:
            py = Path(cmd[-1]) / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("")
        if cmd[1:2] == ["build"]:
            built = Path(cmd[cmd.index("--target-dir") + 1]) / "release" / "tinyasr-cli"
            built.parent.mkdir(parents=True, exist_ok=True)
            built.write_bytes(b"built")


@pytest.fixture
def programs(monkeypatch: pytest.MonkeyPatch) -> Programs:
    run = Programs()
    monkeypatch.setattr(asr_setup, "_visible", run)
    monkeypatch.setattr(asr_setup, "find_uv", lambda: "/bin/uv")
    monkeypatch.setattr(tinyasr.shutil, "which", _cargo)
    return run


def release(monkeypatch: pytest.MonkeyPatch, data: bytes, want: str | None = None) -> list[str]:
    urls: list[str] = []

    def urlopen(req: urllib.request.Request, **_: object) -> io.BytesIO:
        urls.append(req.full_url)
        return io.BytesIO(data)

    monkeypatch.setattr(rules, "TINYASR_CLI_SHA256", want or hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(tinyasr.urllib.request, "urlopen", urlopen)
    return urls


def test_setup_downloads_checks_and_keeps_binary(
    tmp_path: Path, programs: Programs, monkeypatch: pytest.MonkeyPatch
) -> None:
    asr = FakeWorker(tmp_path / "asr", tmp_path / "hub")
    for name in DEFAULT:  # веса «уже есть»: их скачивание проверяют тесты остальных моделей
        dest = asr.snapshot("tinyasr", asr.cache) / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(FILES[name])
    urls = release(monkeypatch, b"binary")
    asr_setup.setup(asr, ["tinyasr"], lambda _: None)
    assert urls == [rules.TINYASR_CLI_URL] and tinyasr.binary(asr.root).read_bytes() == b"binary"
    assert asr.ready("tinyasr") is None
    assert asr.mark("tinyasr")["cli"]["source"] == "release"  # pyright: ignore[reportIndexIssue]
    probes = [c for c in programs.cmds if str(tinyasr.binary(asr.root)) in c]
    assert len(probes) == len(rules.TINYASR_DEFAULT_PACKS)
    asr_setup.setup(asr, ["tinyasr"], lambda _: None)
    assert len(urls) == 1  # тот же бинарь второй раз не качается
    asr_setup.setup(asr, ["tinyasr"], lambda _: None, build=True)
    assert tinyasr.binary(asr.root).read_bytes() == b"built"
    assert asr.mark("tinyasr")["cli"]["source"] == "build"  # pyright: ignore[reportIndexIssue]
    monkeypatch.setattr(rules, "TINYASR_CLI_VERSION", "9.9.9")
    assert asr.ready("tinyasr") is not None  # закреплена другая версия — нужен setup


def test_download_rejects_wrong_hash_and_reports_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    release(monkeypatch, b"evil", want="0" * 64)
    with pytest.raises(MTError, match="sha256"):
        tinyasr.download(tmp_path)
    assert not tinyasr.binary(tmp_path).exists()

    def offline(*_: object, **__: object) -> None:
        raise urllib.error.URLError("нет сети")

    monkeypatch.setattr(tinyasr.urllib.request, "urlopen", offline)
    with pytest.raises(MTError) as err:
        tinyasr.download(tmp_path)
    assert err.value.code == E.NETWORK


def test_unpublished_release(tmp_path: Path, programs: Programs, monkeypatch: pytest.MonkeyPatch) -> None:
    """Релиз ещё не закреплён: названную TinyASR `setup` не ставит молча, а в наборе по умолчанию пропускает."""
    monkeypatch.setattr(rules, "TINYASR_CLI_SHA256", None)
    monkeypatch.setattr(rules, "MODEL_FILES", {**rules.MODEL_FILES, "parakeet": {}, "gigaam": {}})
    asr = FakeWorker(tmp_path / "asr", tmp_path / "hub")
    with pytest.raises(MTError, match="--build-tinyasr"):
        asr_setup.setup(asr, ["tinyasr"], lambda _: None)
    said: list[str] = []
    got = asr_setup.setup(asr, [], said.append)
    assert [m["model"] for m in got["models"]] == ["parakeet", "gigaam"]  # pyright: ignore
    assert any("TinyASR не поставлена" in line for line in said)


def test_build_without_sources_takes_git_tag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tinyasr, "SOURCES", tmp_path / "none")
    monkeypatch.setattr(tinyasr.shutil, "which", _cargo)
    run = Programs()
    tinyasr.build(tmp_path, run)
    cmds = run.cmds
    assert cmds[0][:2] == ["/bin/cargo", "install"] and rules.TINYASR_CLI_TAG in cmds[0] and "--locked" in cmds[0]
    monkeypatch.setattr(tinyasr.shutil, "which", _no_cargo)
    monkeypatch.setattr(tinyasr, "CARGO_PLACE", tmp_path / "no-cargo")
    with pytest.raises(MTError, match="Rust"):
        tinyasr.build(tmp_path, _nothing)


def test_probe_uses_a_language_of_the_pack(tmp_path: Path) -> None:
    seen: list[tuple[str, int]] = []

    def run(cmd: list[str], timeout: float, what: str) -> None:
        with wave.open(cmd[cmd.index("--audio") + 1], "rb") as w:
            seen.append((cmd[cmd.index("--lang") + 1], w.getframerate()))

    tinyasr.home(tmp_path).mkdir(parents=True)
    for pack in rules.TINYASR_DEFAULT_PACKS:
        tinyasr.probe(tmp_path, pack, run)
    assert [rules.TINYASR_PACK_OF[lang] for lang, _ in seen] == list(rules.TINYASR_DEFAULT_PACKS)
    assert {rate for _, rate in seen} == {16000}
