"""Демон CDP (127.0.0.1:933x, ~/.claude/tools/cdp-daemon.mjs) в src/ вызывает только adapters/sites.py.

Правило AGENTS.md: браузер — через мост; демон — только ручной запасной путь скачивания (sites.py). Проверка
по тексту: адрес демона, его порт и имя. Второй тест — встроенный мутант: тот же поиск на синтетическом дереве
с нарушением должен его найти.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "media_transcribe"
ALLOWED = {Path("adapters/sites.py")}
MARKERS = re.compile(r"127\.0\.0\.1|localhost:933\d|\b933\d\b|cdp-daemon|cdp_daemon")


def offenders(src: Path, allowed: set[Path]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src)
        if rel in allowed:
            continue
        for m in MARKERS.finditer(path.read_text(encoding="utf-8")):
            found.append((str(rel), m.group(0)))
    return found


def test_only_sites_talks_to_cdp_daemon() -> None:
    assert len(list(SRC.rglob("*.py"))) > 5
    assert offenders(SRC, ALLOWED) == []
    sites = (SRC / "adapters" / "sites.py").read_text(encoding="utf-8")
    assert MARKERS.search(sites), "sites.py больше не ходит в демон — поправить ALLOWED и AGENTS.md"


def test_check_catches_daemon_outside_sites(tmp_path: Path) -> None:
    (tmp_path / "adapters").mkdir()
    (tmp_path / "adapters" / "sites.py").write_text('DAEMON = "http://127.0.0.1:9333"\n', encoding="utf-8")
    (tmp_path / "adapters" / "other.py").write_text('URL = "http://127.0.0.1:9334/eval"\n', encoding="utf-8")
    (tmp_path / "app.py").write_text("# node ~/.claude/tools/cdp-daemon.mjs comet\n", encoding="utf-8")
    assert offenders(tmp_path, ALLOWED) == [
        ("adapters/other.py", "127.0.0.1"),
        ("adapters/other.py", "9334"),
        ("app.py", "cdp-daemon"),
    ]
