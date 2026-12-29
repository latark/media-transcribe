"""Единственная точка запуска внешних программ (docs/architecture.md, «Нагрузка»): `run`, `call`, `spawn`.

Прямой `subprocess.run/Popen` в `src/media_transcribe` запрещён (ruff TID251 и `tests/test_proc_call.py`); исключение
одно — `asr_worker.py`: он идёт в своём окружении внутри группы вызова `run` и запускает ffmpeg в ней же, с пределом
времени.
Коротко: `run` — шаг задания, слышит отмену и паузу; `call` — всё остальное (ffprobe, `open`, `security`, `launchctl`,
yt-dlp вне шага): без отмены, но тоже в своей группе, с журналом и с обязательным пределом времени;
`spawn` — долгий процесс с трубами (кадры), его кончает вызывающий.

Шаг задания: программа, которая слышит отмену.

Программа идёт в своей группе процессов (`start_new_session`): yt-dlp и ffmpeg запускают дочерние процессы, и
остановить надо всех. Отмена или пауза задания (`ctx.cancelled()`) и предел времени проверяются раз в 0,2 с;
остановка — `SIGTERM` группе → 5 с → `SIGKILL`. Вывод идёт во временные файлы, а не в трубы: большой вывод
не повесит программу, пока мы ждём её конца.

Журнал групп (`LEDGER`, папка `<MT_HOME>/procs`, включает `socket_server.serve`): на каждую запущенную группу —
файл `<pgid>.json` (pgid, pid службы, команда, время запуска, корень службы); программа кончилась — файл уходит.
Служба упала или убита — файлы остаются, и при следующем старте `reap` завершает их процессы, которые ещё живы
(`SIGTERM` → `GRACE` → `SIGKILL`), до уборки `*.part`. Свой процесс — только с тем же pgid, запущенный не раньше
записи, и с той же командой (вожак группы) или с корнем службы в команде (дети yt-dlp и ffmpeg пишут в папку
задания). Остальное не трогается никогда: сигнал идёт каждому проверенному pid, а не группе. Хозяин записи — живая
служба (другая копия) — её группы тоже не трогаем. Штатная остановка (`reap(mine=True)`) так же завершает
оставшихся детей самой службы.

`call(cmd, timeout=…)`: предел обязателен и без значения по умолчанию — каждый вызов называет свой (pyright без него
не пропустит). Предел или `KeyboardInterrupt` — `SIGTERM` группе → `GRACE` → `SIGKILL`, затем `wait`: ни сирот, ни
зомби; запись журнала уходит в `finally`. Ошибки — как у `subprocess.run`: `TimeoutExpired`, `CalledProcessError`
(`check=True`), `OSError` (нет программы). Служба убита во время `call` — запись остаётся, и `reap` при старте
завершит процесс. Вне службы (CLI) журнал выключен (`LEDGER.root is None`): группа и предел те же.
"""

import contextlib
import json
import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, cast

from ..app.ports import StepContext
from ..core.errors import StepInterrupted

GRACE = 5.0
POLL = 0.2
CANCELLED = "шаг прерван: задание на паузе или отменено"  # текст `StepInterrupted`
SLACK = 3.0  # с: процесс группы запущен не раньше записи журнала (у `ps etime` точность — секунда)
PS_TIMEOUT = 30.0


@dataclass(slots=True)
class Ledger:
    """Куда писать журнал групп: `root` None — не пишем (библиотека, CLI, тесты без службы)."""

    root: Path | None = None
    marker: str | None = None  # корень службы: он есть в команде детей, которые пишут в папки заданий


LEDGER = Ledger()


@dataclass(frozen=True, slots=True)
class Row:
    """Строка `ps`: процесс, его группа, когда запущен (с, эпоха) и команда целиком."""

    pid: int
    pgid: int
    start: float
    command: str
    zombie: bool = False


type Proc = subprocess.Popen[bytes]  # процесс из `spawn`
type Table = Callable[[], list[Row]]
type Kill = Callable[[int, int], None]


def track(root: Path | None, marker: str | None = None) -> None:
    """Включить журнал групп в папке `root` (`None` — выключить)."""
    LEDGER.root, LEDGER.marker = root, marker


