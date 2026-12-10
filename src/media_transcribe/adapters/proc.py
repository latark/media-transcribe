"""Внешняя программа шага, которая слышит отмену (docs/architecture.md, «Нагрузка»).

Программа идёт в своей группе процессов (`start_new_session`): yt-dlp и ffmpeg запускают дочерние процессы, и
остановить надо всех. Отмена или пауза задания (`ctx.cancelled()`) и предел времени проверяются раз в 0,2 с;
остановка — `SIGTERM` группе → 5 с → `SIGKILL`. Вывод идёт во временные файлы, а не в трубы: большой вывод
не повесит программу, пока мы ждём её конца.
"""

import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import IO

from ..app.ports import StepContext
from ..core.errors import StepInterrupted

GRACE = 5.0
POLL = 0.2
CANCELLED = "шаг прерван: задание на паузе или отменено"  # текст `StepInterrupted`


def run(cmd: list[str], ctx: StepContext, *, timeout: float) -> subprocess.CompletedProcess[str]:
    """Запуск до конца, отмены или предела. Отмена — `StepInterrupted` (служба не пишет попытку: задание уже
    не в этом шаге); предел — `subprocess.TimeoutExpired`, как у `subprocess.run`."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if ctx.cancelled():
                stop(proc)
                raise StepInterrupted(f"{Path(cmd[0]).name}: {CANCELLED}")
            if time.monotonic() > deadline:
                stop(proc)
                raise subprocess.TimeoutExpired(cmd, timeout)
            time.sleep(POLL)
        return subprocess.CompletedProcess(cmd, proc.returncode, _text(out), _text(err))


def _text(f: IO[bytes]) -> str:
    f.seek(0)
    return f.read().decode("utf-8", errors="replace")


def stop(proc: "subprocess.Popen[bytes]") -> None:
    """`SIGTERM` группе процесса, через `GRACE` секунд — `SIGKILL` тем, кто в группе остался (и детям, если
    главный процесс уже вышел)."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except OSError:  # группы уже нет (ProcessLookupError) — все вышли
            return
        try:
            proc.wait(GRACE)
        except subprocess.TimeoutExpired:
            continue
