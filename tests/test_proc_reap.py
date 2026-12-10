"""Журнал групп и сироты (adapters/proc.py; ревью 10.12, надёжность п.5): настоящие `sleep` в своих группах.

Чужие процессы не трогаются никогда: проверка идёт по группе, времени запуска и команде, сигнал — каждому pid."""

import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from media_transcribe.adapters import proc
from media_transcribe.adapters.proc import Row
from media_transcribe.adapters.socket_server import serve
from media_transcribe.app.paths import Paths

DEAD_OWNER = 2**22 + 12345  # pid, которого нет: служба-хозяин упала (pid на macOS не больше 99998)
SLEEP = ["/bin/sleep", "300"]


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[Path]:
    root = tmp_path / "procs"
    proc.track(root, str(tmp_path))
    try:
        yield root
    finally:
        proc.track(None)


@pytest.fixture
def started() -> Iterator[list[subprocess.Popen[bytes]]]:
    """Все запущенные тестом процессы гасятся в конце, что бы тест ни проверял."""
    ps: list[subprocess.Popen[bytes]] = []
    yield ps
    for p in ps:
        if p.poll() is None:
            p.kill()
        p.wait()


def _spawn(started: list[subprocess.Popen[bytes]], cmd: list[str]) -> subprocess.Popen[bytes]:
    p = proc.spawn(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    started.append(p)
    return p


def _orphan(root: Path, p: subprocess.Popen[bytes], **change: object) -> None:
    """Запись группы `p` как от упавшей службы (и правки полей записи)."""
    path = root / f"{p.pid}.json"
    rec = json.loads(path.read_text(encoding="utf-8"))
    rec.update({"owner": DEAD_OWNER, **change})
    path.write_text(json.dumps(rec), encoding="utf-8")


def _gone(p: subprocess.Popen[bytes], timeout: float = 5) -> bool:
    try:
        p.wait(timeout)
    except subprocess.TimeoutExpired:
        return False
    return True


def test_spawn_records_group_and_run_releases(ledger: Path, started: list[subprocess.Popen[bytes]]) -> None:
    p = _spawn(started, SLEEP)
    rec = json.loads((ledger / f"{p.pid}.json").read_text(encoding="utf-8"))
    assert (rec["pgid"], rec["owner"], rec["argv"]) == (p.pid, os.getpid(), SLEEP)
    assert os.getpgid(p.pid) == p.pid  # своя группа

    class Ctx:
        def cancelled(self) -> bool:
            return False

    done = proc.run(["/bin/echo", "ок"], Ctx(), timeout=10)  # pyright: ignore[reportArgumentType]
    assert done.stdout.strip() == "ок"
    assert sorted(x.name for x in ledger.iterdir()) == [f"{p.pid}.json"]  # echo кончился — записи нет


def test_reap_kills_orphan_of_dead_service(ledger: Path, started: list[subprocess.Popen[bytes]]) -> None:
    p = _spawn(started, SLEEP)
    _orphan(ledger, p)
    assert proc.reap(ledger) == [p.pid]
    assert _gone(p) and p.returncode == -15  # SIGTERM хватило
    assert list(ledger.iterdir()) == []


def test_reap_kills_child_with_service_root_in_command(
    ledger: Path, tmp_path: Path, started: list[subprocess.Popen[bytes]]
) -> None:
    """Вожак (sh) уже вышел, его ребёнок в той же группе пишет в папку службы — завершается и он."""
    out = tmp_path / "jobs" / "7" / "x.part"
    script = f"exec {sys.executable} -c 'import time; time.sleep(300)' {out} & echo $!"
    p = _spawn(started, ["/bin/sh", "-c", script])
    _orphan(ledger, p, argv=["/bin/sh", "-c", script])
    started[-1].wait(5)  # sh вышел, ребёнок остался сиротой в группе
    child = next(r for r in proc.ps_table() if r.pgid == p.pid and r.pid != p.pid)
    assert proc.reap(ledger) == [child.pid]
    deadline = time.monotonic() + 5
    while any(r.pid == child.pid and not r.zombie for r in proc.ps_table()) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert all(r.pid != child.pid or r.zombie for r in proc.ps_table())


def test_reap_spares_foreign_command(ledger: Path, started: list[subprocess.Popen[bytes]]) -> None:
    """В записи другая команда (pid переиспользован чужой программой) — процесс не трогаем, запись убираем."""
    p = _spawn(started, SLEEP)
    _orphan(ledger, p, argv=["/opt/homebrew/bin/ffmpeg", "-i", "x"], marker=None)
    assert proc.reap(ledger) == []
    assert p.poll() is None
    assert list(ledger.iterdir()) == []


def test_reap_spares_process_older_than_record(ledger: Path, started: list[subprocess.Popen[bytes]]) -> None:
    p = _spawn(started, SLEEP)
    _orphan(ledger, p, started=time.time() + 3600)  # процесс запущен раньше записи — не наш
    assert proc.reap(ledger) == []
    assert p.poll() is None


def test_reap_spares_groups_of_live_service(ledger: Path, started: list[subprocess.Popen[bytes]]) -> None:
    """Хозяин записи жив и это служба — её дети не сироты; запись остаётся."""
    owner = _spawn(started, [sys.executable, "-c", "import time; time.sleep(300)", "media_transcribe"])
    p = _spawn(started, SLEEP)
    _orphan(ledger, p, owner=owner.pid)
    assert proc.reap(ledger) == []
    assert p.poll() is None and (ledger / f"{p.pid}.json").is_file()


def test_reap_mine_kills_own_children_only(ledger: Path, started: list[subprocess.Popen[bytes]]) -> None:
    mine = _spawn(started, SLEEP)
    other = _spawn(started, SLEEP)
    _orphan(ledger, other)
    assert proc.reap(ledger, mine=True) == [mine.pid]
    assert _gone(mine) and other.poll() is None
    assert [x.name for x in ledger.iterdir()] == [f"{other.pid}.json"]


def test_reap_escalates_to_sigkill(ledger: Path, started: list[subprocess.Popen[bytes]]) -> None:
    """SIGTERM не помог за `grace` — SIGKILL."""
    cmd = [
        sys.executable,
        "-c",
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(1, flush=True); time.sleep(300)",
    ]
    p = proc.spawn(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    started.append(p)
    assert p.stdout is not None and p.stdout.readline()  # обработчик уже стоит
    p.stdout.close()
    _orphan(ledger, p)
    assert proc.reap(ledger, grace=0.3) == [p.pid]
    assert _gone(p) and p.returncode == -9


def test_reap_drops_broken_records_and_tolerates_missing_root(tmp_path: Path) -> None:
    root = tmp_path / "procs"
    assert proc.reap(root) == []
    assert proc.reap(None) == []
    root.mkdir()
    (root / "1.json").write_text("{", encoding="utf-8")
    (root / "2.json").write_text(json.dumps({"pgid": True, "owner": 1, "argv": ["x"], "started": 0}), encoding="utf-8")
    (root / "3.json").write_text(json.dumps({"pgid": 3, "owner": 1, "argv": [], "started": 0}), encoding="utf-8")
    calls: list[int] = []
    assert proc.reap(root, table=lambda: calls.append(1) or [], kill=lambda pid, sig: None) == []
    assert list(root.iterdir()) == [] and calls == []  # без записей ps не вызывается


def test_ours_rules() -> None:
    rec = {"pgid": 500, "owner": 1, "argv": ["/usr/bin/ffmpeg", "-i", "a b"], "started": 1000.0, "marker": "/H"}
    leader = Row(500, 500, 1000.0, "/usr/bin/ffmpeg -i a b")
    assert proc.ours(leader, rec)
    assert not proc.ours(Row(500, 501, 1000.0, leader.command), rec)  # другая группа
    assert not proc.ours(Row(500, 500, 990.0, leader.command), rec)  # запущен раньше записи
    assert proc.ours(Row(500, 500, 998.0, leader.command), rec)  # точность ps — секунды
    assert not proc.ours(Row(500, 500, 1000.0, "/usr/bin/ffmpeg -i other"), rec)  # другая команда
    assert not proc.ours(Row(500, 500, 1000.0, leader.command, zombie=True), rec)
    assert proc.ours(Row(501, 500, 1001.0, "python -m yt_dlp -o /H/jobs/1/x"), rec)  # ребёнок с корнем службы
    assert not proc.ours(Row(501, 500, 1001.0, "python -m yt_dlp -o /other"), rec)
    assert not proc.ours(Row(501, 500, 1001.0, "/usr/bin/ffmpeg -i a b"), rec)  # не вожак: команда не в счёт
    assert not proc.ours(Row(501, 500, 1001.0, "x /H"), {**rec, "marker": ""})


def test_reap_never_signals_self(tmp_path: Path) -> None:
    root = tmp_path / "procs"
    root.mkdir()
    me = os.getpid()
    pgid = os.getpgid(me)
    rec = {"pgid": pgid, "owner": DEAD_OWNER, "argv": ["x"], "started": 0, "marker": "/"}
    (root / "1.json").write_text(json.dumps(rec), encoding="utf-8")
    table = [Row(me, pgid, 1.0, "python / everything")]
    sent: list[int] = []
    assert proc.reap(root, table=lambda: table, kill=lambda pid, sig: sent.append(pid), grace=0) == []
    assert sent == []


def test_seconds_and_ps_table() -> None:
    assert [proc._seconds(x) for x in ("00:05", "01:02:03", "2-00:00:01")] == [5, 3723, 172801]  # pyright: ignore[reportPrivateUsage]
    me = next(r for r in proc.ps_table() if r.pid == os.getpid())
    assert me.pgid == os.getpgid(0) and abs(me.start - time.time()) < 24 * 3600 and "python" in me.command.lower()


def test_serve_reaps_orphans_before_start_and_children_on_stop(
    home: Path, started: list[subprocess.Popen[bytes]]
) -> None:
    """Служба: сироты прежней — при старте, свои оставшиеся дети — при штатной остановке."""
    paths = Paths.from_env()  # короткий корень из `home`: путь сокета до 103 байт
    paths.ensure_home()
    proc.track(paths.procs, str(paths.home))
    orphan = _spawn(started, SLEEP)
    proc.track(None)
    _orphan(paths.procs, orphan)
    seen: list[str] = []

    class Svc:
        async def run(self, stop: asyncio.Event) -> None:
            seen.append("orphan gone" if _gone(orphan, 0) else "orphan alive")
            _spawn(started, SLEEP)  # ребёнок, брошенный шагом
            seen.append("tracked" if len(list(paths.procs.iterdir())) == 1 else "not tracked")

        def subscribe(self, *_: object) -> None: ...

    asyncio.run(serve(Svc(), paths, asyncio.Event()))  # pyright: ignore[reportArgumentType]
    assert seen == ["orphan gone", "tracked"]
    assert _gone(started[-1]) and list(paths.procs.iterdir()) == []
    assert proc.LEDGER.root is None