def spawn(  # noqa: PLR0913 — параметры Popen
    cmd: list[str],
    *,
    stdin: Any,
    stdout: Any,
    stderr: Any,
    cwd: Path | None = None,
    pass_fds: tuple[int, ...] = (),
) -> Proc:
    """Программа в своей группе процессов и запись о ней в журнал групп. `pass_fds` — открытые файлы ей в наследство."""
    started = time.time()
    p = subprocess.Popen(
        cmd, stdin=stdin, stdout=stdout, stderr=stderr, cwd=cwd, start_new_session=True, pass_fds=pass_fds
    )
    root = LEDGER.root
    if root is not None:
        rec = {"pgid": p.pid, "owner": os.getpid(), "argv": cmd, "started": started, "marker": LEDGER.marker}
        try:
            root.mkdir(parents=True, exist_ok=True)
            part = root / f"{p.pid}.json.part"
            part.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
            part.replace(root / f"{p.pid}.json")
        except OSError:  # журнал не записался (диск) — программа всё равно идёт, остановка шага её завершит
            pass
    return p


def release(p: Proc) -> None:
    """Программа кончилась: запись о её группе больше не нужна. Ещё жива — запись остаётся до `reap`."""
    if LEDGER.root is not None and p.poll() is not None:
        (LEDGER.root / f"{p.pid}.json").unlink(missing_ok=True)


