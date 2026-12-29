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
import signal
import subprocess
import sys
import time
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
LOCK_FILE = "update.lock"
LOCK_TRIES = 20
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


def _stream(cmd: list[str], timeout: float, cwd: Path, fds: tuple[int, ...] = ()) -> int:
    """Программа с выводом в терминал или в `update.log`; не кончилась за `timeout` — код 124. `fds` — открытые файлы,
    которые она получает в наследство (замок обновления)."""
    p = proc.spawn(cmd, stdin=subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr, cwd=cwd, pass_fds=fds)
    # вторая половина (ей и отдают файлы) гасит свои программы сама, в своих группах: ждём дольше, чем она, иначе
    # SIGKILL застанет её раньше, чем она добьёт их
    grace = proc.GRACE * 3 if fds else proc.GRACE
    try:
        return p.wait(timeout)
    except subprocess.TimeoutExpired:
        proc.stop(p, grace)
        return 124
    except BaseException:
        proc.stop(p, grace)
        raise
    finally:
        proc.release(p)


def _say(line: str) -> None:
    with contextlib.suppress(OSError):  # терминал закрыли — обновление идёт дальше
        print(line, file=sys.stderr, flush=True)


def _keep_output(paths: Paths) -> None:
    """Терминал закрыли: вывод, свой и дочерних программ, дальше идёт в `update.log`."""
    try:
        sys.stderr.write("\n")
        sys.stderr.flush()
    except OSError:
        log = paths.log.with_name("update.log")
        with contextlib.suppress(OSError):
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a") as f:
                os.dup2(f.fileno(), 1)
                os.dup2(f.fileno(), 2)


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
    stream: Callable[[list[str], float, Path, tuple[int, ...]], int] = _stream  # команда, предел, папка, файлы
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


def _locked(paths: Paths) -> bool:
    """Замок обновления кем-то занят — оно идёт. По pid не судим: после перезагрузки он бывает у чужого процесса."""
    try:
        f = (paths.home / LOCK_FILE).open("r")
    except OSError:
        return False
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
    return False


def _starting(state: JSON) -> bool:
    """Служба записала «идёт» и запустила задачу launchd, а та ещё не взяла замок."""
    if state.get("pid") is not None:
        return False
    try:
        age = datetime.now().astimezone() - datetime.fromisoformat(str(state.get("started") or ""))
    except ValueError:
        return False
    return age.total_seconds() <= STARTING


def state_view(paths: Paths) -> JSON:
    """Итог последнего обновления для службы и приложения: `state` idle | running | done | failed | rolled_back."""
    state = read_state(paths)
    if state.get("status") == "running" and not _locked(paths):
        state = read_state(paths)  # пока смотрели на замок, обновление могло дописать итог и отпустить его
        if state.get("status") == "running" and not _starting(state):
            state |= {"status": "failed", "message": "обновление прервано; повторите или смотрите update.log"}
    status = state.get("status")
    return {"state": status if isinstance(status, str) else "idle", "message": state.get("message")}


@contextlib.contextmanager
def _lock(paths: Paths) -> Generator[int]:
    """Замок «идёт обновление»; отдаёт номер открытого файла — его наследует вторая половина."""
    paths.ensure_home()
    with (paths.home / LOCK_FILE).open("w") as f:
        for attempt in range(LOCK_TRIES):  # `state_view` на миг берёт замок, чтобы проверить, занят ли он
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if attempt == LOCK_TRIES - 1:
                    raise MTError(E.BAD_REQUEST, "обновление уже идёт") from None
                time.sleep(0.05)
        yield f.fileno()


@contextlib.contextmanager
def _holding(paths: Paths, fd: int | None) -> Generator[None]:
    """Замок второй половины: полученный от первой (держится, пока жив хоть один из двоих) или свой."""
    if fd is None:
        with _lock(paths):
            yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise MTError(E.BAD_REQUEST, "обновление уже идёт") from None
    yield


_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


@contextlib.contextmanager
def _interruptible() -> Generator[None]:
    """SIGTERM и SIGHUP — как Ctrl-C: дочерние программы гасятся, код возвращается, неудача записывается."""

    def swallow(signum: int, frame: object) -> None:
        pass

    def interrupt(signum: int, frame: object) -> None:
        # повторный сигнал не рвёт уборку. Не SIG_IGN: его унаследовали бы программы уборки, а обработчик при exec
        # сбрасывается в умолчание
        for s in _SIGNALS:
            signal.signal(s, swallow)
        raise KeyboardInterrupt(signal.Signals(signum).name)

    old = [(s, signal.signal(s, interrupt)) for s in _SIGNALS]
    try:
        yield
    finally:
        for s, handler in old:
            signal.signal(s, handler)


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
    done = _git(env, project, "status", "--porcelain", "--untracked-files=no")
    _need(done, "git status")
    changed = (done.stdout or "").splitlines()  # без strip: первые два знака строки — состояние файла, бывают пробелами
    if changed:
        names = ", ".join(line[3:] for line in changed[:5])
        raise MTError(E.BAD_REQUEST, f"в {project} есть свои правки ({names}): сохраните их (git stash) и повторите")


