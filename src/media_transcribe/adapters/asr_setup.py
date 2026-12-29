"""Команда `media-transcribe setup`: окружение и модели для расшифровки на Mac (ADR 0009, docs/install.md).

Шаги (повтор безопасен: сделанное пропускается):
1. Окружение `<MT_ASR>/asr-venv` на Python 3.12 через `uv` (`uv venv`, `uv pip install DEPS`): версии закреплены,
   отметка `.mt-deps` в окружении — набор уже стоит, не ставим заново.
2. Веса каждой модели (по умолчанию `engine.DEFAULT_MODELS`, `--model` — выбранных, в том числе `gigaam-multi`) —
   в общем кэше Hugging Face (`local_asr.hub_cache`), ревизия закреплена (`core/local_asr.MODEL_REPOS`, `MODEL_FILES`):
   - перенос своих весов до 25.12.2026 (`<MT_ASR>/models/hub`, `migrate`): снимок ревизии там целый, а в общем
     кэше его нет — файлы весов переезжают переименованием (тот же диск, без копии 2,3 ГБ); недостающее звено
     общего кэша (ссылка снимка, файл blob, битый blob от прерванной загрузки) создаётся или заменяется, чужие
     записи кэша не трогаются; другой диск — веса скачиваются заново;
   - снимок уже есть и sha256 весов совпал — «модель уже есть: <путь>, не скачиваю»; нет или битый — процесс
     `asr_worker.py fetch` (сначала `local_files_only`, потом сеть; битый — `--force`) и снова сверка;
   - проверка загрузки без сети (`prepare`) и отметка `ready-<модель>.json` (кэш, ревизия, размеры и время
     файлов): по ней служба знает, что модель готова (`MacAsr.ready`).
3. Старая папка `<MT_ASR>/models` удаляется, когда каждая модель из неё есть в общем кэше и сверена по sha256.
   Размеры до и после — в сводке (`sizes`). Общий кэш `setup` не удаляет никогда: в нём модели других программ.

TinyASR: веса — так же, в общем кэше; рядом `setup` ставит бинарь `tinyasr-cli` (из релиза с проверкой sha256 или,
с `--build-tinyasr`, сборкой из исходников), распаковывает пакеты `en-ru-uk` и `en-es-it-pt` и проверяет каждый на
секунде тишины (`adapters/tinyasr.py`). Бинарь взять неоткуда, а модель не называли — `setup` пропускает TinyASR с
предупреждением: запас GigaAM работает без неё.

`--pot` — по желанию: плагин PO-токенов YouTube (`adapters/pot.py`). Сеть нужна только здесь; расшифровка потом
идёт без неё. Программы — через `proc` (своя группа, предел времени).
"""

import contextlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, cast

from ..core import engine
from ..core import errors as E
from ..core import local_asr as rules
from ..core.errors import MTError
from . import proc, tinyasr
from .local_asr import MacAsr

PYTHON: Final = "3.12"
# Закреплённые версии (замер 25.12.2026, ~/ai/workshop/probes-2026-12-25/asr-long-ru): обе модели в одном окружении.
DEPS: Final[tuple[str, ...]] = ("parakeet-mlx==0.8.2", "onnx-asr[cpu,hub]==0.13.0", "onnxruntime==1.32.0")
GB: Final = engine.GB
VENV_NEED: Final = int(1.5 * GB)  # окружение ~1,5 ГБ
DOWNLOAD_SPARE: Final = 1 * GB  # запас под временные файлы скачивания
INSTALL_TIMEOUT: Final = 1800.0
PREPARE_TIMEOUT: Final = 3600.0
UV_PLACES: Final = (Path.home() / ".local/bin/uv", Path("/opt/homebrew/bin/uv"), Path("/usr/local/bin/uv"))

type Say = Callable[[str], None]


def find_uv() -> str:
    found = shutil.which("uv") or next((str(p) for p in UV_PLACES if p.is_file()), None)
    if found is None:
        raise MTError(E.UNAVAILABLE, "нужен uv (https://docs.astral.sh/uv/): brew install uv, затем setup ещё раз")
    return found


def _existing(path: Path) -> Path:
    p = path
    while not p.exists():
        p = p.parent
    return p


def _free(path: Path) -> int:
    return shutil.disk_usage(_existing(path)).free


def _visible(cmd: list[str], timeout: float, what: str) -> None:
    """Программа с выводом в терминал (ход установки и скачивания виден); не 0 — `MTError` с кодом."""
    p = proc.spawn(cmd, stdin=subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr)
    try:
        code = p.wait(timeout)
    except subprocess.TimeoutExpired:
        proc.stop(p)
        raise MTError(E.INTERNAL, f"{what}: не кончилось за {timeout / 60:.0f} мин") from None
    except BaseException:
        proc.stop(p)
        raise
    finally:
        proc.release(p)
    if code != 0:
        raise MTError(E.INTERNAL, f"{what}: код {code} (вывод выше)")


