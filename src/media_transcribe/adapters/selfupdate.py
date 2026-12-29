"""`media-transcribe update` (ADR 0012): обновление установки из клона репозитория до последнего релиза.

Две половины. Первая — код, который стоит сейчас: узнать релиз, дать службе доделать идущий шаг (пауза очереди
`update`), снять копию базы, переставить код на тег и `uv sync`. Вторая — `update --finish` уже **новым** кодом
отдельным процессом: программы Homebrew, команда `uv tool`, модели, служба, приложение, снятие паузы, `doctor`.
Между половинами — файл `<MT_HOME>/update.json`: его формат меняется только добавлением полей.

Служба перезапускается, только если её plist указывает на эту папку и этот `MT_HOME`. Ничего не удаляется.
"""

import contextlib
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Generator
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol, cast

from .. import __version__
from ..app.paths import Paths
from ..app.ports import JSON
from ..core import engine, releases
from ..core import errors as E
from ..core.errors import MTError
from . import asr_setup, launchagent, pot, proc, store
from . import releases as remote
from .local_asr import MacAsr, asr_root
from .socket_client import Client, NotRunning

PAUSE = "update"
STATE_FILE = "update.json"
APP_NAME = "Media Transcribe.app"
WAIT = 3600.0  # сколько ждать конца идущего шага, с
POLL = 2.0
RESUME_WAIT = 60.0  # служба после перезапуска открывает сокет не сразу
GIT_TIMEOUT = 300.0
SYNC_TIMEOUT = 30 * 60.0
BUILD_TIMEOUT = 45 * 60.0
STARTING = 120.0  # задача из приложения ещё не записала свой pid


class StillRunning(MTError):
    """Идущий шаг не кончился за отведённое время: обновление не начиналось (код выхода 6)."""


class Link(Protocol):
    hello: JSON

    def request(self, op: str, args: JSON | None = None) -> JSON: ...

    def close(self) -> None: ...


def _project() -> Path | None:
    root = Path(__file__).resolve().parents[3]
    return root if (root / "pyproject.toml").is_file() else None


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return proc.call(cmd, timeout=timeout)


def _stream(cmd: list[str], timeout: float, cwd: Path) -> int:
    """Программа с выводом в терминал или в `update.log`; не кончилась за `timeout` — код 124."""
    p = proc.spawn(cmd, stdin=subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr, cwd=cwd)
    try:
        return p.wait(timeout)
    except subprocess.TimeoutExpired:
        proc.stop(p)
        return 124
    except BaseException:
        proc.stop(p)
        raise
    finally:
        proc.release(p)


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _connect(path: Path) -> Link:
    return Client(path)


@dataclass(slots=True)
class Env:
    """Всё, что обновление берёт снаружи; тесты подменяют поля."""

    paths: Paths
    project: Path | None = field(default_factory=_project)
    user: Path = field(default_factory=Path.home)
    say: Callable[[str], None] = _say
    run: Callable[[list[str], float], subprocess.CompletedProcess[str]] = _run
    stream: Callable[[list[str], float, Path], int] = _stream  # команда, предел, рабочая папка
    connect: Callable[[Path], Link] = _connect
    latest: Callable[[], releases.Release | None] = remote.latest
    launchctl: launchagent.Launchctl | None = None
    install: Callable[[Paths], Path] = launchagent.install
    sleep: Callable[[float], None] = launchagent.time.sleep
    clock: Callable[[], float] = launchagent.time.monotonic
    which: Callable[[str], str | None] = shutil.which
    asr: MacAsr = field(default_factory=lambda: MacAsr(asr_root()))
    pot: pot.Pot = field(default_factory=lambda: pot.Pot(asr_root()))
    doctor: Callable[[], list[str]] | None = None  # строки с проблемами; подставляет CLI


# --- состояние ---