def _target(env: Env, project: Path, release: releases.Release) -> str:
    ref = f"refs/tags/{release.tag}"
    _need(_git(env, project, "fetch", "--quiet", "origin", f"{ref}:{ref}"), f"git fetch {release.tag}")
    return _need(_git(env, project, "rev-parse", f"{ref}^{{commit}}"), "git rev-parse")


def _ancestor(env: Env, project: Path, old: str, new: str) -> bool:
    return _git(env, project, "merge-base", "--is-ancestor", old, new).returncode == 0


def _sync(env: Env, project: Path) -> None:
    cmd = [asr_setup.find_uv(), "--directory", str(project), "sync", "--frozen"]
    code = env.stream(cmd, SYNC_TIMEOUT, project, ())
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
# `unfinished` — код или окружение менялись, а служба, приложение и модели ещё не приведены в соответствие.
# `rolled` — код уже переставлен откатом: `from` и `to` поменяны местами.
_KEPT = (*_POINT, "unfinished", "rolled")


def _begin(env: Env, *, rollback: bool) -> JSON:
    """Состояние «идёт» — сразу, до паузы очереди: по нему служба отличает живое обновление от прерванного."""
    old = read_state(env.paths)
    state: JSON = {key: old[key] for key in _KEPT if key in old}
    state |= {"schema": 1, "status": "running", "pid": os.getpid(), "started": _now(), "pause": None}
    state |= {"rollback": rollback, "message": None}
    write_state(env.paths, state)
    return state


def _why(exc: BaseException) -> str:
    return (exc.message if isinstance(exc, MTError) else f"{type(exc).__name__}: {exc}")[:500]


@contextlib.contextmanager
def _recorded(env: Env, state: JSON) -> Generator[None]:
    """Неудача первой половины: записать причину и снять паузу очереди."""
    try:
        yield
    except BaseException as exc:
        write_state(env.paths, state | {"status": "failed", "message": _why(exc), "finished": _now()})
        resume(env, cast("str | None", state.get("pause")))
        raise


def _service_current(env: Env) -> bool:
    """Работающая служба — той же версии, что код (службы нет — сравнивать не с чем)."""
    try:
        link = env.connect(env.paths.socket)
    except NotRunning:
        return True
    try:
        return link.hello.get("server") in (None, __version__)
    finally:
        link.close()


def _nothing_to_do(env: Env, last: JSON) -> None:
    """Обновлять нечего: итог прошлого обновления остаётся. Старая неудача, после которой всё на месте, убирается, но
    «готово» поверх неё не пишется."""
    if last.get("status") not in ("done", "rolled_back"):
        kept: JSON = {key: last[key] for key in _KEPT if key in last}
        last = kept | {"schema": 1, "status": "idle", "message": None}
    write_state(env.paths, last)


def _point(env: Env, last: JSON, head: str, target: str, version: str) -> JSON:
    """Точка отката: откуда и куда, копия базы очереди."""
    old, new = cast(JSON, last.get("from") or {}), cast(JSON, last.get("to") or {})
    point: JSON = {"from": {"version": __version__, "commit": head}, "to": {"version": version, "commit": target}}
    backup = last.get("db_backup")
    if old.get("commit") == head and new.get("commit") == target and isinstance(backup, str) and Path(backup).is_file():
        # повтор той же прерванной попытки: копию, снятую до неё, не перезаписываем
        return point | {"db_backup": backup, "db_schema": last.get("db_schema")}
    if env.paths.db.is_file():
        dest = env.paths.home / "backups" / f"queue-before-{version}.sqlite3"
        store.backup(env.paths.db, dest)
        point |= {"db_backup": str(dest), "db_schema": store.schema_of(dest)}
    return point


def _replace_point(state: JSON, new: JSON) -> None:
    for key in _KEPT:
        state.pop(key, None)
    state |= new


def _move(env: Env, project: Path, state: JSON, head: str, step: tuple[str, str, str]) -> None:
    """Перевести код на `target` и поставить его зависимости. Точка отката пишется до перехода: прерванное в любой
    миг повтор доделывает."""
    target, version, branch = step
    before: JSON = {key: state[key] for key in _KEPT if key in state}
    _replace_point(state, _point(env, before, head, target, version) | {"unfinished": True})
    write_state(env.paths, state)
    try:
        move = ("merge", "--ff-only", "--quiet", target) if branch else ("checkout", "--quiet", target)
        _need(_git(env, project, *move), "git")
        _sync(env, project)
    except BaseException:  # новый код без своих зависимостей не оставляем — и после Ctrl-C или kill
        _keep_output(env.paths)  # прервать могло и закрытие терминала
        if _head(env, project) != head:
            back = ("reset", "--keep", "--quiet", head) if branch else ("checkout", "--quiet", head)
            _need(_git(env, project, *back), "git (возврат)")
            _sync(env, project)
        _replace_point(state, before)
        write_state(env.paths, state)
        raise