def tree_bytes(path: Path) -> int:
    """Сколько байт занимают файлы папки (ссылки не считаются: blob считается там, где лежит сам файл)."""
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            f = Path(dirpath, name)
            if not f.is_symlink():
                total += f.lstat().st_size
    return total


def snapshot_bytes(snap: Path, model: str) -> int:
    """Размер весов снимка по файлам, на которые ведут ссылки (`du` по папке модели ссылки не считает)."""
    total = 0
    for name in rules.MODEL_FILES[model]:
        with contextlib.suppress(OSError):
            total += (snap / name).stat().st_size
    return total


def _old_snapshot(asr: MacAsr, model: str) -> Path:
    return asr.snapshot(model, asr.old_models / "hub")


def migrate(asr: MacAsr, model: str, say: Say) -> bool:
    """Свои веса до 25.12.2026 → общий кэш переименованием. True — что-то перенесено. Старого снимка нет, он не
    целый или общий кэш на другом диске — ничего не трогает (тогда веса скачаются)."""
    old = _old_snapshot(asr, model)
    if not old.is_dir():
        return False
    new = asr.snapshot(model, asr.cache)
    moves: list[tuple[Path, Path, Path | None]] = []  # (файл весов, куда, ссылка снимка — создать)
    for name, (size, _sha) in rules.MODEL_FILES[model].items():
        dest = new / name
        try:
            if dest.stat().st_size == size:
                continue  # в общем кэше уже есть: сверка sha256 — после
        except OSError:
            pass
        src = (old / name).resolve()
        etag = (old / name).readlink().name if (old / name).is_symlink() else src.name
        if dest.is_symlink() or dest.exists():
            moves.append((src, Path(os.path.realpath(dest)), None))  # битый blob или ссылка в никуда — заменить
        else:
            blob = new.parent.parent / "blobs" / etag
            target = Path(os.path.realpath(blob)) if blob.is_symlink() or blob.exists() else blob
            moves.append((src, target, dest))
    if not moves or asr.verify(model, asr.old_models / "hub") is not None:
        return False  # в общем кэше всё есть (сверка — в `_model`) или своя копия не целая — ничего не трогать
    if any(_existing(t.parent).stat().st_dev != s.stat().st_dev for s, t, _ in moves):
        say(f"Свои веса {model} на другом диске, чем общий кэш: скачаю заново, старую копию уберу после сверки")
        return False
    for src, target, link in moves:
        target.parent.mkdir(parents=True, exist_ok=True)
        src.replace(target)
        if link is not None:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(os.path.relpath(target, link.parent))
    say(f"Перенёс веса {model} в общий кэш {new} (без копии: тот же диск)")
    return True


def venv_current(asr: MacAsr) -> bool:
    """Окружение стоит и собрано из закреплённых сейчас версий."""
    stamp = asr.venv / ".mt-deps"
    return asr.python.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8") == " ".join(DEPS)


def _venv(asr: MacAsr, say: Say) -> None:
    if venv_current(asr):
        return
    stamp = asr.venv / ".mt-deps"
    deps = " ".join(DEPS)
    if _free(asr.root) < VENV_NEED:
        raise MTError(E.DISK_FULL, f"нужно {VENV_NEED / GB:.1f} ГБ на диске под окружение ({asr.root})")
    uv = find_uv()
    say(f"Ставлю окружение Python {PYTHON} в {asr.venv}")
    _visible([uv, "venv", "--allow-existing", "--python", PYTHON, str(asr.venv)], INSTALL_TIMEOUT, "uv venv")
    _visible([uv, "pip", "install", "--python", str(asr.python), *DEPS], INSTALL_TIMEOUT, "uv pip install")
    stamp.write_text(deps, encoding="utf-8")


def _cli(asr: MacAsr, *, build: bool, say: Say) -> dict[str, str]:
    """Бинарь `tinyasr-cli`: тот же, что в отметке, не трогается; иначе релиз или сборка. Вернёт поле `cli` отметки."""
    mark = asr.mark(engine.TINYASR).get("cli")
    if not build and tinyasr.installed(asr.root, mark):
        kept = cast("dict[str, str]", mark)
        if tinyasr.digest(tinyasr.binary(asr.root)) == kept.get("sha256"):
            return kept
    if build:
        say("Собираю tinyasr-cli из исходников")
        tinyasr.build(asr.root, _visible)
    else:
        say(f"Скачиваю tinyasr-cli {rules.TINYASR_CLI_VERSION}")
        tinyasr.download(asr.root)
    return {"version": rules.TINYASR_CLI_VERSION, "sha256": tinyasr.digest(tinyasr.binary(asr.root)),
            "source": "build" if build else "release"}  # fmt: skip


