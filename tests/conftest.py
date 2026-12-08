"""Общие фикстуры тестов."""

import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Корень службы для тестов CLI: короткий путь (сокет не длиннее 103 байт), MT_HOME и MT_OUT в нём."""
    root = Path(tempfile.mkdtemp(prefix="mt-"))
    monkeypatch.setenv("MT_HOME", str(root / "home"))
    monkeypatch.setenv("MT_OUT", str(root / "out"))
    yield root
    shutil.rmtree(root, ignore_errors=True)