def _release(env: Env, project: Path, head: str, last: JSON, unfinished: bool) -> tuple[str, str, str] | None:
    """Коммит, версия и ветка, на которые переходить; None — обновлять нечего."""
    try:
        found = env.latest()
    except (OSError, ValueError) as exc:
        raise MTError(E.NETWORK, f"не получилось узнать последнюю версию: {exc}") from None
    if found is None:
        raise MTError(E.NOT_FOUND, "опубликованных версий пока нет")
    branch = _branch(env, project)
    target = _target(env, project, found)
    if _ancestor(env, project, target, head):
        if not unfinished and _service_current(env):
            env.say(f"Уже стоит {found.version} или новее. Переприменить стоящий код: update --local")
            _nothing_to_do(env, last)
            return None
        env.say(f"Код уже {__version__}, довожу обновление до конца")
        return head, __version__, branch
    _clean(env, project)
    if not _ancestor(env, project, head, target):
        hint = f"в {project} свои коммиты, которых нет в {found.tag}: обновите вручную"
        raise MTError(E.BAD_REQUEST, hint)
    env.say(f"Обновляю {__version__} → {found.version}. Что изменилось: {found.url}")
    return target, found.version, branch


def apply(env: Env, *, local: bool = False, now: bool = False, wait: float = WAIT) -> JSON:
    """Обновить до последнего релиза; `local` — без скачивания, переприменить стоящий код (после своего git pull).
    Вернёт состояние: `status` current | done | failed."""
    project = clone_of(env)
    with _lock(env.paths) as lock, _interruptible():
        last = read_state(env.paths)
        state = _begin(env, rollback=False)
        with _recorded(env, state):
            head = _head(env, project)
            step: tuple[str, str, str] | None = (head, __version__, "")
            if not local:
                step = _release(env, project, head, last, bool(state.get("unfinished")))
            if step is None:
                return {"status": "current", "from": {"version": __version__}, "to": {"version": __version__}}
            state["pause"] = drain(env, now=now, wait=wait)
            write_state(env.paths, state)
            if step[0] != head:
                _move(env, project, state, head, step)
            else:
                state["unfinished"] = True
                write_state(env.paths, state)
                _sync(env, project)
            return _second_half(env, project, lock)


def _second_half(env: Env, project: Path, lock: int) -> JSON:
    python = project / ".venv" / "bin" / "python"
    # -P и своя рабочая папка: модули не берутся из папки, откуда позвали update (CWE-427)
    cmd = [str(python), "-P", "-m", "media_transcribe", "update", "--finish", "--lock-fd", str(lock)]
    hangup = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # терминал закрыли — вторая половина доходит до конца
    try:
        code = env.stream(cmd, BUILD_TIMEOUT * 2, project, (lock,))
    finally:
        signal.signal(signal.SIGHUP, hangup)
    state = read_state(env.paths)
    if state.get("status") == "running":  # вторая половина не дошла до конца
        state |= {"status": "failed", "message": f"update --finish: код {code}", "finished": _now()}
        write_state(env.paths, state)
    if code != 0:  # прерванная могла сама записать «failed», не сняв паузу
        resume(env, cast("str | None", state.get("pause")))
    return state


def _can_finish(env: Env, project: Path, old: JSON) -> None:
    """Старый код без `update --finish` не поставил бы службу обратно — на такой не откатываем."""
    path = "src/media_transcribe/adapters/selfupdate.py"
    if _git(env, project, "cat-file", "-e", f"{old['commit']}:{path}").returncode != 0:
        hint = f"версия {old.get('version')} ещё не умеет update: откат на неё оставил бы службу выключенной"
        raise MTError(E.UNSUPPORTED, f"{hint}. Вернуть вручную: git checkout и make bootstrap")


def _undo_rollback(env: Env, project: Path, commit: str, branch: str, stopped: bool) -> None:
    """Откат не дошёл до конца: вернуть новый код и остановленную службу."""
    _keep_output(env.paths)
    try:
        if _head(env, project) != commit:
            back = ("reset", "--keep", "--quiet", commit) if branch else ("checkout", "--quiet", commit)
            _need(_git(env, project, *back), "git (возврат)")
            _sync(env, project)
    finally:
        if stopped:
            _service(env, project)


