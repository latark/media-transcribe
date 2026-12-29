"""LaunchAgent службы `com.latark.media-transcribe` (docs/architecture.md, «Нагрузка»).

Класс `ProcessType=Standard`, `LowPriorityIO`, `Nice=10`: не `Background` — его macOS душит до остановки (yt-dlp
за 150 с не получил сведений, обычным процессом — 7 с; старт службы — почти 2 мин; проверено 06.12.2026).
Перезапуск только после падения или выхода с ошибкой: `KeepAlive={Crashed: true, SuccessfulExit: false}`.
Ключи launchd чувствительны к регистру, неизвестные он молча игнорирует — поэтому ключи проверяет тест.

Запуск — `<python> -P -m media_transcribe serve`, где python — `service_python()`: `.venv/bin/python` проекта, если
пакет загружен из папки проекта (`uv run` или editable-копия `uv tool install -e`, которую ставят агентам в PATH),
иначе тот, кем запущен `install` (`sys.executable`). Так служба не уезжает на python копии инструмента.
Рабочая папка — корень службы. stdout и stderr — `~/Library/Logs/media-transcribe/service.log`: папку launchd
сам не создаёт, её создаёт `install`. `MT_HOME` и `MT_OUT` пишутся в окружение службы явно — служба работает с
теми же папками, что видел `install`.

Переустановка: `bootout` прежней службы возвращается раньше, чем её процесс вышел (служба гасит задания), и
`bootstrap` в это время падает с кодом 5 («Input/output error»). Поэтому после `bootout` — ожидание, пока
`launchctl print gui/<uid>/<метка>` перестанет находить службу (до `GONE_WAIT` с), и `bootstrap` с повтором при
коде 5 (`BOOTSTRAP_TRIES` раз через `BOOTSTRAP_PAUSE` с). Другой код или повторы кончились — `LaunchError` с
выводом launchctl.
"""

import os
import plistlib
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from ..app.paths import Paths
from . import proc

LABEL = "com.latark.media-transcribe"
# Разовая задача обновления из приложения: отдельная от службы и приложения — обновление перезапускает оба.
UPDATE_LABEL = "com.latark.media-transcribe.update"
# ffmpeg и yt-dlp из Homebrew: у launchd свой короткий PATH.
SERVICE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
GONE_WAIT = 30.0  # сколько ждать выхода прежней службы после bootout, с
GONE_POLL = 0.5
BOOTSTRAP_TRIES = 5
BOOTSTRAP_PAUSE = 2.0
EIO = 5  # код bootstrap, пока прежняя служба ещё выгружается

type Launchctl = Callable[[list[str]], subprocess.CompletedProcess[str]]
type Sleep = Callable[[float], None]
type Clock = Callable[[], float]


class LaunchError(RuntimeError):
    """launchctl не загрузил службу: код и вывод."""


def plist_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / "Library/LaunchAgents" / f"{LABEL}.plist"


def plist_data(paths: Paths, python: str | None = None) -> dict[str, object]:
    return {
        "Label": LABEL,
        # -P: не брать модули из рабочей папки (CWE-427)
        "ProgramArguments": [python or sys.executable, "-P", "-m", "media_transcribe", "serve"],
        "RunAtLoad": True,
        "KeepAlive": {"Crashed": True, "SuccessfulExit": False},
        "ProcessType": "Standard",
        "LowPriorityIO": True,
        "Nice": 10,
        "WorkingDirectory": str(paths.home),
        "StandardOutPath": str(paths.log),
        "StandardErrorPath": str(paths.log),
        "EnvironmentVariables": {
            "PATH": SERVICE_PATH,
            "MT_HOME": str(paths.home),
            "MT_OUT": str(paths.out_root),
            "PYTHONUNBUFFERED": "1",  # строки журнала службы — сразу в файл
        },
    }


def service_python(package_file: Path | None = None, fallback: str | None = None) -> str:
    """Python службы: `.venv/bin/python` проекта, из которого загружен пакет (`<проект>/src/media_transcribe`),
    если он есть; иначе `fallback` (`sys.executable`). Подмены — для тестов."""
    here = package_file or Path(__file__).resolve().parents[1] / "__init__.py"
    venv = here.resolve().parents[2] / ".venv" / "bin" / "python"
    return str(venv) if venv.is_file() else (fallback or sys.executable)


def plist_bytes(paths: Paths, python: str | None = None) -> bytes:
    return plistlib.dumps(plist_data(paths, python), sort_keys=False)


