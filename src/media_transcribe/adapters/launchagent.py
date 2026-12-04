"""LaunchAgent службы `com.latark.media-transcribe` (docs/architecture.md, «Нагрузка»).

Фоновый класс: `ProcessType=Background`, `LowPriorityIO`, `Nice=10`; перезапуск только после падения или
выхода с ошибкой: `KeepAlive={Crashed: true, SuccessfulExit: false}`. Ключи launchd чувствительны к регистру,
неизвестные он молча игнорирует — поэтому ключи проверяет тест.
"""

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from ..app.paths import Paths

LABEL = "com.latark.media-transcribe"
# ffmpeg и yt-dlp из Homebrew: у launchd свой короткий PATH.
SERVICE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def plist_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / "Library/LaunchAgents" / f"{LABEL}.plist"


def plist_data(paths: Paths, python: str | None = None) -> dict[str, object]:
    return {
        "Label": LABEL,
        "ProgramArguments": [python or sys.executable, "-m", "media_transcribe", "serve"],
        "RunAtLoad": True,
        "KeepAlive": {"Crashed": True, "SuccessfulExit": False},
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "WorkingDirectory": str(paths.home),
        "StandardOutPath": str(paths.log),
        "StandardErrorPath": str(paths.log),
        "EnvironmentVariables": {"PATH": SERVICE_PATH},
    }


def plist_bytes(paths: Paths, python: str | None = None) -> bytes:
    return plistlib.dumps(plist_data(paths, python), sort_keys=False)


def install(paths: Paths) -> Path:
    """Пишет plist и загружает службу в сеанс пользователя (`launchctl bootstrap`)."""
    paths.ensure_home()
    dest = plist_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(plist_bytes(paths))
    part.replace(dest)
    _launchctl("bootout", f"{_domain()}/{LABEL}", check=False)  # прежняя версия, если была
    _launchctl("bootstrap", _domain(), str(dest), check=True)
    return dest


def uninstall() -> Path:
    """Выгружает службу и удаляет plist; база и папки заданий остаются."""
    dest = plist_path()
    _launchctl("bootout", f"{_domain()}/{LABEL}", check=False)
    dest.unlink(missing_ok=True)
    return dest


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*args: str, check: bool) -> None:
    subprocess.run(["/bin/launchctl", *args], check=check, capture_output=True, text=True)  # noqa: S603
