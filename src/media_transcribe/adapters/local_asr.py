"""Порт `LocalAsr`: расшифровка на Mac отдельным процессом (ADR 0009, docs/architecture.md, «Движок расшифровки»).

Где что лежит:
- корень `MT_ASR` (по умолчанию `~/.local/share/media-transcribe`, `asr_root`): `asr-venv/` — окружение Python 3.12
  с моделями (`parakeet-mlx`, `onnx-asr`, `onnxruntime`), ставит `setup` (`adapters/asr_setup.py`); у программы
  своих тяжёлых зависимостей нет; `ready-<модель>.json` — отметка `setup`: какой кэш, ревизия и файлы сверены;
- веса — в общем кэше Hugging Face (`hub_cache`: `HF_HUB_CACHE`, `HF_HOME/hub`, иначе `~/.cache/huggingface/hub`),
  ревизия закреплена (`core/local_asr.MODEL_REPOS`, `MODEL_FILES`): та же модель другой программы второй раз не
  качается. У службы под launchd переменных оболочки нет, поэтому кэш берётся из отметки `setup`. Процессу
  задаётся только `HF_HUB_CACHE` (не `HF_HOME`: там токен) и `HF_HUB_OFFLINE=1` — в работе сеть не нужна.

Готовность (`ready`) — дёшево, без чтения весов: отметка той же ревизии и файлы снимка на месте с размером из
закрепления. Полная сверка sha256 (`verify`) — в `setup` и `doctor`; повторно файл читается, только если его размер
или время изменения разошлись с отметкой.

TinyASR считает не этот процесс, а бинарь `tinyasr-cli` (`adapters/tinyasr.py`): отметка `setup` хранит и его версию
(`cli`), пакет языка, которого ещё нет, скачивается перед расшифровкой задания — это единственный выход в сеть.

Процесс (`adapters/asr_worker.py`) идёт через `proc.run` — своя группа процессов, отмена и пауза его гасят — с
`nice -n 19`: расшифровка не мешает остальной работе Mac. Ход процесс пишет строками JSON в файл, шаг читает новые
строки на каждом опросе. Упал от нехватки памяти (`engine.out_of_memory`) — `OutOfMemory`: шаг решит, повторить ли
на GigaAM. Детектор речи Silero VAD v6.3 лежит в пакете (`assets/silero-vad`, лицензия MIT) и сверяется по sha256
перед загрузкой. Память (`memory`) — `vm_stat` (свободные, неактивные, спекулятивные страницы) и `sysctl`
(`hw.memsize`, `kern.memorystatus_vm_pressure_level`).
"""

import hashlib
import json
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final, cast

from ..app.ports import JSON, StepContext
from ..core import engine
from ..core import errors as E
from ..core import local_asr as rules
from ..core.errors import MTError, OutOfMemory
from . import proc, tinyasr

WORKER: Final = Path(__file__).with_name("asr_worker.py")
ASSETS: Final = Path(__file__).resolve().parent.parent / "assets" / "silero-vad"
VAD: Final = ASSETS / "silero_vad.onnx"
VAD_SHA256: Final = "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31"  # Silero VAD v6.3
# Предел процесса: час звука у Parakeet — ~6 мин, у GigaAM — ~18 мин (замер 25.12.2026); запас на долгие записи и
# медленный Mac. Предел — от сбоя, который повис бы навсегда, а не от длинной записи.
TIMEOUT: Final = 12 * 3600.0
MEMORY_TIMEOUT: Final = 10.0
NOT_READY: Final = "модель {model} не готова, запустите media-transcribe setup"


def asr_root(env: Mapping[str, str] | None = None) -> Path:
    e = os.environ if env is None else env
    return Path(e["MT_ASR"]) if e.get("MT_ASR") else Path.home() / ".local" / "share" / "media-transcribe"


def hub_cache(env: Mapping[str, str] | None = None) -> Path:
    """Общий кэш Hugging Face — в том же порядке, что у `huggingface_hub` (`constants.py`): `HF_HUB_CACHE`,
    `HUGGINGFACE_HUB_CACHE`, `HF_HOME/hub`, `XDG_CACHE_HOME/huggingface/hub`, `~/.cache/huggingface/hub`."""
    e = os.environ if env is None else env

    def path(v: str) -> Path:
        return Path(os.path.expandvars(v)).expanduser()

    for key in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE"):
        if e.get(key):
            return path(e[key])
    if e.get("HF_HOME"):
        return path(e["HF_HOME"]) / "hub"
    base = path(e["XDG_CACHE_HOME"]) if e.get("XDG_CACHE_HOME") else Path.home() / ".cache"
    return base / "huggingface" / "hub"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(8 << 20):
            h.update(chunk)
    return h.hexdigest()


