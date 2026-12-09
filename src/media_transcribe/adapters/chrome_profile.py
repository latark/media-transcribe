"""Запуск профиля Chrome для модуля youtube моста, без окна (порт `ProfileLauncher`, ADR 0006).

Какой профиль: почта из привязки `bind.youtube` в конфиге моста — `BRIDGE_CONFIG` или
`~/.config/browser-bridge/profiles.json` (тот же файл читает `bin/bridge`). Папку Chrome
(`~/Library/Application Support/Google/Chrome`) служба не читает: Chrome сам находит профиль по почте, переключатель
`--profile-email=<почта>`. Привязка по метке или install_id почты не даёт — причина в меню просит привязать по почте.

Команда: `open -g -na "Google Chrome" --args --profile-email=<почта> --no-startup-window`. `-g` — Chrome не выходит
на передний план; `--no-startup-window` — профиль загружается без окна, а расширение «Мост» работает в service
worker и регистрируется в мосте без окна. Chrome уже открыт — новый процесс передаёт команду ему и выходит.
Без osascript. Почта — один элемент argv, в оболочку не попадает. Значения почты в сообщения об ошибках не идут.
"""

import json
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import cast

from ..app.profile_wake import ProfileLaunchError
from ..core import retry
from .bridge import browser

type Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]

MODULE = "youtube"
APPS = {"chrome": "Google Chrome"}
OPEN_TIMEOUT = 30.0
_EMAIL = re.compile(r"[^@\s-][^@\s]*@[^@\s]+\.[^@\s]+")


def config_path() -> Path:
    return Path(os.environ.get("BRIDGE_CONFIG") or Path.home() / ".config" / "browser-bridge" / "profiles.json")


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd, check=False, capture_output=True, text=True, timeout=OPEN_TIMEOUT, stdin=subprocess.DEVNULL
    )


def launch_command(app: str, email: str) -> list[str]:
    return ["open", "-g", "-na", app, "--args", f"--profile-email={email}", "--no-startup-window"]


class ChromeProfileLauncher:
    """Порт `ProfileLauncher`. `run` и `config` подменяют тесты: настоящий `open` в тестах не зовётся."""

    def __init__(self, run: Runner | None = None, config: Path | None = None) -> None:
        self._run = run
        self._config = config

    def email(self) -> str:
        """Почта профиля из привязки youtube; нет привязки или она не почта — `ProfileLaunchError`."""
        path = self._config or config_path()
        try:
            raw: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise ProfileLaunchError(retry.YOUTUBE_REASONS["AMBIGUOUS_PROFILE"]) from None
        bind = cast(dict[str, object], raw).get("bind") if isinstance(raw, dict) else None
        sel = cast(dict[str, object], bind).get(MODULE) if isinstance(bind, dict) else None
        if not isinstance(sel, str) or not sel.strip():
            raise ProfileLaunchError(retry.YOUTUBE_REASONS["AMBIGUOUS_PROFILE"])
        sel = sel.strip()
        if not _EMAIL.fullmatch(sel):
            raise ProfileLaunchError(retry.YOUTUBE_LAUNCH_NO_EMAIL)
        return sel

    def launch(self) -> None:
        app = APPS.get(browser())
        if app is None:
            raise ProfileLaunchError(
                retry.YOUTUBE_LAUNCH_FAILED.format(why=f"запуск умеет только Chrome, а мост — {browser()}")
            )
        cmd = launch_command(app, self.email())
        try:
            res = (self._run or _run)(cmd)  # `_run` — по имени при вызове: тесты подменяют его целиком
        except subprocess.TimeoutExpired:
            raise ProfileLaunchError(
                retry.YOUTUBE_LAUNCH_FAILED.format(why=f"open не ответил за {OPEN_TIMEOUT:.0f} с")
            ) from None
        except OSError as exc:
            raise ProfileLaunchError(
                retry.YOUTUBE_LAUNCH_FAILED.format(why=f"open не запустился ({exc.strerror})")
            ) from None
        if res.returncode != 0:
            tail = (res.stderr or res.stdout or "").strip().splitlines()
            why = f"open вернул {res.returncode}" + (f": {tail[-1][:200]}" if tail else "")
            raise ProfileLaunchError(retry.YOUTUBE_LAUNCH_FAILED.format(why=why))
