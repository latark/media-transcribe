"""tools/krisp_trash.py и tools/krisp_words.py трогают только встречи, созданные импортом этого задания
(themis-0002, themis-0010, themis-0011).

Перенесено из expert-corpus (tests/test_krisp_trash.py, tests/test_add_broker.py). Журналы — синтетические, во
временной папке. Демон Comet и API Krisp подменены: любое обращение к ним для чужой встречи роняет тест.
"""

import importlib.util
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from media_transcribe.adapters import krisp_api as krisp

ROOT = Path(__file__).resolve().parent.parent

OURS = "01aaaaaaaaaaaaaaaaaaaaaaaaaaaa01"  # импорт этого задания: ready с названием на corpus:
PERSONAL = "01bbbbbbbbbbbbbbbbbbbbbbbbbbbb02"  # личная встреча: только fetched и transcribed
FOREIGN_READY = "01cccccccccccccccccccccccccccc03"  # ready, но название не наше (проба, чужая загрузка)
NO_READY = "01dddddddddddddddddddddddddddd04"  # импорт упал до ready, ID попал в журнал только через trashed
OTHER_JOB = "01ffffffffffffffffffffffffffff06"  # наш импорт, но другого задания

JOB = [
    {"event": "import", "file": "a.mp3", "size": 1, "title": "corpus: Урок (2026-10-12)", "import_id": "i1"},
    {"event": "ready", "import_id": "i1", "meeting_id": OURS, "title": "corpus: Урок (2026-10-12)"},
    {"event": "ready", "import_id": "i2", "meeting_id": FOREIGN_READY, "title": "Созвон с банком"},
]
OTHER = [{"event": "ready", "import_id": "i3", "meeting_id": OTHER_JOB, "title": "corpus: Другой урок"}]
ACTIONS = [  # журнал действий: сюда пишет и `corpus krisp fetch <личная встреча>`
    {"event": "transcribed", "meeting_id": OURS, "segments": 3},
    {"event": "fetched", "meeting_id": OURS, "segments": 3},
    {"event": "fetched", "meeting_id": PERSONAL, "segments": 40},
    {"event": "transcribed", "meeting_id": PERSONAL, "segments": 40},
    {"event": "trashed", "meeting_id": NO_READY, "title": "corpus: что-то"},
]
FOREIGN = [PERSONAL, FOREIGN_READY, NO_READY, OTHER_JOB, "01eeeeeeeeeeeeeeeeeeeeeeeeeeee05"]


def lines(events: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events) + "\n"