def install(
    paths: Paths,
    *,
    launchctl: Launchctl | None = None,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
) -> Path:
    """Пишет plist и загружает службу в сеанс пользователя (`launchctl bootstrap`); прежнюю — выгружает и ждёт
    её выхода (шапка модуля). `launchctl`, `sleep`, `clock` — подмены для тестов."""
    run = launchctl or _launchctl
    paths.ensure_home()
    paths.log.parent.mkdir(parents=True, exist_ok=True)
    dest = plist_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(plist_bytes(paths, service_python()))
    part.replace(dest)
    run(["bootout", _target()])  # прежняя версия, если была; её нет — не ошибка
    wait_gone(run, sleep, clock)
    for attempt in range(1, BOOTSTRAP_TRIES + 1):
        done = run(["bootstrap", _domain(), str(dest)])
        if done.returncode == 0:
            return dest
        if done.returncode != EIO or attempt == BOOTSTRAP_TRIES:
            tail = (done.stderr or done.stdout).strip()[-300:]
            tries = f" после {attempt} попыток" if attempt > 1 else ""
            raise LaunchError(f"launchctl bootstrap: код {done.returncode}{tries}: {tail or 'без вывода'}")
        sleep(BOOTSTRAP_PAUSE)
    raise AssertionError("недостижимо")


def wait_gone(run: Launchctl, sleep: Sleep = time.sleep, clock: Clock = time.monotonic, label: str = LABEL) -> bool:
    """Ждёт, пока `launchctl print` перестанет находить службу, но не дольше `GONE_WAIT`. True — службы нет."""
    deadline = clock() + GONE_WAIT
    while run(["print", _target(label)]).returncode == 0:
        if clock() >= deadline:
            return False  # не дождались — bootstrap повторится сам при коде 5
        sleep(GONE_POLL)
    return True


def uninstall(*, launchctl: Launchctl | None = None, sleep: Sleep = time.sleep) -> Path:
    """Выгружает службу и удаляет plist; база и папки заданий остаются."""
    run = launchctl or _launchctl
    dest = plist_path()
    run(["bootout", _target()])
    wait_gone(run, sleep)
    dest.unlink(missing_ok=True)
    return dest


def _domain() -> str:
    return f"gui/{os.getuid()}"


def installed_from(paths: Paths, project: Path, home: Path | None = None) -> Mapping[str, str] | None:
    """Служба этого пользователя поставлена из этой папки проекта и с этим корнем: только такую обновление
    перезапускает (чужую копию, например проверочную, — никогда). Вернёт окружение из её plist или None."""
    try:
        data = plistlib.loads(plist_path(home).read_bytes())
        python = Path(data["ProgramArguments"][0])
        env = {str(k): str(v) for k, v in data["EnvironmentVariables"].items()}
        mt_home = Path(env["MT_HOME"])
    except OSError, plistlib.InvalidFileException, AttributeError, KeyError, IndexError, TypeError, ValueError:
        return None
    # python из `.venv` — ссылка на общий интерпретатор: сравниваются пути как записаны, без разворота ссылок
    return env if mt_home == paths.home and python.is_relative_to(project) else None


def stop_service(*, launchctl: Launchctl | None = None, sleep: Sleep = time.sleep) -> None:
    """Выгрузить службу и дождаться выхода; plist остаётся (вернёт `install`)."""
    run = launchctl or _launchctl
    run(["bootout", _target()])
    wait_gone(run, sleep)


def start_update(
    paths: Paths, python: str, env: Mapping[str, str], *, launchctl: Launchctl | None = None, sleep: Sleep = time.sleep
) -> Path:
    """Разовая задача launchd `python -P -m media_transcribe update`; вывод — `update.log` рядом с журналом службы."""
    run = launchctl or _launchctl
    paths.ensure_home()
    paths.log.parent.mkdir(parents=True, exist_ok=True)
    log = str(paths.log.with_name("update.log"))
    dest = paths.home / "update.plist"
    data = {
        "Label": UPDATE_LABEL,
        "ProgramArguments": [python, "-P", "-m", "media_transcribe", "update"],
        "RunAtLoad": True,
        "WorkingDirectory": str(paths.home),
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": {**env, "PYTHONUNBUFFERED": "1"},
    }
    dest.write_bytes(plistlib.dumps(data, sort_keys=False))
    run(["bootout", _target(UPDATE_LABEL)])  # прошлая, уже кончившаяся задача остаётся загруженной
    wait_gone(run, sleep, label=UPDATE_LABEL)
    done = run(["bootstrap", _domain(), str(dest)])
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip()[-300:]
        raise LaunchError(f"launchctl bootstrap: код {done.returncode}: {tail or 'без вывода'}")
    return dest


def _target(label: str = LABEL) -> str:
    return f"{_domain()}/{label}"


def _launchctl(args: list[str]) -> subprocess.CompletedProcess[str]:
    return proc.call(["/bin/launchctl", *args], timeout=60)
