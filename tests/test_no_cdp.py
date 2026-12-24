"""Демон CDP (127.0.0.1:933x, ~/.claude/tools/cdp-daemon.mjs) в src/ не вызывается нигде.

Правило AGENTS.md: браузер — только через мост. Проверка по тексту: адрес демона, его порт и имя. Второй тест —
встроенный мутант: тот же поиск на синтетическом дереве с нарушением должен его найти.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "media_transcribe"
MARKERS = re.compile(r"127\.0\.0\.1|localhost:933\d|\b933\d\b|cdp-daemon|cdp_daemon")


def offenders(src: Path) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path in sorted(src.rglob("*.py")):
        found.extend((str(path.relative_to(src)), m.group(0)) for m in MARKERS.finditer(path.read_text("utf-8")))
    return found


def test_src_never_talks_to_cdp_daemon() -> None:
    assert len(list(SRC.rglob("*.py"))) > 5
    assert offenders(SRC) == []


def test_check_catches_daemon(tmp_path: Path) -> None:
    (tmp_path / "adapters").mkdir()
    (tmp_path / "adapters" / "other.py").write_text('URL = "http://127.0.0.1:9334/eval"\n', encoding="utf-8")
    (tmp_path / "app.py").write_text("# node ~/.claude/tools/cdp-daemon.mjs chrome\n", encoding="utf-8")
    assert offenders(tmp_path) == [
        ("adapters/other.py", "127.0.0.1"),
        ("adapters/other.py", "9334"),
        ("app.py", "cdp-daemon"),
    ]