def _finish_rollback(env: Env, project: Path, lock: int, *, now: bool, wait: float) -> JSON:
    """Откат переставил код, но не доведён: довести, направление не меняя."""
    state = _begin(env, rollback=True)
    with _recorded(env, state):
        state["pause"] = drain(env, now=now, wait=wait)
        write_state(env.paths, state)
        _sync(env, project)
        return _second_half(env, project, lock)


def rollback(env: Env, *, yes: bool = False, now: bool = False, wait: float = WAIT) -> JSON:
    """Вернуть версию, которая стояла до последнего обновления; базу новой схемы — из копии (с `yes`)."""
    project = clone_of(env)
    with _lock(env.paths) as lock, _interruptible():
        last = read_state(env.paths)
        old, new = cast(JSON, last.get("from") or {}), cast(JSON, last.get("to") or {})
        if not old.get("commit") or old.get("commit") == new.get("commit"):
            raise MTError(E.NOT_FOUND, "откатывать нечего: обновлений на этом Mac не было")
        head = _head(env, project)
        if last.get("rolled") and last.get("unfinished") and head == new.get("commit"):
            return _finish_rollback(env, project, lock, now=now, wait=wait)
        halfway = head == old["commit"] and bool(last.get("unfinished"))  # откат прервали после смены кода
        if head != new.get("commit") and not halfway:
            raise MTError(E.BAD_REQUEST, f"код в {project} не тот, что поставило обновление: откатите вручную (git)")
        _can_finish(env, project, old)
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
            unfinished = bool(state.get("unfinished"))
            state["unfinished"] = True
            write_state(env.paths, state)
            stopped = False
            try:
                if restore:
                    stopped = True
                    _stop_for_restore(env, project)
                back = ("reset", "--keep", "--quiet") if branch else ("checkout", "--quiet")
                _need(_git(env, project, *back, str(old["commit"])), "git")
                _sync(env, project)
                if restore:
                    store.backup(env.paths.db, env.paths.home / "backups" / "queue-rolled-back.sqlite3")
                    store.backup(Path(cast(str, backup_path)), env.paths.db)
                    env.say("База очереди возвращена из копии, снятой перед обновлением")
            except BaseException:
                _undo_rollback(env, project, str(new["commit"]), branch, stopped)
                state["unfinished"] = unfinished
                raise
            _replace_point(state, {"from": new, "to": old, "unfinished": True, "rolled": True})
            write_state(env.paths, state)
            return _second_half(env, project, lock)


def _stop_for_restore(env: Env, project: Path) -> None:
    if launchagent.installed_from(env.paths, project, env.user):
        launchagent.stop_service(launchctl=env.launchctl, sleep=env.sleep)
    try:
        env.connect(env.paths.socket).close()
    except NotRunning:
        return
    raise MTError(E.BAD_REQUEST, "служба всё ещё работает: остановите её и повторите откат")


# --- вторая половина (новый код) ---


def finish(env: Env, lock_fd: int | None = None) -> JSON:
    """Привести всё остальное в соответствие стоящему коду. Шаг не вышел — остальные идут дальше."""
    project = clone_of(env)
    with _holding(env.paths, lock_fd), _interruptible():
        state = read_state(env.paths) | {"status": "running", "pid": os.getpid(), "unfinished": True}
        write_state(env.paths, state)
        try:
            failed = _steps(env, project)
            if not resume(env, cast("str | None", state.get("pause"))):
                failed.append("очередь осталась на паузе: служба не отвечает (media-transcribe resume)")
            if env.doctor is not None:
                for line in env.doctor():
                    env.say(line)
        except BaseException as exc:
            write_state(env.paths, state | {"status": "failed", "message": _why(exc), "finished": _now()})
            raise
        status = "failed" if failed else "rolled_back" if state.get("rollback") else "done"
        state |= {"status": status, "message": "; ".join(failed)[:500] or None, "finished": _now()}
        state["unfinished"] = bool(failed)
        write_state(env.paths, state)
        return state


def _steps(env: Env, project: Path) -> list[str]:
    """Всё, что зависит от стоящего кода; вернёт, что не вышло."""
    failed: list[str] = []
    steps: list[tuple[str, Callable[[Env, Path], None]]] = [
        ("программы Homebrew", _brew),
        ("команда media-transcribe", _tool),
        ("модели на Mac", _models),
        ("служба", _service),
        ("приложение", _app),
    ]
    for name, step in steps:
        _keep_output(env.paths)
        try:
            step(env, project)
        except Exception as exc:  # один шаг не отменяет остальные
            failed.append(f"{name}: {_why(exc)}")
            env.say(f"не ок: {name}: {_why(exc)}")
    return failed


def _checked(env: Env, cmd: list[str], timeout: float, cwd: Path) -> None:
    code = env.stream(cmd, timeout, cwd, ())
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
