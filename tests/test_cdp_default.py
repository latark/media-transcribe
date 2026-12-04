"""Браузер и порт демона CDP — из общего файла default.json (expert-corpus deef3e8; HOME подменён, настоящий файл
не читается). Две копии — `adapters/sites.py` и `tools/cdp_default.py` (инструменты без зависимостей пакета) —
отвечают одинаково."""

import importlib.util
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from media_transcribe.adapters import sites

ROOT = Path(__file__).resolve().parent.parent


def _tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("cdp_default_under_test", ROOT / "tools" / "cdp_default.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _both() -> list[Callable[[], tuple[str, int]]]:
    return [sites._cdp_default, _tool().cdp_default]  # pyright: ignore[reportPrivateUsage]


def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str | None) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    if text is not None:
        d = tmp_path / ".config" / "cdp-daemon"
        d.mkdir(parents=True)
        (d / "default.json").write_text(text)


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ('{"browser": "comet", "port": 9333}', ("comet", 9333)),
        (None, ("chrome", 9334)),
        ("{oops", ("chrome", 9334)),
        ('{"browser": "chrome; rm", "port": true}', ("chrome", 9334)),
        ('{"browser": "edge", "port": 70000}', ("edge", 9334)),
        ("[1, 2]", ("chrome", 9334)),
    ],
)
def test_default_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str | None, want: tuple[str, int]) -> None:
    _home(tmp_path, monkeypatch, text)
    for fn in _both():
        assert fn() == want


def test_tools_use_shared_default() -> None:
    """Инструменты берут адрес демона из cdp_default, а не держат свой порт (как было с Comet до 04.12.2026)."""
    for name in ("krisp_trash", "krisp_words"):
        src = (ROOT / "tools" / f"{name}.py").read_text(encoding="utf-8")
        assert "from cdp_default import BROWSER, DAEMON" in src
        assert "127.0.0.1:93" not in src
        assert "cdp-daemon.mjs comet" not in src


def test_captcha_app_for_chrome() -> None:
    assert sites.APPS["chrome"] == ("Google Chrome", "com.google.Chrome")
