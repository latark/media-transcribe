"""Общие фикстуры тестов."""

import contextlib
import json
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from media_transcribe.adapters import chrome_profile, krisp_api, tinyasr
from media_transcribe.adapters.local_asr import MacAsr
from media_transcribe.adapters.store import SQLiteStore
from media_transcribe.core import engine
from media_transcribe.core import local_asr as rules


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Корень службы для тестов CLI: короткий путь (сокет не длиннее 103 байт), MT_HOME и MT_OUT в нём."""
    root = Path(tempfile.mkdtemp(prefix="mt-"))
    monkeypatch.setenv("MT_HOME", str(root / "home"))
    monkeypatch.setenv("MT_OUT", str(root / "out"))
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(autouse=True)
def no_update_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Служба в тестах не спрашивает GitHub о новой версии."""
    monkeypatch.setenv("MT_UPDATE_CHECK", "0")


@pytest.fixture(autouse=True)
def no_real_chrome(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Тесты не читают настоящую папку Chrome (macOS спрашивает доступ у владельца): корень — пустая папка."""
    monkeypatch.setenv("MT_CHROME_ROOT", str(tmp_path / "no-chrome"))


@pytest.fixture(autouse=True)
def no_real_open(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Ни один тест не запускает настоящий Chrome (`open`) и не читает настоящий конфиг моста."""

    def forbidden(cmd: list[str]) -> object:
        raise AssertionError(f"тест запустил бы настоящий open: {cmd[:1]}")

    monkeypatch.setattr(chrome_profile, "_run", forbidden)
    monkeypatch.setenv("BRIDGE_CONFIG", str(tmp_path / "no-bridge-config.json"))


@pytest.fixture(autouse=True)
def bridge_and_krisp_present(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Мост «поставлен» (папка сокетов есть) и ключ Krisp «есть»: тесты не смотрят в Связку ключей и папки этого Mac,
    а движок `auto` выбирает Krisp, как до ADR 0009. Тесты без моста и Krisp задают своё."""
    bridge = tmp_path / "bridge-sockets"
    bridge.mkdir(exist_ok=True)
    monkeypatch.setenv("BRIDGE_DIR", str(bridge))
    monkeypatch.setattr(krisp_api, "configured", lambda: True)


@pytest.fixture(autouse=True)
def asr_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Расшифровка на Mac «поставлена» в пустой папке теста (MT_ASR, кэш Hugging Face — HF_HUB_CACHE рядом):
    окружение, снимки обеих моделей закреплённого размера (разреженные файлы: на диске почти ничего) и отметки
    `setup` с их размером и временем — `verify` их не читает. Настоящие `~/.local/share/media-transcribe` и
    `~/.cache/huggingface` тесты не видят; тесты без них задают своё."""
    root = tmp_path / "asr-ready"
    cache = tmp_path / "hf-cache"
    for key in ("HF_HOME", "HUGGINGFACE_HUB_CACHE", "XDG_CACHE_HOME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HF_HUB_CACHE", str(cache))
    monkeypatch.setenv("MT_ASR", str(root))
    (root / "asr-venv" / "bin").mkdir(parents=True, exist_ok=True)
    (root / "asr-venv" / "bin" / "python").write_text("", encoding="utf-8")
    asr = MacAsr(root, cache)
    for model in engine.MODELS:
        snap = asr.snapshot(model, cache)
        snap.mkdir(parents=True, exist_ok=True)
        for name, (size, _sha) in rules.MODEL_FILES[model].items():
            (snap / name).parent.mkdir(parents=True, exist_ok=True)
            with (snap / name).open("wb") as f:
                f.truncate(size)
        repo, revision = rules.MODEL_REPOS[model]
        mark: dict[str, object] = {"model": model, "repo": repo, "revision": revision, "cache": str(cache),
                "files": asr.stamp(model, cache)}  # fmt: skip
        if model == engine.TINYASR:  # ещё бинарь и распакованные пакеты
            mark["cli"] = {"version": rules.TINYASR_CLI_VERSION}
            for path in (tinyasr.binary(root), *(tinyasr.unpacked(root, n) for n in rules.MODEL_FILES[model])):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"")
        asr.marker(model).write_text(json.dumps(mark), encoding="utf-8")
    return root


@pytest.fixture(autouse=True)
def close_stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Каждое соединение `SQLiteStore`, открытое тестом, закрывается в конце теста (иначе ResourceWarning
    «unclosed database»; повторное закрытие безвредно)."""
    opened: list[SQLiteStore] = []
    original = SQLiteStore.__init__

    def tracking(self: SQLiteStore, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        opened.append(self)

    monkeypatch.setattr(SQLiteStore, "__init__", tracking)
    yield
    for store in opened:
        # Соединение службы, поднятой в потоке (`Background`), закрывает сама служба; из другого потока его не закрыть.
        with contextlib.suppress(sqlite3.ProgrammingError):
            store.close()
