"""PO-токены по желанию (adapters/pot.py): флаги yt-dlp, `setup --pot` без сети и без Deno — подмены программ."""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from media_transcribe.adapters import pot as potmod
from media_transcribe.adapters import proc
from media_transcribe.adapters.pot import SCRIPT, SERVER_COMMIT, WHEEL_NAME, Pot, setup_pot
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError

WHEEL = b"wheel-bytes"


def ready(pot: Pot) -> None:
    for f in (pot.plugins / WHEEL_NAME, pot.server / SCRIPT):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("")
    (pot.server / "node_modules").mkdir()
    pot.marker.write_text(json.dumps({"version": "2.0.2"}))


def test_args_empty_until_ready(tmp_path: Path) -> None:
    pot = Pot(tmp_path)
    assert pot.args() == [] and pot.version() is None
    ready(pot)
    assert pot.args() == [
        "--plugin-dirs", str(tmp_path / "pot" / "plugins"),
        "--extractor-args", f"youtubepot-bgutilscript:server_home={tmp_path / 'pot' / 'bgutil' / 'server'}",
    ]  # fmt: skip
    assert pot.version() == "2.0.2"
    (pot.server / "node_modules").rmdir()
    assert pot.args() == []  # пакеты генератора не поставлены — ступень пропускается


class Programs:
    """Вместо git и deno: запоминает команды, `git clone` создаёт папку с нужным коммитом."""

    def __init__(self, commit: str = SERVER_COMMIT) -> None:
        self.cmds: list[list[str]] = []
        self.commit = commit
        self.fail: str | None = None

    def __call__(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.cmds.append(cmd)
        line = " ".join(cmd)
        if self.fail and self.fail in line:
            return subprocess.CompletedProcess(cmd, 1, "", "error: что-то сломалось\n")
        if "clone" in cmd:
            repo = Path(cmd[-1])  # как настоящий репозиторий 2.0.2: генератор — в `server/`
            (repo / ".git").mkdir(parents=True)
            (repo / "server" / SCRIPT).parent.mkdir(parents=True)
            (repo / "server" / SCRIPT).write_text("")
        if cmd[0] == "/bin/sh":
            (Path(cmd[4]) / "node_modules").mkdir(exist_ok=True)
        out = {"rev-parse": self.commit + "\n", "--version": "deno 2.6.1 (stable)\nv8\n"}
        for key, value in out.items():
            if key in cmd:
                return subprocess.CompletedProcess(cmd, 0, value, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture
def progs(monkeypatch: pytest.MonkeyPatch) -> Programs:
    p = Programs()
    monkeypatch.setattr(proc, "call", p)
    monkeypatch.setattr(potmod.shutil, "which", lambda name: f"/bin/{name}")  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(potmod, "WHEEL_SHA256", hashlib.sha256(WHEEL).hexdigest())
    return p


def test_setup_installs_and_is_idempotent(tmp_path: Path, progs: Programs, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    pot = Pot(tmp_path)
    fetched: list[str] = []
    said: list[str] = []
    got = setup_pot(pot, said.append, lambda url: fetched.append(url) or WHEEL)
    assert got == {"pot": str(pot.home), "version": "2.0.2", "deno": "deno 2.6.1 (stable)"}
    assert pot.ready() and (pot.plugins / WHEEL_NAME).read_bytes() == WHEEL
    assert fetched == [potmod.WHEEL_URL]
    clone = next(c for c in progs.cmds if "clone" in c)
    assert clone[clone.index("--branch") + 1] == "2.0.2" and "--depth" in clone
    install = next(c for c in progs.cmds if c[0] == "/bin/sh")
    assert install[2] == 'cd "$1" && exec "$2" install --allow-scripts=npm:canvas --frozen'
    assert install[4:] == [str(pot.home / "bgutil" / "server"), "/bin/deno"]  # пакеты — в папке генератора
    check = next(c for c in progs.cmds if str(pot.server / SCRIPT) in c)
    cache = tmp_path / "xdg" / "bgutil-ytdlp-pot-provider"
    assert f"--allow-write={cache}" in check and "--allow-run" not in " ".join(check)  # пишет только в свой кэш
    mark = json.loads(pot.marker.read_text())
    assert mark["commit"] == SERVER_COMMIT and mark["deno"].startswith("deno 2.6")
    progs.cmds.clear()
    setup_pot(pot, said.append, lambda url: pytest.fail("колесо уже есть"))
    assert not any("clone" in c for c in progs.cmds)  # тот же коммит — генератор не качается заново


def test_setup_rejects_wrong_wheel(tmp_path: Path, progs: Programs) -> None:
    with pytest.raises(MTError) as err:
        setup_pot(Pot(tmp_path), lambda _: None, lambda url: b"other")
    assert "sha256" in err.value.message
    assert not (Pot(tmp_path).plugins / WHEEL_NAME).exists()


def test_setup_rejects_wrong_commit(tmp_path: Path, progs: Programs) -> None:
    progs.commit = "0" * 40
    with pytest.raises(MTError) as err:
        setup_pot(Pot(tmp_path), lambda _: None, lambda url: WHEEL)
    assert "вместо закреплённого" in err.value.message
    assert not Pot(tmp_path).marker.exists()


def test_setup_failed_step_names_it(tmp_path: Path, progs: Programs) -> None:
    progs.fail = "--allow-scripts"
    with pytest.raises(MTError) as err:
        setup_pot(Pot(tmp_path), lambda _: None, lambda url: WHEEL)
    assert err.value.message == "deno install: код 1 (error: что-то сломалось)"
    assert not Pot(tmp_path).ready()


def test_setup_without_deno(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(potmod.shutil, "which", lambda name: None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    with pytest.raises(MTError) as err:
        setup_pot(Pot(tmp_path), lambda _: None, lambda url: WHEEL)
    assert err.value.code == E.UNAVAILABLE and err.value.message.startswith("нужен deno: brew install deno")


def test_run_timeout_and_missing_program(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(proc, "call", slow)
    with pytest.raises(MTError) as err:
        potmod._run(["/bin/x"], "проба", 120)  # pyright: ignore[reportPrivateUsage]
    assert err.value.message == "проба: не кончилось за 2 мин"

    def missing(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(2, "нет файла")

    monkeypatch.setattr(proc, "call", missing)
    with pytest.raises(MTError) as err:
        potmod._run(["/bin/x"], "проба")  # pyright: ignore[reportPrivateUsage]
    assert err.value.code == E.UNAVAILABLE


def test_cache_dir_like_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert potmod.cache_dir() == tmp_path / ".cache" / "bgutil-ytdlp-pot-provider"
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "x"))
    assert potmod.cache_dir() == tmp_path / "x" / "bgutil-ytdlp-pot-provider"
