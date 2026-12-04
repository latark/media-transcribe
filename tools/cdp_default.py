"""Браузер и порт демона CDP по умолчанию — из `~/.config/cdp-daemon/default.json` (expert-corpus deef3e8).

С 04.12.2026 основной браузер владельца — Chrome (порт 9334), Comet выведен из работы. Файл пишет установка
демона (`~/.claude/tools/cdp-daemon.mjs`): `{"browser": "chrome", "port": 9334}`. Нет файла или он битый —
Chrome на 9334. Только стандартная библиотека: инструменты запускаются `python3 -I` без зависимостей пакета.
Та же функция — `media_transcribe.adapters.sites._cdp_default` (тест сверяет обе: tests/test_cdp_default.py).
"""

import json
import re
from pathlib import Path


def cdp_default() -> tuple[str, int]:
    browser, port = "chrome", 9334
    try:
        d = json.loads((Path.home() / ".config" / "cdp-daemon" / "default.json").read_text())
        if isinstance(d.get("browser"), str) and re.fullmatch(r"[A-Za-z0-9_-]+", d["browser"]):
            browser = d["browser"]
        if isinstance(d.get("port"), int) and not isinstance(d["port"], bool) and 0 < d["port"] < 65536:
            port = d["port"]
    except Exception:  # noqa: S110 — нет файла или он битый: значение по умолчанию
        pass
    return browser, port


BROWSER, PORT = cdp_default()
DAEMON = f"http://127.0.0.1:{PORT}"
