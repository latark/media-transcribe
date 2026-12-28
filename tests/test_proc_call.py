"""`proc.call` — единая точка запуска коротких программ (adapters/proc.py) и страж «других точек нет».

Настоящие `sleep` и `sh`: предел времени убивает всю группу (и внуков), запись журнала уходит, служба убита
посреди вызова — запись остаётся, `reap` при старте добивает процесс."""

import ast
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from media_transcribe.adapters import proc

SRC = Path(__file__).parent.parent / "src" / "media_transcribe"


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[Path]:
    root = tmp_path / "procs"
    proc.track(root, str(tmp_path))
    try:
        yield root
    finally:
        proc.track(None)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


def _grandchild(tmp_path: Path, script: str) -> tuple[list[str], Path]:
    """`sh`, который запускает `sleep 300` внуком и пишет его pid в файл."""
    pidfile = tmp_path / "pid"
    return ["/bin/sh", "-c", f"{script} echo $! > {pidfile}; wait"], pidfile


def _pid(pidfile: Path) -> int:
    return int(pidfile.read_text(encoding="utf-8"))


# --- как у subprocess.run ---


def test_call_returns_completed_process_as_run() -> None:
    r = proc.call(["/bin/sh", "-c", "echo out; echo err >&2; exit 3"], timeout=10)
    assert (r.returncode, r.stdout, r.stderr) == (3, "out\n", "err\n")
    assert r.args == ["/bin/sh", "-c", "echo out; echo err >&2; exit 3"]


def test_call_bytes_and_discarded_output() -> None:
    r = proc.call(["/bin/sh", "-c", "printf '\\377ok'"], timeout=10, text=False)
    assert r.stdout == b"\xffok"
    assert proc.call(["/bin/sh", "-c", "printf '\\377ok'"], timeout=10).stdout == "�ok"  # не ошибка декодирования
    r = proc.call(["/bin/sh", "-c", "echo x"], timeout=10, capture=False)
    assert (r.returncode, r.stdout, r.stderr) == (0, None, None)


def test_call_check_raises_called_process_error() -> None:
    with pytest.raises(subprocess.CalledProcessError) as e:
        proc.call(["/bin/sh", "-c", "echo boom >&2; exit 4"], timeout=10, check=True)
    assert e.value.returncode == 4
    assert e.value.stderr == "boom\n"
    assert proc.call(["/bin/sh", "-c", "exit 4"], timeout=10).returncode == 4  # без check — только код


def test_call_missing_program_is_oserror(ledger: Path) -> None:
    with pytest.raises(OSError):
        proc.call(["/нет/такой/программы"], timeout=10)
    assert not ledger.exists() or list(ledger.iterdir()) == []


def test_call_stdin_is_empty() -> None:
    """Интерактивного ввода у службы нет: программа, читающая stdin, получает конец файла, а не висит."""
    assert proc.call(["/bin/cat"], timeout=10).stdout == ""


def test_call_requires_timeout() -> None:
    with pytest.raises(TypeError):
        proc.call(["/bin/true"])  # pyright: ignore[reportCallIssue]


# --- журнал групп ---


def test_call_records_group_while_running_and_releases(ledger: Path) -> None:
    """Пока программа идёт — файл `<pgid>.json` с её командой; кончилась — файла нет."""
    seen = proc.call(
        [sys.executable, "-c", f"import os, time; time.sleep(0.3); print(sorted(os.listdir({str(ledger)!r})))"],
        timeout=30,
    )
    assert seen.stdout.strip().startswith("['") and seen.stdout.strip().endswith(".json']")
    assert list(ledger.iterdir()) == []


def test_call_releases_record_after_failure(ledger: Path) -> None:
    proc.call(["/bin/sh", "-c", "exit 1"], timeout=10)
    with pytest.raises(subprocess.CalledProcessError):
        proc.call(["/bin/sh", "-c", "exit 1"], timeout=10, check=True)
    assert list(ledger.iterdir()) == []


# --- предел времени ---


def test_timeout_kills_whole_group_and_releases(ledger: Path, tmp_path: Path) -> None:
    cmd, pidfile = _grandchild(tmp_path, "/bin/sleep 300 &")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as e:
        proc.call(cmd, timeout=1.0)
    assert time.monotonic() - started < 2.5, "предел сработал не вовремя"
    assert e.value.timeout == 1.0 and e.value.cmd == cmd
    assert _wait_gone(_pid(pidfile)), "внук группы пережил предел"
    assert list(ledger.iterdir()) == []


def test_timeout_without_ledger_still_kills_group(tmp_path: Path) -> None:
    cmd, pidfile = _grandchild(tmp_path, "/bin/sleep 300 &")
    with pytest.raises(subprocess.TimeoutExpired):
        proc.call(cmd, timeout=1.0)
    assert _wait_gone(_pid(pidfile))