def call(
    cmd: list[str], *, timeout: float, capture: bool = True, text: bool = True, check: bool = False
) -> subprocess.CompletedProcess[Any]:
    """Короткая программа до конца или до предела; замена `subprocess.run`. Своя группа и запись в журнал; `stdin` —
    пустой (интерактивного ввода у службы нет). `capture` False — вывод выбрасывается; `text` — str вместо bytes
    (замена нечитаемых байт, а не ошибка). Предел — `TimeoutExpired`, как у `subprocess.run`, но убита вся группа."""
    out = subprocess.PIPE if capture else subprocess.DEVNULL
    p = spawn(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    so: Any  # bytes, а при `capture=False` — None
    se: Any
    try:
        try:
            so, se = p.communicate(timeout=timeout)
        except BaseException as exc:  # предел, Ctrl-C, отмена потока: группу — под корень, и ждём конца
            stop(p)
            with contextlib.suppress(Exception):  # хвост вывода; внук, ушедший из группы, не должен повесить нас
                p.communicate(timeout=1)
            if isinstance(exc, subprocess.TimeoutExpired):
                raise subprocess.TimeoutExpired(cmd, timeout) from None
            raise
    finally:
        release(p)
    if text:
        so, se = (None if x is None else x.decode("utf-8", errors="replace") for x in (so, se))
    if check and p.returncode != 0:
        raise subprocess.CalledProcessError(p.returncode, cmd, so, se)
    return subprocess.CompletedProcess(cmd, p.returncode, so, se)


def run(
    cmd: list[str], ctx: StepContext, *, timeout: float, tick: Callable[[], None] | None = None
) -> subprocess.CompletedProcess[str]:
    """Запуск до конца, отмены или предела. Отмена — `StepInterrupted` (служба не пишет попытку: задание уже
    не в этом шаге); предел — `subprocess.TimeoutExpired`, как у `subprocess.run`. `tick` зовётся на каждом
    опросе (раз в `POLL` с), пока программа идёт: так шаг читает ход из файла программы."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = spawn(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        try:
            deadline = time.monotonic() + timeout
            while proc.poll() is None:
                if ctx.cancelled():
                    stop(proc)
                    raise StepInterrupted(f"{Path(cmd[0]).name}: {CANCELLED}")
                if time.monotonic() > deadline:
                    stop(proc)
                    raise subprocess.TimeoutExpired(cmd, timeout)
                if tick is not None:
                    tick()
                time.sleep(POLL)
        finally:
            release(proc)
        return subprocess.CompletedProcess(cmd, proc.returncode, _text(out), _text(err))


def _text(f: IO[bytes]) -> str:
    f.seek(0)
    return f.read().decode("utf-8", errors="replace")


def stop(proc: Proc, grace: float | None = None) -> None:
    """`SIGTERM` группе процесса, через `grace` (по умолчанию `GRACE`) секунд — `SIGKILL` тем, кто в группе остался
    (и детям, если главный процесс уже вышел)."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except OSError:  # группы уже нет (ProcessLookupError) — все вышли
            return
        try:
            proc.wait(GRACE if grace is None else grace)
        except subprocess.TimeoutExpired:
            continue


def _seconds(etime: str) -> int:
    """`ps etime` — `[[дд-]чч:]мм:сс` — в секунды."""
    days, _, rest = etime.rpartition("-")
    total = 0
    for part in rest.split(":"):
        total = total * 60 + int(part)
    return total + (int(days) * 86400 if days else 0)


def ps_table() -> list[Row]:
    """Все процессы пользователя и системы: pid, группа, время запуска, команда (`ps -A -ww`)."""
    r = call(["/bin/ps", "-A", "-ww", "-o", "pid=,pgid=,etime=,stat=,command="], timeout=PS_TIMEOUT)
    now = time.time()
    rows: list[Row] = []
    for line in r.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 4:
            continue
        try:
            pid, pgid, age = int(parts[0]), int(parts[1]), _seconds(parts[2])
        except ValueError:
            continue
        rows.append(Row(pid, pgid, now - age, parts[4] if len(parts) > 4 else "", parts[3].startswith("Z")))
    return rows


def _record(path: Path) -> dict[str, Any] | None:
    """Запись журнала или None, если она испорчена."""
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    rec = cast(dict[str, Any], raw)
    argv = cast(list[object], rec.get("argv")) if isinstance(rec.get("argv"), list) else []
    ok = (
        all(type(rec.get(k)) is int for k in ("pgid", "owner"))
        and isinstance(rec.get("started"), int | float)
        and len(argv) > 0
        and all(isinstance(a, str) for a in argv)
    )
    return rec if ok else None


def ours(row: Row, rec: dict[str, Any]) -> bool:
    """Процесс из записи журнала: та же группа, запущен не раньше записи и команда та же (вожак) или в ней корень
    службы (дети вожака пишут в папку задания)."""
    if row.zombie or row.pgid != rec["pgid"] or row.start < rec["started"] - SLACK:
        return False
    argv: list[str] = rec["argv"]
    if row.pid == rec["pgid"] and Path(argv[0]).name in row.command and row.command.endswith(" ".join(argv[1:])):
        return True
    marker = rec.get("marker")
    return isinstance(marker, str) and bool(marker) and marker in row.command


def _service(command: str | None) -> bool:
    return command is not None and ("media_transcribe" in command or "media-transcribe" in command)


def reap(
    root: Path | None,
    *,
    mine: bool = False,
    table: Table = ps_table,
    kill: Kill = os.kill,
    grace: float = GRACE,
) -> list[int]:
    """Завершить процессы групп из журнала `root` и убрать записи. `mine` False (старт службы) — группы прежней,
    уже не живой службы; True (штатная остановка) — свои. Возвращает pid, которым ушёл сигнал."""
    if root is None or not root.is_dir():
        return []
    me = os.getpid()
    records: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(root.glob("*.json")):
        rec = _record(path)
        if rec is None:
            path.unlink(missing_ok=True)
        elif (rec["owner"] == me) is mine:
            records.append((path, rec))
    if not records:
        return []
    rows = table()
    commands = {r.pid: r.command for r in rows if not r.zombie}
    targets: list[Row] = []
    for path, rec in records:
        if not mine and _service(commands.get(rec["owner"])):
            continue  # хозяин записи — живая служба: её дети не наши
        targets += [r for r in rows if r.pid != me and ours(r, rec)]
        path.unlink(missing_ok=True)
    _terminate(targets, table, kill, grace)
    return [r.pid for r in targets]


def _terminate(targets: list[Row], table: Table, kill: Kill, grace: float) -> None:
    """`SIGTERM` каждому, через `grace` секунд — `SIGKILL` тем, кто ещё жив (тот же pid в той же группе; зомби
    не в счёт)."""
    left = list(targets)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for r in left:
            with contextlib.suppress(OSError):  # уже вышел
                kill(r.pid, sig)
        deadline = time.monotonic() + grace
        while left:
            alive = {(r.pid, r.pgid) for r in table() if not r.zombie}
            left = [r for r in left if (r.pid, r.pgid) in alive]
            if not left or time.monotonic() > deadline:
                break
            time.sleep(POLL)
        if not left:
            return
