"""Общие фикстуры тестов."""

import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from media_transcribe.adapters import chrome_profile


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Корень службы для тестов CLI: короткий путь (сокет не длиннее 103 байт), MT_HOME и MT_OUT в нём."""
    root = Path(tempfile.mkdtemp(prefix="mt-"))
    monkeypatch.setenv("MT_HOME", str(root / "home"))
    monkeypatch.setenv("MT_OUT", str(root / "out"))
    yield root
    shutil.rmtree(root, ignore_errors=True)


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
