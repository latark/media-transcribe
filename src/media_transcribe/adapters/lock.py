"""Очередь к рабочей вкладке Comet между нашими же процессами (перенесено из expert-corpus/comet.py).

Вкладка у демона одна на всех. 14.10.2026 уборка Krisp и `corpus add` (снятие слов со страницы встречи)
работали в ней одновременно: одна открывала свою страницу посреди действий другой. Замок — файл в кэше
(fcntl, держится до конца операции и снимается сам, если процесс упал). Другие сессии Claude по-прежнему
договариваются сообщениями «занимаю Comet» / «Comet свободен».

Файл замка по умолчанию — тот же, что у expert-corpus (`$EXPERT_CORPUS_CACHE` или `~/.cache/expert-corpus`,
`comet.lock`): процессы обеих версий встают в одну очередь. Свой путь — параметр `lock` или `LOCK`.
Только стандартная библиотека: модуль загружают `tools/krisp_*.py` под `python3 -I`.
"""

import fcntl
import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from .common import Log

LOCK = Path(os.environ.get("EXPERT_CORPUS_CACHE", "~/.cache/expert-corpus")).expanduser() / "comet.lock"


@contextmanager
def comet(who: str, wait_min: int = 120, log: Log = print, lock: Path | None = None) -> Generator[None]:
    path = lock or LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as f:
        deadline, said = time.time() + wait_min * 60, False
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not said:
                    f.seek(0)
                    log(f"Comet занят ({f.read().strip() or 'другой процесс'}) — жду")
                    said = True
                if time.time() > deadline:
                    raise TimeoutError(f"Comet занят дольше {wait_min} мин") from None
                time.sleep(3)
        f.seek(0)
        f.truncate()
        f.write(f"{who}, pid {os.getpid()}")
        f.flush()
        try:
            yield
        finally:
            f.seek(0)
            f.truncate()
            fcntl.flock(f, fcntl.LOCK_UN)
