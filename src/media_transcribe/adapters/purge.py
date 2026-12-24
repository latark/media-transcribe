"""`media-transcribe uninstall --dry-run | --purge` (docs/install.md, «Удаление»).

Список того, что убирает `--purge`, — один, в `plan()`: службу (LaunchAgent), приложение в `~/Applications`, корень
службы `MT_HOME` (база, задания, сокет), журнал, команду `uv tool` и ссылку навыка. `--dry-run` печатает тот же список
и что из него есть на диске, ничего не трогая.

Не трогается никогда (печатается, как убрать вручную): папка результатов `MT_OUT` (`~/Documents/media-transcribe`),
сертификат подписи в Связке и ключ Krisp. Защита путей (`_guard`) перед каждым удалением: путь строго внутри
домашней папки пользователя, не она сама, не совпадает с `MT_OUT` и не лежит в нём, не содержит его. Папки уходят
`shutil.rmtree` по точному списку; ссылка (в том числе ссылка на папку) удаляется как ссылка, её цель не трогается.
Навык, который не ссылка, а настоящая папка, не удаляется: на него предупреждение. Подмены (`launchctl`, `run`,
`user_home`, `is_tty`, `ask`) — для тестов: настоящие launchd, `uv` и домашнюю папку тесты не трогают.
"""

import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..app.paths import Paths
from . import launchagent, proc

APP_NAME = "MediaTranscribeBar"  # процесс приложения
APP_BUNDLE = "Media Transcribe.app"
APP_OLD = "MediaTranscribeBar.app"  # имя пакета до 22.12.2026
UV_TOOL = "media-transcribe"
CERT_NAME = "media-transcribe dev"
EXIT_ERROR, EXIT_USAGE = 1, 2
CMD_TIMEOUT = 60.0

type Run = Callable[[list[str]], subprocess.CompletedProcess[str]]
type Ask = Callable[[str], str]


class Refused(RuntimeError):
    """Путь не прошёл защиту: удалять его нельзя."""