def load_tool(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@dataclass
class Tool:
    mod: ModuleType
    job: Path
    actions: Path
    touched: list[tuple[object, ...]] = field(default_factory=list[tuple[object, ...]])


def _noop(*_a: object, **_k: object) -> None:
    return None


@pytest.fixture
def tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tool:
    state = tmp_path / "state" / "krisp"
    state.mkdir(parents=True)
    (state / "journal.jsonl").write_text(lines(ACTIONS), encoding="utf-8")
    (state / "imports.jsonl").write_text(lines(JOB + OTHER), encoding="utf-8")  # общий: все задания
    job = tmp_path / "job" / "krisp-imports.jsonl"
    job.parent.mkdir()
    job.write_text(lines(JOB), encoding="utf-8")
    monkeypatch.setattr(krisp, "JOURNAL", state / "journal.jsonl")
    monkeypatch.setattr(krisp, "IMPORTS", state / "imports.jsonl")
    t = Tool(load_tool("krisp_trash"), job, state / "journal.jsonl")

    def no_daemon(path: str, body: object = None, timeout: int = 90) -> None:
        t.touched.append((path, body))
        raise AssertionError(f"обращение к демону Comet: {path} {body}")

    def no_api(method: str, path: str, body: object = None) -> None:
        t.touched.append((method, path))
        raise AssertionError(f"обращение к API Krisp: {method} {path}")

    monkeypatch.setattr(t.mod, "call", no_daemon)
    monkeypatch.setattr(krisp, "_call", no_api)
    return t


@pytest.mark.parametrize("meeting_id", FOREIGN)
def test_foreign_meeting_never_reaches_krisp(tool: Tool, meeting_id: str) -> None:
    """Корзина для встречи не из журнала задания не идёт в Krisp даже при прямом вызове."""
    assert tool.mod.trash(meeting_id, tool.job).startswith("СТОП")
    assert tool.touched == []


def test_main_trashes_only_this_job(
    tool: Tool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """fetched-встреча (личная) и встреча другого задания не удаляются; наша — только в корзину."""
    calls: list[tuple[str, str, Path]] = []

    def trash(mid: str, imp: Path) -> str:
        calls.append(("trash", mid, imp))
        return "в корзине: Урок"

    monkeypatch.setattr(tool.mod, "trash", trash)
    monkeypatch.setattr(tool.mod, "cmd", _noop)
    code = tool.mod._main([*FOREIGN, OURS], tool.job)
    assert calls == [("trash", OURS, tool.job)]
    assert code == 1  # чужие — отказ, код ошибки для add.py: «krisp_cleaned» не ставится
    assert capsys.readouterr().out.count("не загрузка этого задания") == len(FOREIGN)


def test_main_ok_when_all_trashed(tool: Tool, monkeypatch: pytest.MonkeyPatch) -> None:
    def trash(_mid: str, _imp: Path) -> str:
        return "в корзине: Урок"

    monkeypatch.setattr(tool.mod, "trash", trash)
    monkeypatch.setattr(tool.mod, "cmd", _noop)
    assert tool.mod._main([OURS], tool.job) == 0


def test_no_delete_forever_left() -> None:
    """Решение владельца 15.10.2026: только в корзину. Кнопки «Delete forever» и «Empty trash» скрипт не ищет."""
    src = (ROOT / "tools" / "krisp_trash.py").read_text(encoding="utf-8")
    code = src.split('"""', 2)[2]  # без шапки, где это объяснено словами
    assert "Delete forever" not in code
    assert "Empty trash" not in code
    assert "forever" not in code


# --- запуск из командной строки: журнал задания обязателен, --keep ничего не трогает ---


def test_cli_without_imports_refuses(tool: Tool, capsys: pytest.CaptureFixture[str]) -> None:
    assert tool.mod.main([OURS]) == 2
    assert "--imports" in capsys.readouterr().err
    assert tool.touched == []


def test_cli_missing_imports_file_refuses(tool: Tool, tmp_path: Path) -> None:
    assert tool.mod.main(["--imports", str(tmp_path / "нет.jsonl"), OURS]) == 2
    assert tool.touched == []


def test_cli_keep_checks_without_browser(tool: Tool, capsys: pytest.CaptureFixture[str]) -> None:
    assert tool.mod.main(["--imports", str(tool.job), "--keep", OURS]) == 0
    assert "оставлена (--keep)" in capsys.readouterr().out
    assert tool.mod.main(["--imports", str(tool.job), "--keep", OURS, PERSONAL]) == 1
    assert tool.touched == []


def test_cli_other_job_journal_refuses_ours(tool: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Журнал другого задания не даёт права на нашу встречу, и наоборот."""
    other = tmp_path / "other.jsonl"
    other.write_text(lines(OTHER), encoding="utf-8")
    monkeypatch.setattr(tool.mod, "cmd", _noop)
    monkeypatch.setattr("media_transcribe.adapters.lock.LOCK", tmp_path / "comet.lock")
    assert tool.mod.main(["--imports", str(other), OURS]) == 1
    assert tool.touched == []


# --- шаг корзины на подменённой странице ---


class FakePage:
    def __init__(self, path_after: str = "/meeting-notes", disabled: bool = False) -> None:
        self.path_after, self.disabled, self.presses = path_after, disabled, 0

    def evaluate(self, expr: str) -> dict[str, Any]:
        if "Move to trash" in expr:
            return {"x": 3, "y": 4, "disabled": self.disabled}
        if "Dropdown" in expr:
            return {"x": 1, "y": 2, "disabled": False}
        return {"p": self.path_after}

    def cmd(self, method: str, params: dict[str, Any] | None = None) -> None:
        if method == "Input.dispatchMouseEvent" and (params or {}).get("type") == "mousePressed":
            self.presses += 1


@pytest.fixture
def fake_page(tool: Tool, monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakePage]:
    def title(method: str, path: str, body: object = None) -> dict[str, Any]:
        return {"title": "Выбор агента"}

    def make(path_after: str = "/meeting-notes", disabled: bool = False) -> FakePage:
        page = FakePage(path_after, disabled)
        monkeypatch.setattr(tool.mod, "call", _noop)
        monkeypatch.setattr(tool.mod, "evaluate", page.evaluate)
        monkeypatch.setattr(tool.mod, "cmd", page.cmd)
        monkeypatch.setattr(tool.mod.time, "sleep", _noop)
        monkeypatch.setattr(krisp, "_call", title)
        return page

    return make


def test_trash_writes_action_journal_not_imports(tool: Tool, fake_page: Callable[..., FakePage]) -> None:
    page = fake_page()
    assert tool.mod.trash(OURS, tool.job) == "в корзине: Выбор агента"
    assert page.presses == 2  # меню и «Move to trash»
    last = json.loads(tool.actions.read_text(encoding="utf-8").splitlines()[-1])
    assert last == {**last, "event": "trashed", "meeting_id": OURS, "title": "Выбор агента"}
    assert "trashed" not in tool.job.read_text(encoding="utf-8")


def test_trash_skips_disabled(tool: Tool, fake_page: Callable[..., FakePage]) -> None:
    page = fake_page(disabled=True)
    assert tool.mod.trash(OURS, tool.job).startswith("пропуск")
    assert page.presses == 1  # только меню


def test_trash_stops_on_unexpected_page(tool: Tool, fake_page: Callable[..., FakePage]) -> None:
    fake_page(path_after="/m/other")
    assert tool.mod.trash(OURS, tool.job).startswith("СТОП")


# --- krisp_words.py: страницу встречи открывает только для встречи из журнала задания ---


def test_krisp_words_refuses_foreign_meeting(tmp_path: Path) -> None:
    """krisp_words.py без журнала задания или для чужой встречи страницу не открывает (код 3)."""
    imports = tmp_path / "krisp-imports.jsonl"
    imports.write_text(
        json.dumps({"event": "ready", "meeting_id": "m-ours", "title": "corpus: x"}) + "\n", encoding="utf-8"
    )
    script = str(ROOT / "tools" / "krisp_words.py")
    for argv in (
        ["m-ours", str(tmp_path / "w.json")],
        ["--imports", str(imports), "m-personal", str(tmp_path / "w.json")],
    ):
        r = subprocess.run(
            [sys.executable, "-I", script, *argv], capture_output=True, text=True, timeout=60, check=False
        )
        assert r.returncode == 3, r.stderr
    assert not (tmp_path / "w.json").exists()