def test_timeout_escalates_to_sigkill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Программа, игнорирующая SIGTERM (и внук от неё), добивается SIGKILL группе."""
    monkeypatch.setattr(proc, "GRACE", 0.5)
    cmd, pidfile = _grandchild(tmp_path, "trap '' TERM; /bin/sleep 300 &")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        proc.call(cmd, timeout=1.0)
    assert time.monotonic() - started < 10
    assert _wait_gone(_pid(pidfile)), "SIGTERM проигнорирован, SIGKILL не пришёл"


def test_timeout_leaves_no_zombie(tmp_path: Path) -> None:
    """После предела главный процесс уже `wait`-нут: `Popen` не оставляет зомби."""
    seen: list[proc.Proc] = []
    real = proc.spawn

    def spy(*a: object, **kw: object) -> proc.Proc:
        p = real(*a, **kw)  # pyright: ignore[reportArgumentType]
        seen.append(p)
        return p

    with pytest.MonkeyPatch.context() as m:
        m.setattr(proc, "spawn", spy)
        with pytest.raises(subprocess.TimeoutExpired):
            proc.call(["/bin/sleep", "300"], timeout=0.5)
    assert seen[0].returncode is not None
    assert not _alive(seen[0].pid)  # зомби ещё отвечал бы на kill(pid, 0)


def test_interrupt_kills_group_and_releases(ledger: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ctrl-C (или отмена потока) посреди вызова: группа убита, запись убрана, исключение идёт дальше."""
    real: Any = subprocess.Popen[bytes].communicate
    started: list[int] = []

    def fake(self: subprocess.Popen[bytes], *a: object, **kw: object) -> Any:
        if not started:
            started.append(self.pid)
            raise KeyboardInterrupt
        return real(self, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "communicate", fake)
    with pytest.raises(KeyboardInterrupt):
        proc.call(["/bin/sleep", "300"], timeout=60)
    assert not _alive(started[0])
    assert list(ledger.iterdir()) == []


# --- служба убита посреди вызова ---

SERVICE = """
import sys
from pathlib import Path
from media_transcribe.adapters import proc
proc.track(Path(sys.argv[1]), sys.argv[2])
proc.call(["/bin/sleep", "300"], timeout=300)
"""


def test_killed_service_leaves_record_and_reap_kills_process(tmp_path: Path) -> None:
    root = tmp_path / "procs"
    service = subprocess.Popen([sys.executable, "-c", SERVICE, str(root), str(tmp_path)])
    pgid = 0
    try:
        end = time.monotonic() + 30
        while time.monotonic() < end and not (root.is_dir() and list(root.glob("*.json"))):
            time.sleep(0.05)
        records = list(root.glob("*.json"))
        assert len(records) == 1, "вызов не записал группу в журнал"
        pgid = int(records[0].stem)
        service.kill()  # SIGKILL: ни `finally`, ни штатной остановки
        service.wait()
        assert _alive(pgid), "sleep должен пережить убитую службу — это и есть сирота"
        assert records[0].exists()
        assert proc.reap(root) == [pgid]  # следующий старт службы
        assert _wait_gone(pgid)
        assert list(root.iterdir()) == []
    finally:
        service.kill()
        service.wait()
        if pgid and _alive(pgid):
            os.kill(pgid, 9)


# --- страж: других точек запуска нет ---

# запуск без `proc`: только asr_worker.py и vad_worker.py — отдельные программы в своём окружении (asr-venv): пакета
# media_transcribe там нет, ffmpeg они зовут сами; их самих служба запускает через proc.run.
DIRECT_ALLOWED = {"adapters/proc.py", "adapters/asr_worker.py", "adapters/vad_worker.py"}
BANNED = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}


def _sources() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(SRC.rglob("*.py")):
        yield path.relative_to(SRC).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def _is_proc_call(node: ast.Call) -> bool:
    f = node.func
    return isinstance(f, ast.Attribute) and f.attr == "call" and isinstance(f.value, ast.Name) and f.value.id == "proc"


def test_no_direct_process_launch_outside_proc() -> None:
    banned = {("subprocess", n) for n in BANNED} | {("os", "system"), ("os", "popen")}
    found: list[str] = []
    for rel, tree in _sources():
        if rel in DIRECT_ALLOWED:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if (node.value.id, node.attr) in banned:
                    found.append(f"{rel}:{node.lineno} {node.value.id}.{node.attr}")
            elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
                found += [
                    f"{rel}:{node.lineno} from subprocess import {a.name}" for a in node.names if a.name in BANNED
                ]
    assert not found, "запуск программ — только через adapters/proc.py:\n" + "\n".join(found)


def test_every_proc_call_names_its_timeout() -> None:
    calls = 0
    for rel, tree in _sources():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _is_proc_call(node):
                calls += 1
                kw = {k.arg: k.value for k in node.keywords}
                assert "timeout" in kw, f"{rel}:{node.lineno}: proc.call без timeout"
                val = kw["timeout"]
                assert not (isinstance(val, ast.Constant) and val.value is None), f"{rel}:{node.lineno}: timeout=None"
    assert calls >= 12  # страж не пустой: вызовов в src столько, сколько их там есть


@pytest.mark.parametrize("name", ["asr_worker.py", "vad_worker.py"])
def test_direct_exceptions_have_timeout(name: str) -> None:
    """`asr_worker.py` и `vad_worker.py` запускают ffmpeg прямо: предел времени обязателен и там."""
    tree = ast.parse((SRC / "adapters" / name).read_text(encoding="utf-8"))
    runs = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "run"
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "subprocess"
    ]
    assert runs
    assert all(any(k.arg == "timeout" for k in n.keywords) for n in runs)