def _model(asr: MacAsr, model: str, say: Say, *, build: bool = False) -> dict[str, object]:
    """Веса модели в общем кэше (перенос, сверка или скачивание), проверка загрузки и отметка."""
    cli = _cli(asr, build=build, say=say) if model == engine.TINYASR else None
    moved = migrate(asr, model, say)
    snap = asr.snapshot(model, asr.cache)
    why = asr.verify(model, asr.cache)
    downloaded = False
    if why is None:
        say(f"модель уже есть: {snap}, не скачиваю")
    else:
        need = sum(size for size, _sha in rules.MODEL_FILES[model].values()) + DOWNLOAD_SPARE
        free = _free(asr.cache)
        if free < need:
            raise MTError(E.DISK_FULL, f"нужно {need / GB:.1f} ГБ на диске, свободно {free / GB:.1f} ГБ ({asr.cache})")
        broken = snap.is_dir()  # снимок есть, но не сошёлся — скачать заново, а не взять тот же файл
        say(f"Скачиваю модель {model} в общий кэш {asr.cache} ({why})")
        cmd = asr.command("fetch", "--model", model, *(["--force"] if broken else []), cache=asr.cache, offline=False)
        _visible(cmd, PREPARE_TIMEOUT, f"модель {model}")
        downloaded = True
        why = asr.verify(model, asr.cache)
        if why is not None:
            raise MTError(E.INTERNAL, f"модель {model} после скачивания не сошлась с закреплённой: {why}")
    say(f"Проверяю, что модель {model} грузится без сети")
    if cli is None:
        _visible(asr.command("prepare", "--model", model, "--model-dir", str(snap), cache=asr.cache), PREPARE_TIMEOUT,
                 f"проверка модели {model}")  # fmt: skip
    else:
        for name in rules.MODEL_FILES[model]:
            tinyasr.unpack(snap / name, tinyasr.unpacked(asr.root, name))
        for pack in rules.TINYASR_DEFAULT_PACKS:
            tinyasr.probe(asr.root, pack, _visible)
    repo, revision = rules.MODEL_REPOS[model]
    mark = {
        "model": model, "repo": repo, "revision": revision, "cache": str(asr.cache),
        "files": asr.stamp(model, asr.cache), "deps": list(DEPS), "at": datetime.now(UTC).isoformat(timespec="seconds"),
        **({} if cli is None else {"cli": cli}),
    }  # fmt: skip
    asr.marker(model).write_text(json.dumps(mark) + "\n", encoding="utf-8")
    return {"model": model, "dir": str(snap), "downloaded": downloaded, "moved": moved,
            "bytes": snapshot_bytes(snap, model)}  # fmt: skip


def _drop_old(asr: MacAsr, say: Say) -> int | None:
    """Удалить свои веса до 25.12.2026, если каждая модель из них сверена в общем кэше. Вернёт, сколько байт было
    в папке (None — папки нет или удалять ещё нельзя)."""
    old = asr.old_models
    if not old.is_dir():
        return None
    for model in engine.MODELS:
        if _old_snapshot(asr, model).is_dir() and asr.verify(model, asr.cache, asr.known(model)) is not None:
            say(f"Старую папку моделей {old} пока не удаляю: {model} ещё нет в общем кэше (setup --model {model})")
            return None
    size = tree_bytes(old)
    shutil.rmtree(old)
    say(f"Удалил старую папку моделей {old} ({size / GB:.2f} ГБ): веса — в общем кэше {asr.cache}")
    return size


def setup(asr: MacAsr, models: Sequence[str], say: Say, *, build: bool = False) -> dict[str, object]:
    """Окружение и модели `models` (пусто — `engine.DEFAULT_MODELS`); вернёт сводку для `--json`. Готовое не качает
    заново. `build` — собрать `tinyasr-cli` из исходников (TinyASR тогда ставится, даже если не названа)."""
    wanted = list(models) or list(engine.DEFAULT_MODELS)
    if build and engine.TINYASR not in wanted:
        wanted.append(engine.TINYASR)
    bad = [m for m in wanted if m not in engine.MODELS]
    if bad:
        raise MTError(E.BAD_REQUEST, f"модель — одна из: {', '.join(engine.MODELS)}")
    old_before = tree_bytes(asr.old_models) if asr.old_models.is_dir() else 0
    asr.root.mkdir(parents=True, exist_ok=True)
    _venv(asr, say)
    done: list[dict[str, object]] = []
    for m in list(wanted):
        try:
            done.append(_model(asr, m, say, build=build))
        except MTError as exc:
            if m != engine.TINYASR or models or build:
                raise
            say(f"TinyASR не поставлена: {exc.message}. Вместо неё будет GigaAM")
            wanted.remove(m)
    dropped = _drop_old(asr, say)
    old_after = tree_bytes(asr.old_models) if asr.old_models.is_dir() else 0
    shared = sum(int(str(d["bytes"])) for d in done)
    say(f"Готово: {', '.join(wanted)}. Веса в общем кэше {asr.cache}: {shared / GB:.2f} ГБ. "
        "Расшифровка на Mac включена (настройка engine: auto или local)")  # fmt: skip
    return {
        "models": done,
        "root": str(asr.root),
        "cache": str(asr.cache),
        "installed": any(bool(d["downloaded"]) or bool(d["moved"]) for d in done),
        "sizes": {"old_before": old_before, "old_after": old_after, "old_removed": dropped, "shared": shared},
    }