def read_state(paths: Paths) -> JSON:
    try:
        data = json.loads((paths.home / STATE_FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return cast(JSON, data) if isinstance(data, dict) else {}


def write_state(paths: Paths, state: JSON) -> None:
    paths.ensure_home()
    part = paths.home / f"{STATE_FILE}.part"
    part.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    part.replace(paths.home / STATE_FILE)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def state_view(paths: Paths) -> JSON:
    """Итог последнего обновления для службы и приложения: `state` idle | running | done | failed | rolled_back."""
    state = read_state(paths)
    status, message = state.get("status"), state.get("message")
    if status == "running":
        pid = state.get("pid")
        if isinstance(pid, int):
            dead = not _alive(pid)
        else:
            started = str(state.get("started") or "")
            try:
                age = (datetime.now().astimezone() - datetime.fromisoformat(started)).total_seconds()
            except ValueError:
                age = STARTING + 1
            dead = age > STARTING
        if dead:
            status, message = "failed", "обновление прервано; повторите или смотрите update.log"
    return {"state": status if isinstance(status, str) else "idle", "message": message}


@contextlib.contextmanager
def _lock(paths: Paths) -> Generator[None]:
    paths.ensure_home()
    with (paths.home / "update.lock").open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise MTError(E.BAD_REQUEST, "обновление уже идёт") from None
        yield


# --- git ---


def clone_of(env: Env) -> Path:
    """Папка клона, из которого работает программа; другая установка обновляется не этой командой."""
    if env.project is None or not (env.project / ".git").exists():
        how = f"git clone https://github.com/{releases.REPO} && cd media-transcribe && make bootstrap"
        raise MTError(E.UNSUPPORTED, f"эта копия стоит не из git-клона, обновить её нечем. Поставьте из клона: {how}")
    return env.project


def _git(env: Env, project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return env.run(["git", "-C", str(project), *args], GIT_TIMEOUT)


def _need(done: subprocess.CompletedProcess[str], what: str) -> str:
    if done.returncode != 0:
        tail = (done.stderr or done.stdout or "").strip()[-300:]
        raise MTError(E.INTERNAL, f"{what}: код {done.returncode}: {tail}")
    return (done.stdout or "").strip()


def _head(env: Env, project: Path) -> str:
    return _need(_git(env, project, "rev-parse", "HEAD"), "git rev-parse")


def _branch(env: Env, project: Path) -> str:
    """Ветка клона; пусто — HEAD отсоединён (стоит на теге)."""
    done = _git(env, project, "symbolic-ref", "--short", "-q", "HEAD")
    branch = (done.stdout or "").strip() if done.returncode == 0 else ""
    if branch not in ("", "main"):
        raise MTError(E.BAD_REQUEST, f"в {project} открыта ветка {branch}: переключитесь на main и повторите")
    return branch


def _clean(env: Env, project: Path) -> None:
    changed = _need(_git(env, project, "status", "--porcelain", "--untracked-files=no"), "git status")
    if changed:
        names = ", ".join(line[3:] for line in changed.splitlines()[:5])
        raise MTError(E.BAD_REQUEST, f"в {project} есть свои правки ({names}): сохраните их (git stash) и повторите")


def _target(env: Env, project: Path, release: releases.Release) -> str:
    ref = f"refs/tags/{release.tag}"
    _need(_git(env, project, "fetch", "--quiet", "origin", f"{ref}:{ref}"), f"git fetch {release.tag}")
    return _need(_git(env, project, "rev-parse", f"{ref}^{{commit}}"), "git rev-parse")


def _ancestor(env: Env, project: Path, old: str, new: str) -> bool:
    return _git(env, project, "merge-base", "--is-ancestor", old, new).returncode == 0


def _sync(env: Env, project: Path) -> None:
    code = env.stream([asr_setup.find_uv(), "--directory", str(project), "sync", "--frozen"], SYNC_TIMEOUT, project)
    if code != 0:
        raise MTError(E.INTERNAL, f"uv sync: код {code} (вывод выше)")


# --- служба и очередь ---


def _queue(link: Link) -> JSON:
    raw = link.request("status").get("queue")
    return cast(JSON, raw) if isinstance(raw, dict) else {}


def drain(env: Env, *, now: bool, wait: float) -> str | None:
    """Служба перестаёт начинать шаги и доделывает идущий (`now` — не ждать: шаг начнётся заново после перезапуска).
    Вернёт причину паузы, которую надо потом снять; службы нет — None."""
    try:
        link = env.connect(env.paths.socket)
    except NotRunning:
        return None
    try:
        caps = cast(list[object], link.hello.get("caps") or [])
        reason = PAUSE if PAUSE in caps else "user"  # служба старше 0.2.0 причины `update` не знает
        had = reason in cast(list[object], _queue(link).get("pause_reasons") or [])
        link.request("pause", {"reason": reason})
        added = reason if reason == PAUSE or not had else None
        if now:
            return added
        deadline, said = env.clock() + wait, False
        while _queue(link).get("running"):
            if env.clock() >= deadline:
                if added:
                    link.request("resume", {"reason": added})
                hint = "повторите позже или с --now (идущий шаг начнётся заново)"
                raise StillRunning(E.UNAVAILABLE, f"идущий шаг не кончился за {wait / 60:.0f} мин: {hint}")
            if not said:
                env.say("Жду конца идущего шага расшифровки (новые не начинаются)…")
                said = True
            env.sleep(POLL)
        return added
    finally:
        link.close()


def resume(env: Env, reason: str | None) -> bool:
    """Снять паузу обновления; служба могла только что перезапуститься — ждём сокет."""
    if reason is None:
        return True
    deadline = env.clock() + RESUME_WAIT
    while True:
        try:
            link = env.connect(env.paths.socket)
            try:
                link.request("resume", {"reason": reason})
            finally:
                link.close()
        except NotRunning, OSError, MTError:
            if env.clock() >= deadline:
                return False
            env.sleep(POLL)
        else:
            return True


# --- обновление и откат ---


def check(env: Env) -> JSON:
    try:
        found = env.latest()
    except (OSError, ValueError) as exc:
        raise MTError(E.NETWORK, f"не получилось узнать последнюю версию: {exc}") from None
    return {
        "current": __version__,
        "latest": found.version if found else None,
        "available": bool(found and releases.newer(found.version, __version__)),
        "url": found.url if found else None,
    }


# Что обновление помнит для отката: переносится из прошлого состояния, пока код не сменён.
_POINT = ("from", "to", "db_backup", "db_schema")


def _begin(env: Env, *, rollback: bool) -> JSON:
    """Состояние «идёт» — сразу, до паузы очереди: по нему служба отличает живое обновление от прерванного."""
    old = read_state(env.paths)
    state: JSON = {key: old[key] for key in _POINT if key in old}
    state |= {"schema": 1, "status": "running", "pid": os.getpid(), "started": _now(), "pause": None}
    state |= {"rollback": rollback, "message": None}
    write_state(env.paths, state)
    return state


@contextlib.contextmanager
def _recorded(env: Env, state: JSON) -> Generator[None]:
    """Неудача первой половины: записать причину и снять паузу очереди."""
    try:
        yield
    except BaseException as exc:
        why = exc.message if isinstance(exc, MTError) else f"{type(exc).__name__}: {exc}"
        write_state(env.paths, state | {"status": "failed", "message": why[:500], "finished": _now()})
        resume(env, cast("str | None", state.get("pause")))
        raise


def apply(env: Env, *, local: bool = False, now: bool = False, wait: float = WAIT) -> JSON:
    """Обновить до последнего релиза; `local` — без скачивания, переприменить стоящий код (после своего git pull).
    Вернёт состояние: `status` current | done | failed."""
    project = clone_of(env)
    with _lock(env.paths):
        state = _begin(env, rollback=False)
        with _recorded(env, state):
            head = _head(env, project)
            target, version, branch = head, __version__, ""
            if not local:
                try:
                    found = env.latest()
                except (OSError, ValueError) as exc:
                    raise MTError(E.NETWORK, f"не получилось узнать последнюю версию: {exc}") from None
                if found is None:
                    raise MTError(E.NOT_FOUND, "опубликованных версий пока нет")
                branch, version = _branch(env, project), found.version
                target = _target(env, project, found)
                if _ancestor(env, project, target, head):
                    env.say(f"Уже стоит {version} или новее. Переприменить стоящий код: update --local")
                    write_state(env.paths, state | {"status": "done", "finished": _now()})
                    return {"status": "current", "from": {"version": __version__}, "to": {"version": version}}
                _clean(env, project)
                if not _ancestor(env, project, head, target):
                    hint = f"в {project} свои коммиты, которых нет в {found.tag}: обновите вручную"
                    raise MTError(E.BAD_REQUEST, hint)
                env.say(f"Обновляю {__version__} → {version}. Что изменилось: {found.url}")
            state["pause"] = drain(env, now=now, wait=wait)
            write_state(env.paths, state)
            if target != head:
                point: JSON = {
                    "from": {"version": __version__, "commit": head},
                    "to": {"version": version, "commit": target},
                }
                if env.paths.db.is_file():
                    dest = env.paths.home / "backups" / f"queue-before-{version}.sqlite3"
                    store.backup(env.paths.db, dest)
                    point |= {"db_backup": str(dest), "db_schema": store.schema_of(dest)}
                move = ("merge", "--ff-only", "--quiet", target) if branch else ("checkout", "--quiet", target)
                _need(_git(env, project, *move), "git")
                try:
                    _sync(env, project)
                except MTError:  # новый код без своих зависимостей не оставляем
                    back = ("reset", "--keep", "--quiet", head) if branch else ("checkout", "--quiet", head)
                    _need(_git(env, project, *back), "git (возврат)")
                    _sync(env, project)
                    raise
                for key in _POINT:
                    state.pop(key, None)
                state |= point
                write_state(env.paths, state)
            else:
                _sync(env, project)
            return _second_half(env, project)


def _second_half(env: Env, project: Path) -> JSON:
    python = project / ".venv" / "bin" / "python"
    # -P и своя рабочая папка: модули не берутся из папки, откуда позвали update (CWE-427)
    cmd = [str(python), "-P", "-m", "media_transcribe", "update", "--finish"]
    code = env.stream(cmd, BUILD_TIMEOUT * 2, project)
    state = read_state(env.paths)
    if state.get("status") == "running":  # вторая половина не дошла до конца
        state |= {"status": "failed", "message": f"update --finish: код {code}", "finished": _now()}
        write_state(env.paths, state)
        resume(env, cast("str | None", state.get("pause")))
    return state


def rollback(env: Env, *, yes: bool = False, now: bool = False, wait: float = WAIT) -> JSON:
    """Вернуть версию, которая стояла до последнего обновления; базу новой схемы — из копии (с `yes`)."""
    project = clone_of(env)
    with _lock(env.paths):
        last = read_state(env.paths)
        old, new = cast(JSON, last.get("from") or {}), cast(JSON, last.get("to") or {})
        if not old.get("commit") or old.get("commit") == new.get("commit"):
            raise MTError(E.NOT_FOUND, "откатывать нечего: обновлений на этом Mac не было")
        if _head(env, project) != new["commit"]:
            raise MTError(E.BAD_REQUEST, f"код в {project} не тот, что поставило обновление: откатите вручную (git)")
        _clean(env, project)
        branch = _branch(env, project)
        backup_path = last.get("db_backup")
        restore = bool(
            env.paths.db.is_file()
            and isinstance(backup_path, str)
            and Path(backup_path).is_file()
            and store.schema_of(env.paths.db) > int(cast(int, last.get("db_schema") or 0))
        )
        if restore and not yes:
            lost = "задания и настройки, изменённые после обновления, пропадут (расшифровки на диске остаются)"
            raise MTError(E.BAD_REQUEST, f"новая версия сменила базу очереди; при откате {lost}. Согласны — с --yes")
        state = _begin(env, rollback=True)
        with _recorded(env, state):
            state["pause"] = drain(env, now=now, wait=wait)
            write_state(env.paths, state)
            if restore:
                _stop_for_restore(env, project)
            back = ("reset", "--keep", "--quiet") if branch else ("checkout", "--quiet")
            _need(_git(env, project, *back, str(old["commit"])), "git")
            _sync(env, project)
            if restore:
                store.backup(env.paths.db, env.paths.home / "backups" / "queue-rolled-back.sqlite3")
                store.backup(Path(cast(str, backup_path)), env.paths.db)
                env.say("База очереди возвращена из копии, снятой перед обновлением")
            for key in _POINT:
                state.pop(key, None)
            state |= {"from": new, "to": old}
            write_state(env.paths, state)
            return _second_half(env, project)


def _stop_for_restore(env: Env, project: Path) -> None:
    if launchagent.installed_from(env.paths, project, env.user):
        launchagent.stop_service(launchctl=env.launchctl, sleep=env.sleep)
    try:
        env.connect(env.paths.socket).close()
    except NotRunning:
        return
    raise MTError(E.BAD_REQUEST, "служба всё ещё работает: остановите её и повторите откат")


# --- вторая половина (новый код) ---


def finish(env: Env) -> JSON:
    """Привести всё остальное в соответствие стоящему коду. Шаг не вышел — остальные идут дальше."""
    project = clone_of(env)
    state = read_state(env.paths)
    failed: list[str] = []
    steps: list[tuple[str, Callable[[Env, Path], None]]] = [
        ("программы Homebrew", _brew),
        ("команда media-transcribe", _tool),
        ("модели на Mac", _models),
        ("служба", _service),
        ("приложение", _app),
    ]
    for name, step in steps:
        try:
            step(env, project)
        except Exception as exc:  # один шаг не отменяет остальные
            why = exc.message if isinstance(exc, MTError) else f"{type(exc).__name__}: {exc}"
            failed.append(f"{name}: {why}")
            env.say(f"не ок: {name}: {why}")
    if not resume(env, cast("str | None", state.get("pause"))):
        failed.append("очередь осталась на паузе: служба не отвечает (media-transcribe resume)")
    if env.doctor is not None:
        for line in env.doctor():
            env.say(line)
    status = "failed" if failed else "rolled_back" if state.get("rollback") else "done"
    state |= {"status": status, "message": "; ".join(failed)[:500] or None, "finished": _now()}
    write_state(env.paths, state)
    return state


def _checked(env: Env, cmd: list[str], timeout: float, cwd: Path) -> None:
    code = env.stream(cmd, timeout, cwd)
    if code != 0:
        raise MTError(E.INTERNAL, f"код {code} (вывод выше)")


def _brew(env: Env, project: Path) -> None:
    brew, brewfile = env.which("brew"), project / "Brewfile"
    if brew is None or not brewfile.is_file():
        return
    flags = ["--no-upgrade", f"--file={brewfile}"]
    if env.run([brew, "bundle", "check", *flags], GIT_TIMEOUT).returncode != 0:
        _checked(env, [brew, "bundle", *flags], BUILD_TIMEOUT, project)


def _tool(env: Env, project: Path) -> None:
    """Копия `uv tool install -e` берёт код из папки сама, а новые зависимости — только после переустановки."""
    uv = asr_setup.find_uv()
    done = env.run([uv, "tool", "dir"], GIT_TIMEOUT)
    receipt = Path(_need(done, "uv tool dir")) / "media-transcribe" / "uv-receipt.toml"
    if not receipt.is_file():
        return
    data = tomllib.loads(receipt.read_text(encoding="utf-8"))
    reqs = cast(list[dict[str, Any]], data.get("tool", {}).get("requirements", []))
    if any(r.get("editable") == str(project) for r in reqs):
        _checked(env, [uv, "tool", "install", "--force", "--editable", str(project)], SYNC_TIMEOUT, project)


def _models(env: Env, project: Path) -> None:
    """Только то, что уже было поставлено `setup`: окружение, модели и PO-токены под новые закреплённые версии."""
    marked = [m for m in engine.MODELS if env.asr.mark(m)]
    stale = [m for m in marked if env.asr.ready(m) is not None]
    if marked and not asr_setup.venv_current(env.asr):
        stale = marked
    if stale:
        env.say(f"Обновляю модели: {', '.join(stale)}")
        asr_setup.setup(env.asr, stale, env.say)
    if env.pot.marker.is_file() and env.pot.version() != pot.VERSION:
        pot.setup_pot(env.pot, env.say)


def _service(env: Env, project: Path) -> None:
    plist = launchagent.installed_from(env.paths, project, env.user)
    if plist is not None:
        env.say("Перезапускаю службу")
        out = plist.get("MT_OUT")  # папку расшифровок службы обновление не меняет
        env.install(replace(env.paths, out_root=Path(out)) if out else env.paths)
        return
    try:
        env.connect(env.paths.socket).close()
    except NotRunning:
        return
    env.say("Служба запущена не из этой папки или не через launchd: перезапустите её сами")


def _app(env: Env, project: Path) -> None:
    if (env.user / "Applications" / APP_NAME).is_dir():
        env.say("Обновляю приложение в строке меню")
        script = str(project / "tools" / "bootstrap.sh")
        _checked(env, ["/bin/bash", script, "--app-only"], BUILD_TIMEOUT, project)


# --- для службы (порт `app.ports.Updates`) ---


class ServiceUpdates:
    def __init__(self, paths: Paths) -> None:
        self.paths = paths
        self.auto = os.environ.get("MT_UPDATE_CHECK") != "0"

    def latest(self) -> releases.Release | None:
        return remote.latest()

    def state(self) -> JSON:
        return state_view(self.paths)

    def start(self) -> None:
        """Запустить `update` отдельной задачей launchd (служба и приложение в ходе него перезапускаются)."""
        env = Env(self.paths)
        project = clone_of(env)
        if state_view(self.paths)["state"] == "running":
            raise MTError(E.BAD_REQUEST, "обновление уже идёт")
        uv_dir = str(Path(asr_setup.find_uv()).parent)
        variables = {
            "PATH": f"{uv_dir}:{launchagent.SERVICE_PATH}",
            "HOME": str(env.user),
            "MT_HOME": str(self.paths.home),
            "MT_OUT": str(self.paths.out_root),
        }
        if self.paths.logs is not None:
            variables["MT_LOGS"] = str(self.paths.logs)
        write_state(self.paths, read_state(self.paths) | {"status": "running", "pid": None, "started": _now()})
        try:
            launchagent.start_update(self.paths, str(project / ".venv" / "bin" / "python"), variables)
        except (launchagent.LaunchError, OSError) as exc:
            write_state(self.paths, read_state(self.paths) | {"status": "failed", "message": str(exc)[:500]})
            raise MTError(E.INTERNAL, f"обновление не запустилось: {exc}") from None
