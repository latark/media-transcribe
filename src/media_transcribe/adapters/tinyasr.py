"""TinyASR на Mac (docs/adr/0010, docs/architecture.md, «Движок расшифровки»): бинарь `tinyasr-cli` и пакеты языков.

Бинарь — под GPL-3.0 (`tinyasr-cli/`), поэтому это отдельный процесс: программа его не линкует, а запускает и читает
файл с результатом. Лежит всё в `<MT_ASR>/tinyasr`:
- `bin/tinyasr-cli` — из GitHub Release с закреплённой версией и sha256 (`core/local_asr.TINYASR_CLI_*`) или собранный
  на месте (`setup --build-tinyasr`);
- `<ревизия>/*.tzf`, `silero_vad.onnx` — распакованные пакеты: в общем кэше Hugging Face они лежат сжатыми (`.gz`),
  бинарь читает несжатые. В кэш распакованное не пишется.

Вход бинаря — wav 16 кГц моно: звук задания перекодирует ffmpeg. Итог и ход — тот же формат, что у
`asr_worker.py`.
"""

import gzip
import hashlib
import os
import shutil
import urllib.error
import urllib.request
import wave
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, cast

from ..core import errors as E
from ..core import local_asr as rules
from ..core.errors import MTError
from .common import ssl_context

MODEL: Final = "tinyasr"
DOWNLOAD_TIMEOUT: Final = 120.0
DOWNLOAD_LIMIT: Final = 64 << 20  # бинарь — единицы МБ: больше — не то
BUILD_TIMEOUT: Final = 3600.0
PROBE_TIMEOUT: Final = 300.0
CARGO_PLACE: Final = Path.home() / ".cargo" / "bin" / "cargo"
# Папка исходников рядом с пакетом (`uv run`, `uv tool install -e`); у копии пакета её нет — сборка из git по тегу.
SOURCES: Final = Path(__file__).resolve().parents[3] / "tinyasr-cli"

type Run = Callable[[list[str], float, str], None]


def home(root: Path) -> Path:
    return root / MODEL


def binary(root: Path) -> Path:
    return home(root) / "bin" / "tinyasr-cli"


def unpacked(root: Path, name: str) -> Path:
    """Распакованный файл репозитория модели (`models/en-ru-uk.tzf.gz` → `<ревизия>/en-ru-uk.tzf`)."""
    revision = rules.MODEL_REPOS[MODEL][1]
    return home(root) / revision / Path(name).name.removesuffix(".gz")


def unpack(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    with gzip.open(source, "rb") as src, part.open("wb") as out:
        shutil.copyfileobj(src, out, 1 << 20)
    part.replace(dest)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def installed(root: Path, mark: object) -> bool:
    """Бинарь на месте и той версии, что закреплена (`mark` — поле `cli` отметки `setup`)."""
    if not isinstance(mark, dict):
        return False
    return cast("dict[str, object]", mark).get("version") == rules.TINYASR_CLI_VERSION and binary(root).is_file()


def wav_command(audio: Path, dest: Path) -> list[str]:
    """Звук задания → wav 16 кГц моно PCM 16 бит, с низким приоритетом."""
    return ["/usr/bin/nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(audio),
            "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dest)]  # fmt: skip


def command(  # noqa: PLR0913 — это аргументы командной строки бинаря
    root: Path, *, pack: str, lang: str, audio: Path, out: Path, progress: Path | None, hotwords: Sequence[str] = ()
) -> list[str]:
    return [
        "/usr/bin/nice", "-n", "19", str(binary(root)),
        "--model", str(unpacked(root, rules.tinyasr_file(pack))), "--vad", str(unpacked(root, rules.TINYASR_VAD)),
        "--lang", lang, "--audio", str(audio), "--out", str(out),
        *(["--progress", str(progress)] if progress else []),
        *(arg for term in hotwords for arg in ("--hotword", term)),
    ]  # fmt: skip


def probe(root: Path, pack: str, run: Run) -> None:
    """Пакет грузится и проходит секунду тишины."""
    lang = next(code for code, name in rules.TINYASR_PACK_OF.items() if name == pack)
    silence, out = home(root) / "probe.wav", home(root) / "probe.json"
    with wave.open(str(silence), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(bytes(32000))
    try:
        run(command(root, pack=pack, lang=lang, audio=silence, out=out, progress=None), PROBE_TIMEOUT,
            f"проверка пакета TinyASR {pack}")  # fmt: skip
    finally:
        silence.unlink(missing_ok=True)
        out.unlink(missing_ok=True)


def download(root: Path) -> None:
    """Бинарь из релиза: сначала сверка sha256, потом на место."""
    want = rules.TINYASR_CLI_SHA256
    if want is None:
        raise MTError(E.UNAVAILABLE, f"релиз tinyasr-cli {rules.TINYASR_CLI_VERSION} ещё не закреплён: соберите "
                      "из исходников — media-transcribe setup --build-tinyasr (нужен Rust)")  # fmt: skip
    req = urllib.request.Request(rules.TINYASR_CLI_URL, headers={"User-Agent": "media-transcribe"})
    try:
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT, context=ssl_context()) as r:
            data = r.read(DOWNLOAD_LIMIT + 1)
    except (OSError, urllib.error.URLError) as exc:
        raise MTError(E.NETWORK, f"tinyasr-cli не скачался ({rules.TINYASR_CLI_URL}): {exc}") from None
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise MTError(E.INTERNAL, f"tinyasr-cli: sha256 {got} не совпал с закреплённым {want}")
    dest = binary(root)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(data)
    part.chmod(0o755)
    part.replace(dest)


def build(root: Path, run: Run) -> None:
    """Сборка на этом Mac: из папки `tinyasr-cli/` рядом с пакетом, а без неё — из git по тегу версии."""
    cargo = shutil.which("cargo") or (str(CARGO_PLACE) if os.access(CARGO_PLACE, os.X_OK) else None)
    if cargo is None:
        raise MTError(E.UNAVAILABLE, "для сборки tinyasr-cli нужен Rust (https://rustup.rs), затем setup ещё раз")
    target = home(root) / "build"
    binary(root).parent.mkdir(parents=True, exist_ok=True)
    if (SOURCES / "Cargo.toml").is_file():
        run([cargo, "build", "--release", "--locked", "--manifest-path", str(SOURCES / "Cargo.toml"),
             "--target-dir", str(target)], BUILD_TIMEOUT, "cargo build tinyasr-cli")  # fmt: skip
        shutil.copy2(target / "release" / "tinyasr-cli", binary(root))
    else:
        run([cargo, "install", "--git", rules.TINYASR_CLI_REPO, "--tag", rules.TINYASR_CLI_TAG, "--locked", "--force",
             "--root", str(home(root)), "--target-dir", str(target), "tinyasr-cli"], BUILD_TIMEOUT,
            "cargo install tinyasr-cli")  # fmt: skip
