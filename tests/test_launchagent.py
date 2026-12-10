"""`media-transcribe install` (adapters/launchagent.py): после bootout — ждать выхода прежней службы, bootstrap с
повтором при коде 5. launchctl — подмена: настоящий launchd тесты не трогают."""

import subprocess
from pathlib import Path

import pytest

from media_transcribe.adapters import launchagent as la
from media_transcribe.app.paths import Paths
from media_transcribe.cli import EXIT_ERROR, main


class Launchctl:
    """launchctl по сценарию: `print` находит службу `alive_prints` раз, bootstrap отвечает кодами по очереди."""

    def __init__(self, *, alive_prints: int = 0, bootstrap: list[int] | None = None) -> None:
        self.alive_prints = alive_prints
        self.codes = list(bootstrap or [0])
        self.calls: list[str] = []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(args[0])
        if args[0] == "print":
            alive = self.alive_prints > 0
            self.alive_prints -= 1
            return subprocess.CompletedProcess(args, 0 if alive else 113, "", "" if alive else "Could not find service")
        if args[0] == "bootstrap":
            code = self.codes.pop(0) if len(self.codes) > 1 else self.codes[0]
            return subprocess.CompletedProcess(
                args, code, "", "Bootstrap failed: 5: Input/output error" if code else ""
            )
        return subprocess.CompletedProcess(args, 0, "", "")


class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Paths:
    monkeypatch.setenv("HOME", str(tmp_path))
    return Paths(home=tmp_path / "home", out_root=tmp_path / "out", logs=tmp_path / "logs")


def test_install_waits_until_old_service_gone(paths: Paths) -> None:
    lc, clock = Launchctl(alive_prints=3), Clock()
    dest = la.install(paths, launchctl=lc, sleep=clock.sleep, clock=clock.now)
    assert dest.is_file() and (paths.log.parent).is_dir()
    assert lc.calls == ["bootout", "print", "print", "print", "print", "bootstrap"]
    assert clock.slept == [la.GONE_POLL] * 3


def test_install_retries_bootstrap_on_code_5(paths: Paths) -> None:
    lc, clock = Launchctl(bootstrap=[5, 5, 0]), Clock()
    la.install(paths, launchctl=lc, sleep=clock.sleep, clock=clock.now)
    assert lc.calls.count("bootstrap") == 3
    assert clock.slept == [la.BOOTSTRAP_PAUSE] * 2


def test_wait_gone_has_limit(paths: Paths) -> None:
    lc, clock = Launchctl(alive_prints=10_000), Clock()
    assert la.wait_gone(lc, clock.sleep, clock.now) is False
    assert la.GONE_WAIT <= clock.t <= la.GONE_WAIT + la.GONE_POLL
    assert la.wait_gone(Launchctl(), clock.sleep, clock.now) is True


def test_install_gives_up_after_tries(paths: Paths) -> None:
    lc, clock = Launchctl(bootstrap=[5]), Clock()
    with pytest.raises(la.LaunchError) as e:
        la.install(paths, launchctl=lc, sleep=clock.sleep, clock=clock.now)
    assert lc.calls.count("bootstrap") == la.BOOTSTRAP_TRIES
    assert str(e.value).startswith(f"launchctl bootstrap: код 5 после {la.BOOTSTRAP_TRIES} попыток")
    assert "Input/output error" in str(e.value)


def test_install_other_code_no_retry(paths: Paths) -> None:
    lc, clock = Launchctl(bootstrap=[37]), Clock()
    with pytest.raises(la.LaunchError, match="код 37:"):
        la.install(paths, launchctl=lc, sleep=clock.sleep, clock=clock.now)
    assert lc.calls.count("bootstrap") == 1 and clock.slept == []


def test_uninstall_waits_and_removes_plist(paths: Paths) -> None:
    lc, clock = Launchctl(), Clock()
    la.install(paths, launchctl=lc, sleep=clock.sleep, clock=clock.now)
    lc2 = Launchctl(alive_prints=1)
    dest = la.uninstall(launchctl=lc2, sleep=clock.sleep)
    assert not dest.exists() and lc2.calls == ["bootout", "print", "print"]


def test_cli_install_error_is_message(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MT_HOME", str(paths.home))
    monkeypatch.setenv("MT_OUT", str(paths.out_root))

    def failing(p: Paths) -> Path:
        raise la.LaunchError("launchctl bootstrap: код 5 после 5 попыток: Input/output error")

    monkeypatch.setattr(la, "install", failing)
    assert main(["install"]) == EXIT_ERROR
    assert capsys.readouterr().err.strip() == "install: launchctl bootstrap: код 5 после 5 попыток: Input/output error"


def test_service_python_prefers_project_venv(tmp_path: Path) -> None:
    pkg = tmp_path / "src" / "media_transcribe" / "__init__.py"
    pkg.parent.mkdir(parents=True)
    pkg.touch()
    assert la.service_python(pkg, "/tool/python") == "/tool/python"  # .venv нет — python запуска
    venv = tmp_path / ".venv" / "bin" / "python"
    venv.parent.mkdir(parents=True)
    venv.touch()
    assert la.service_python(pkg, "/tool/python") == str(venv.resolve())
