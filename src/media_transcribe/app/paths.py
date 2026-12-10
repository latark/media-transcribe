"""Пути службы (docs/architecture.md, «Задание», «Связь: сокет»).

`MT_HOME` переопределяет корень (`~/Library/Application Support/media-transcribe`), `MT_OUT` — папку готовых
результатов (`~/Documents/media-transcribe`); обе нужны тестам и запуску второй копии рядом с рабочей. Журнал
службы (stdout и stderr под launchd) — `~/Library/Logs/media-transcribe/service.log`, `MT_LOGS` меняет папку.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# sun_path в macOS — 104 байта вместе с завершающим нулём: длиннее 103 bind() откажет.
SOCKET_PATH_MAX = 103


@dataclass(frozen=True, slots=True)
class Paths:
    home: Path
    out_root: Path
    logs: Path | None = None  # None — ~/Library/Logs/media-transcribe

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Paths:
        e = os.environ if env is None else env
        user = Path.home()
        home = Path(e["MT_HOME"]) if e.get("MT_HOME") else user / "Library/Application Support/media-transcribe"
        out = Path(e["MT_OUT"]) if e.get("MT_OUT") else user / "Documents/media-transcribe"
        logs = Path(e["MT_LOGS"]) if e.get("MT_LOGS") else None
        return cls(home=home, out_root=out, logs=logs)

    @property
    def db(self) -> Path:
        return self.home / "queue.sqlite3"

    @property
    def socket(self) -> Path:
        return self.home / "mt.sock"

    @property
    def jobs(self) -> Path:
        return self.home / "jobs"

    @property
    def log(self) -> Path:
        return (self.logs or Path.home() / "Library/Logs/media-transcribe") / "service.log"

    @property
    def cache(self) -> Path:
        """Кэш шагов вне папок заданий (пост Telegram, скачанный на шаге сведений)."""
        return self.home / "cache"

    @property
    def procs(self) -> Path:
        """Журнал групп запущенных программ (`adapters/proc.py`): сироты упавшей службы завершаются при старте."""
        return self.home / "procs"

    def job_dir(self, job_id: int) -> Path:
        return self.jobs / str(job_id)

    def ensure_home(self) -> None:
        """Корень службы с правами 0700: в нём сокет и база."""
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.home.chmod(0o700)

    def check_socket_path(self) -> None:
        n = len(os.fsencode(self.socket))
        if n > SOCKET_PATH_MAX:
            raise ValueError(f"путь сокета {n} байт, macOS принимает не больше {SOCKET_PATH_MAX}: {self.socket}")