@dataclass(frozen=True, slots=True)
class Item:
    """Строка плана. kind: service | app | dir | file | uvtool | link."""

    kind: str
    label: str
    path: Path | None  # None — у uvtool (не файл)
    exists: bool
    note: str = ""


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return proc.call(cmd, timeout=CMD_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def _present(path: Path) -> bool:
    return path.is_symlink() or path.exists()


def _uv_tool_installed(run: Run) -> bool:
    done = run(["uv", "tool", "list"])
    return done.returncode == 0 and any(line.split(" ")[0] == UV_TOOL for line in done.stdout.splitlines())


def skill_link(user_home: Path) -> Path:
    return user_home / ".claude/skills/media-transcribe"


def app_path(user_home: Path) -> Path:
    return user_home / "Applications" / APP_BUNDLE


def plan(paths: Paths, user_home: Path, run: Run) -> list[Item]:
    """Всё, что убирает `--purge`, в порядке удаления, и есть ли оно сейчас."""
    plist = launchagent.plist_path(user_home)
    log_dir = paths.log.parent
    app = app_path(user_home)
    skill = skill_link(user_home)
    skill_note = ""
    if skill.exists() and not skill.is_symlink():
        skill_note = "это папка, а не ссылка: не трогаю"
    items = [
        Item("service", "служба (LaunchAgent)", plist, _present(plist)),
        Item("app", "приложение в строке меню", app, _present(app)),
        *(
            [Item("app", "приложение в строке меню (старое имя)", old, True)]
            if _present(old := user_home / "Applications" / APP_OLD)
            else []
        ),
        Item("dir", "корень службы: база, задания, сокет", paths.home, _present(paths.home)),
        # MT_LOGS — папка по выбору владельца, в ней может быть чужое: тогда только service.log
        *(
            [Item("dir", "журнал службы", log_dir, _present(log_dir))]
            if paths.logs is None
            else [Item("file", "журнал службы", paths.log, _present(paths.log))]
        ),
        Item("uvtool", "команда для агентов (uv tool)", None, _uv_tool_installed(run)),
        Item("link", "ссылка навыка Claude Code", skill, _present(skill), skill_note),
    ]
    return items


def never_touched(paths: Paths) -> list[str]:
    return [
        f"{paths.out_root} — ваши результаты (расшифровки и кадры): не трогаю никогда; убрать — только вручную",
        f'сертификат подписи «{CERT_NAME}» в Связке: не трогаю; вручную: security delete-identity -c "{CERT_NAME}"',
        "ключ Krisp в Связке (служба media-transcribe-krisp, прежнее имя expert-corpus-krisp): не трогаю; вручную, "
        "если он больше не нужен: security delete-generic-password -s media-transcribe-krisp -a token",
        "мост, профиль Chrome для YouTube, тестовая встреча «mt: probe» в Krisp — отдельные проекты и ваш аккаунт",
    ]


def _under(path: Path, root: Path) -> bool:
    return path != root and root in path.parents


def _guard(path: Path, user_home: Path, out_root: Path) -> Path:
    """Путь к удалению или `Refused`. Конечное имя не раскрывается (ссылка удаляется как ссылка)."""
    base = user_home.resolve()
    target = path.parent.resolve() / path.name
    out = out_root.resolve()
    if not _under(target, base):
        raise Refused(f"{path}: не внутри домашней папки {base}")
    if target == out or out in target.parents or target in out.parents:
        raise Refused(f"{path}: это папка результатов {out_root}, лежит в ней или содержит её")
    return target


def _delete(item: Item, user_home: Path, out_root: Path) -> None:
    if item.path is None:
        raise Refused(f"{item.label}: нет пути")
    target = _guard(item.path, user_home, out_root)
    if target.is_symlink():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink(missing_ok=True)


def _say(status: str, text: str) -> None:
    print(f"{status}: {text}")


def _show(items: list[Item], paths: Paths) -> None:
    for it in items:
        where = str(it.path) if it.path else UV_TOOL
        state = "есть" if it.exists else "нет"
        note = f" — {it.note}" if it.note else ""
        print(f"  [{state}] {it.label}: {where}{note}")
    print("Не трогаю:")
    for line in never_touched(paths):
        print(f"  - {line}")


def _purge_item(
    it: Item,
    paths: Paths,
    user_home: Path,
    run: Run,
    launchctl: launchagent.Launchctl | None,
) -> bool:
    if it.note:
        _say("пропущено", f"{it.label}: {it.path} — {it.note}")
        return True
    if not it.exists:
        _say("пропущено", f"{it.label}: уже нет")
        return True
    try:
        if it.kind == "service":
            launchagent.uninstall(launchctl=launchctl)  # bootout и plist
        elif it.kind == "app":
            run(["pkill", "-x", APP_NAME])  # выйти из приложения; не запущено — код 1, не ошибка
            _delete(it, user_home, paths.out_root)
        elif it.kind == "uvtool":
            done = run(["uv", "tool", "uninstall", UV_TOOL])
            if done.returncode != 0:
                _say("не ок", f"{it.label}: uv tool uninstall: код {done.returncode}: {done.stderr.strip()[-200:]}")
                return False
        else:
            _delete(it, user_home, paths.out_root)
    except (Refused, launchagent.LaunchError, OSError) as exc:
        _say("не ок", f"{it.label}: {exc}")
        return False
    _say("ок", f"{it.label} убрано")
    return True


def run_purge(  # noqa: PLR0913 — подмены для тестов
    paths: Paths,
    *,
    dry_run: bool = False,
    yes: bool = False,
    user_home: Path | None = None,
    is_tty: Callable[[], bool] | None = None,
    ask: Ask = input,
    run: Run | None = None,
    launchctl: launchagent.Launchctl | None = None,
) -> int:
    """`uninstall --dry-run` (`dry_run`) и `--purge`. Код: 0 — готово, 1 — часть не убрана, 2 — нет подтверждения."""
    home = user_home or Path.home()
    run = run or _run  # не в умолчании аргумента: тест подменяет `_run`
    items = plan(paths, home, run)
    if dry_run:
        print("Что убрал бы `uninstall --purge` (ничего не трогаю):")
        _show(items, paths)
        return 0
    tty = (is_tty or sys.stdin.isatty)()
    print("Будет убрано:")
    _show(items, paths)
    if not yes:
        if not tty:
            print("uninstall --purge: без терминала нужен --yes (список выше — что будет убрано)", file=sys.stderr)
            return EXIT_USAGE
        if ask("Убрать это? [y/N] ").strip().lower() not in ("y", "yes", "д", "да"):
            print("отменено: ничего не тронуто")
            return EXIT_USAGE
    results = [_purge_item(it, paths, home, run, launchctl) for it in items]
    print("Остаётся (уберите вручную, если нужно):")
    for line in never_touched(paths):
        print(f"  - {line}")
    return 0 if all(results) else EXIT_ERROR