class MacAsr:
    """Расшифровка на этом Mac. `root` — корень `MT_ASR`; `cache` — общий кэш Hugging Face для `setup` (служба
    берёт кэш из отметки модели)."""

    def __init__(self, root: Path, cache: Path | None = None) -> None:
        self.root = root
        self.cache = cache if cache is not None else hub_cache()

    @property
    def venv(self) -> Path:
        return self.root / "asr-venv"

    @property
    def python(self) -> Path:
        return self.venv / "bin" / "python"

    @property
    def old_models(self) -> Path:
        """Свои веса до 25.12.2026 (`HF_HOME` процесса); `setup` переносит их в общий кэш и удаляет."""
        return self.root / "models"

    def marker(self, model: str) -> Path:
        return self.root / f"ready-{model}.json"

    def mark(self, model: str) -> JSON:
        """Отметка `setup` модели; нет или не читается — пусто."""
        try:
            data = json.loads(self.marker(model).read_text(encoding="utf-8"))
        except OSError, ValueError:
            return {}
        return cast(JSON, data) if isinstance(data, dict) else {}

    def known(self, model: str) -> Mapping[str, object] | None:
        """Файлы из отметки `setup` (`{имя: [размер, время]}`) для `verify`; нет — None."""
        files = self.mark(model).get("files")
        return cast(Mapping[str, object], files) if isinstance(files, dict) else None

    def model_cache(self, model: str) -> Path:
        """Кэш модели: из отметки `setup`, а без неё — `self.cache`."""
        got = self.mark(model).get("cache")
        return Path(got) if isinstance(got, str) and got else self.cache

    def snapshot(self, model: str, cache: Path | None = None) -> Path:
        """Папка снимка закреплённой ревизии в кэше."""
        return (cache or self.model_cache(model)).joinpath(*rules.snapshot_parts(model))

    def ready(self, model: str) -> str | None:  # noqa: PLR0911 — причина неготовности на каждую проверку
        if model not in engine.MODELS:
            return f"неизвестная модель {model}: одна из {', '.join(engine.MODELS)}"
        if not self.python.is_file():
            return f"расшифровка на Mac не поставлена ({self.venv}): выполните media-transcribe setup"
        if not VAD.is_file():
            return f"нет детектора речи {VAD}: переустановите media-transcribe"
        mark = self.mark(model)
        if mark.get("revision") != rules.MODEL_REPOS[model][1]:
            return NOT_READY.format(model=model)
        snap = self.snapshot(model)
        for name, (size, _sha) in rules.MODEL_FILES[model].items():
            try:
                if (snap / name).stat().st_size != size:
                    return NOT_READY.format(model=model)
            except OSError:
                return NOT_READY.format(model=model)
        if model == engine.TINYASR and not (
            tinyasr.installed(self.root, mark.get("cli"))
            and all(tinyasr.unpacked(self.root, name).is_file() for name in rules.MODEL_FILES[model])
        ):
            return NOT_READY.format(model=model)
        return None

    def verify(self, model: str, cache: Path | None = None, known: Mapping[str, object] | None = None) -> str | None:
        """Снимок закреплённой ревизии в кэше целый: размеры и sha256 весов совпали. None — да, иначе какой файл не
        тот. `known` — файлы из отметки (`{имя: [размер, время]}`): совпал размер и время — sha256 не считается."""
        snap = self.snapshot(model, cache)
        for name, (size, want) in rules.MODEL_FILES[model].items():
            f = snap / name
            try:
                st = f.stat()
            except OSError:
                return f"нет файла {name}"
            if st.st_size != size:
                return f"{name}: {st.st_size} байт вместо {size}"
            seen = (known or {}).get(name)
            if want is not None and seen != [st.st_size, st.st_mtime_ns] and sha256(f) != want:
                return f"{name}: sha256 не совпал с закреплённым"
        return None

    def stamp(self, model: str, cache: Path) -> dict[str, list[int]]:
        """Размер и время изменения файлов снимка — для отметки: по ним `verify` не читает веса заново."""
        snap = self.snapshot(model, cache)
        out: dict[str, list[int]] = {}
        for name in rules.MODEL_FILES[model]:
            st = (snap / name).stat()
            out[name] = [st.st_size, st.st_mtime_ns]
        return out

    def memory(self) -> engine.Memory:
        def call(cmd: list[str]) -> str:
            try:
                r = proc.call(cmd, timeout=MEMORY_TIMEOUT)
            except OSError, subprocess.TimeoutExpired:
                return ""
            return (r.stdout or "") if r.returncode == 0 else ""

        total, pressure = engine.parse_sysctl(
            call(["/usr/sbin/sysctl", "-n", "hw.memsize", "kern.memorystatus_vm_pressure_level"])
        )
        return engine.Memory(engine.parse_vm_stat(call(["/usr/bin/vm_stat"])), total, pressure)

    def command(self, *args: str, cache: Path | None = None, offline: bool = True) -> list[str]:
        """Запуск процесса расшифровки: низкий приоритет, общий кэш весов (`HF_HUB_CACHE`), в работе — без сети."""
        env = [f"HF_HUB_CACHE={cache or self.cache}", *(["HF_HUB_OFFLINE=1"] if offline else [])]
        return ["/usr/bin/nice", "-n", "19", "/usr/bin/env", *env, str(self.python), "-I", str(WORKER), *args]

    def transcribe(  # noqa: PLR0913, PLR0917 — термины и язык задания идут к модели рядом со звуком
        self, audio: Path, work: Path, model: str, ctx: StepContext, hotwords: Sequence[str] = (), lang: str = "ru"
    ) -> JSON:
        out, progress = work / "words.json", work / "progress.jsonl"
        progress.touch()
        if model == engine.TINYASR:
            cmd = self._tinyasr(audio, work, ctx, hotwords, lang)
        else:
            cmd = self.command(
                "transcribe", "--model", model, "--model-dir", str(self.snapshot(model)), "--audio", str(audio),
                "--out", str(out), "--progress", str(progress), "--vad", str(VAD), "--vad-sha", VAD_SHA256,
                "--lang", lang, *(arg for term in hotwords for arg in ("--hotword", term)),
                cache=self.model_cache(model),
            )  # fmt: skip
        reader = _Progress(progress, ctx)
        done = self._run(cmd, ctx, model, tick=reader.read)
        reader.read()
        if done.returncode != 0 or not out.is_file():
            raise _failed(model, done)
        try:
            data = json.loads(out.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise MTError(E.INTERNAL, f"расшифровка на Mac: итог процесса не JSON ({exc})") from None
        if not isinstance(data, dict):
            raise MTError(E.INTERNAL, "расшифровка на Mac: итог процесса — не объект")
        return data  # pyright: ignore[reportUnknownVariableType] — ответ процесса, а не тип

    def _run(
        self, cmd: list[str], ctx: StepContext, model: str, tick: Callable[[], None] | None = None
    ) -> subprocess.CompletedProcess[str]:
        try:
            return proc.run(cmd, ctx, timeout=TIMEOUT, tick=tick)
        except subprocess.TimeoutExpired:
            raise MTError(E.INTERNAL, f"расшифровка на Mac не кончилась за {TIMEOUT / 3600:.0f} ч") from None
        except OSError as exc:  # бинарь не той архитектуры, испорчен или пропал
            raise MTError(E.INTERNAL, f"расшифровка на Mac ({model}) не запустилась: {exc}") from None

    def _tinyasr(self, audio: Path, work: Path, ctx: StepContext, hotwords: Sequence[str], lang: str) -> list[str]:
        """Всё, что нужно бинарю TinyASR до запуска: пакет языка и wav 16 кГц; вернёт команду."""
        pack = rules.TINYASR_PACK_OF[lang]
        self._pack(pack, ctx)
        ctx.progress(None, "Готовлю звук для модели")
        wav = work / "audio.wav"
        done = self._run(tinyasr.wav_command(audio, wav), ctx, engine.TINYASR)
        if done.returncode != 0:
            raise _failed(engine.TINYASR, done)
        return tinyasr.command(
            self.root, pack=pack, lang=lang, audio=wav, out=work / "words.json",
            progress=work / "progress.jsonl", hotwords=hotwords,
        )  # fmt: skip

    def _pack(self, pack: str, ctx: StepContext) -> None:
        """Пакет языка распакован; нет — скачать в общий кэш, сверить sha256 с закреплённым и распаковать."""
        name = rules.tinyasr_file(pack)
        dest = tinyasr.unpacked(self.root, name)
        if dest.is_file():
            return
        cache = self.model_cache(engine.TINYASR)
        source = self.snapshot(engine.TINYASR, cache) / name
        size, want = rules.TINYASR_PACKS[pack]

        def intact() -> bool:
            return source.is_file() and source.stat().st_size == size and sha256(source) == want

        if not intact():
            ctx.progress(None, f"Скачиваю пакет языка TinyASR {pack}")
            force = ["--force"] if source.is_file() else []
            cmd = self.command("fetch", "--model", engine.TINYASR, "--file", name, *force, cache=cache, offline=False)
            done = self._run(cmd, ctx, engine.TINYASR)
            if done.returncode != 0 or not intact():
                raise _failed(engine.TINYASR, done)
        tinyasr.unpack(source, dest)


def _failed(model: str, done: subprocess.CompletedProcess[str]) -> MTError:
    """Ошибка упавшего процесса по последней строке stderr; нехватка памяти — `OutOfMemory`."""
    tail = (done.stderr or "").strip().splitlines()
    why = tail[-1][:300] if tail else f"код {done.returncode}"
    message = f"расшифровка на Mac ({model}) не удалась: {why}"
    oom = engine.out_of_memory(done.returncode, "\n".join(tail[-20:]))
    return OutOfMemory(message, oom) if oom else MTError(E.INTERNAL, message)


class _Progress:
    """Новые строки файла хода → `ctx.progress`. Неполная последняя строка ждёт следующего чтения."""

    def __init__(self, path: Path, ctx: StepContext) -> None:
        self._path = path
        self._ctx = ctx
        self._offset = 0

    def read(self) -> None:
        try:
            with self._path.open("rb") as f:
                f.seek(self._offset)
                chunk = f.read()
        except OSError:
            return
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        self._offset += end + 1
        for line in chunk[:end].splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                frac = item.get("progress")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                label = item.get("label")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                fraction = float(frac) if isinstance(frac, int | float) and not isinstance(frac, bool) else None
                self._ctx.progress(fraction, label if isinstance(label, str) else None)
