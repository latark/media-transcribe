"""`media-transcribe update` (ADR 0012): релизы, копия базы, обновление и откат на настоящем git во временной
папке, служба и CLI. Сеть, launchctl, uv, brew и сборка приложения — подделки."""

import asyncio
import contextlib
import json
import plistlib
import sqlite3
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from fakes import Fakes, FakeUpdates, wait_for
from test_launchagent import Launchctl

from media_transcribe import __version__, cli
from media_transcribe.adapters import asr_setup, launchagent, selfupdate, store
from media_transcribe.adapters import releases as remote
from media_transcribe.adapters.local_asr import MacAsr, asr_root
from media_transcribe.adapters.socket_client import NotRunning
from media_transcribe.adapters.store import SQLiteStore
from media_transcribe.app.paths import Paths
from media_transcribe.app.service import UPDATE_CHECK_SETTING, UPDATE_PAUSE, Service
from media_transcribe.core import errors as E
from media_transcribe.core import releases
from media_transcribe.core.errors import MTError

ROOT = Path(__file__).resolve().parents[1]
Release = releases.Release
Done = subprocess.CompletedProcess


# --- версии и релизы ---


def test_newest_takes_only_published_program_releases() -> None:
    items = [
        {"tag_name": "tinyasr-cli-v9.0.0"},
        {"tag_name": "v0.9.0", "draft": True},
        {"tag_name": "v0.8.0", "prerelease": True},
        {"tag_name": "v0.3.0", "html_url": "https://github.com/latark/media-transcribe/releases/tag/v0.3.0"},
        {"tag_name": "v0.2.10", "html_url": "javascript:alert(1)"},
        {"tag_name": "v1.0.0rc1"},
        "мусор",
    ]
    found = releases.newest(items)
    assert found is not None and (found.version, found.tag) == ("0.3.0", "v0.3.0")
    assert releases.newest(items[:3]) is None
    other = releases.newest([items[4]])
    assert other is not None and other.url == "https://github.com/latark/media-transcribe/releases/tag/v0.2.10"
    assert releases.newer("0.2.10", "0.2.9") and not releases.newer("0.2.0", "0.2.0")
    assert not releases.newer("мусор", "0.1.0")


def test_latest_reads_url_from_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed = tmp_path / "releases.json"
    feed.write_text(json.dumps([{"tag_name": "v9.1.0"}]))
    monkeypatch.setenv("MT_UPDATE_URL", feed.as_uri())
    found = remote.latest()
    assert found is not None and found.version == "9.1.0"
    feed.write_text("{}")
    with pytest.raises(ValueError, match="не список"):
        remote.latest()


def test_version_has_one_source() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'dynamic = ["version"]' in pyproject
    script = (ROOT / "app/scripts/bundle.sh").read_text(encoding="utf-8")
    line = next(x for x in script.splitlines() if x.startswith("VERSION="))
    cmd = f'APP_DIR="{ROOT}/app"; {line}; echo "$VERSION"'
    got = subprocess.run(["/bin/bash", "-c", cmd], check=True, capture_output=True, text=True, env={"PATH": "/usr/bin"})
    assert got.stdout.strip() == __version__
    assert f"\n## {__version__} " in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


# --- копия базы перед миграцией ---


def test_store_backs_up_before_migration(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    SQLiteStore(path).close()
    with sqlite3.connect(path) as db:
        db.execute(f"PRAGMA user_version={store.SCHEMA_VERSION - 1}")
        db.execute("CREATE TABLE mark(x)")
    db.close()
    copy = tmp_path / f"queue.sqlite3.v{store.SCHEMA_VERSION - 1}.bak"
    # миграция на таблицах новой схемы может не пройти — копия к этому времени уже снята
    with contextlib.suppress(sqlite3.Error, RuntimeError):
        SQLiteStore(path).close()
    assert store.schema_of(copy) == store.SCHEMA_VERSION - 1


def test_new_database_is_not_backed_up(tmp_path: Path) -> None:
    SQLiteStore(tmp_path / "queue.sqlite3").close()
    assert not list(tmp_path.glob("*.bak"))


# --- обновление на настоящем git ---


def git(folder: Path, *args: str) -> str:
    base = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "tag.gpgSign=false"]
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "HOME": str(folder)}
    done = subprocess.run([*base, *args], check=True, capture_output=True, text=True, env=env)
    return done.stdout.strip()


class Link:
    """Служба по ту сторону сокета: запоминает операции; `running` убывает с каждым `status`."""

    def __init__(self, *, running: int = 0, caps: tuple[str, ...] = ("update",)) -> None:
        self.running = running
        self.hello: dict[str, Any] = {"caps": list(caps)}
        self.reasons: set[str] = set()
        self.ops: list[str] = []

    def request(self, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        reason = str((args or {}).get("reason", ""))
        self.ops.append(f"{op} {reason}".strip())
        if op == "pause":
            self.reasons.add(reason)
        elif op == "resume":
            self.reasons.discard(reason)
        view = {"pause_reasons": sorted(self.reasons), "running": self.running}
        if op == "status":
            self.running = max(0, self.running - 1)
        return {"queue": view}

    def close(self) -> None:
        pass


@dataclass
class World:
    origin: Path
    clone: Path
    paths: Paths
    user: Path
    link: Link | None = None
    release: releases.Release | None = None
    commands: list[list[str]] = field(default_factory=list[list[str]])
    cwds: list[Path] = field(default_factory=list[Path])
    said: list[str] = field(default_factory=list[str])
    installed: list[Paths] = field(default_factory=list[Paths])
    codes: dict[str, int] = field(default_factory=dict[str, int])  # подстрока команды → код выхода
    tool_dir: Path | None = None
    now: float = 0.0

    def stream(self, cmd: list[str], timeout: float, cwd: Path) -> int:
        self.commands.append(cmd)
        self.cwds.append(cwd)
        line = " ".join(cmd)
        for part, code in list(self.codes.items()):
            if part in line:
                del self.codes[part]
                return code
        if "--finish" in cmd:
            selfupdate.finish(self.env())
        return 0

    def run(self, cmd: list[str], timeout: float) -> Done[str]:
        if cmd[0] == "git":
            return subprocess.run(cmd, check=False, capture_output=True, text=True)
        if cmd[1:3] == ["tool", "dir"]:
            return Done(cmd, 0, str(self.tool_dir or self.user / "no-tools"), "")
        self.commands.append(cmd)
        return Done(cmd, 1 if "check" in cmd else 0, "", "")

    def connect(self, path: Path) -> Link:
        if self.link is None:
            raise NotRunning("нет службы")
        return self.link

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def install(self, paths: Paths) -> Path:
        self.installed.append(paths)
        return paths.home

    def env(self) -> selfupdate.Env:
        return selfupdate.Env(
            self.paths, project=self.clone, user=self.user, say=self.said.append, run=self.run,
            stream=self.stream, connect=self.connect, latest=lambda: self.release, install=self.install,
            sleep=self.sleep, clock=lambda: self.now, which=lambda name: None, doctor=lambda: ["doctor: ок"],
        )  # fmt: skip

    def publish(self, version: str) -> str:
        """Новый коммит и тег в origin — «вышел релиз»."""
        (self.origin / "VERSION").write_text(version)
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", version)
        git(self.origin, "tag", f"v{version}")
        self.release = Release(version, f"v{version}", f"https://github.com/x/y/releases/tag/v{version}")
        return git(self.origin, "rev-parse", "HEAD")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    def venv_current(asr: MacAsr) -> bool:
        return True

    monkeypatch.setattr(asr_setup, "find_uv", lambda: "/bin/uv")
    monkeypatch.setattr(asr_setup, "venv_current", venv_current)
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    (origin / "VERSION").write_text(__version__)
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", "start")
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    paths = Paths(home=tmp_path / "home", out_root=tmp_path / "out")
    paths.ensure_home()
    SQLiteStore(paths.db).close()
    return World(origin, clone, paths, tmp_path / "user")


def _plist(world: World, project: Path, out: str) -> None:
    dest = launchagent.plist_path(world.user)
    dest.parent.mkdir(parents=True)
    env = {"MT_HOME": str(world.paths.home), "MT_OUT": out}
    data = {"ProgramArguments": [str(project / ".venv/bin/python")], "EnvironmentVariables": env}
    dest.write_bytes(plistlib.dumps(data))


def test_update_waits_for_step_moves_code_and_resumes(world: World) -> None:
    target = world.publish("0.99.0")
    world.link = Link(running=2)
    _plist(world, world.clone, "/somewhere/else")
    (world.user / "Applications" / selfupdate.APP_NAME).mkdir(parents=True)
    tools = world.user / "tools" / "media-transcribe"
    tools.mkdir(parents=True)
    (tools / "uv-receipt.toml").write_text(f'[tool]\nrequirements = [{{ name = "m", editable = "{world.clone}" }}]\n')
    world.tool_dir = tools.parent

    state = selfupdate.apply(world.env())

    assert state["status"] == "done", state
    assert git(world.clone, "rev-parse", "HEAD") == target
    assert state["to"] == {"version": "0.99.0", "commit": target}
    assert store.schema_of(Path(state["db_backup"])) == store.SCHEMA_VERSION
    assert world.link.ops[0] == "status" and world.link.ops[1] == "pause update"
    assert world.link.ops[-1] == "resume update" and not world.link.reasons
    lines = [" ".join(c) for c in world.commands]
    assert lines[0] == f"/bin/uv --directory {world.clone} sync --frozen"
    assert lines[1] == f"{world.clone}/.venv/bin/python -P -m media_transcribe update --finish"
    assert set(world.cwds) == {world.clone}  # запуски обновления не наследуют чужую рабочую папку
    assert f"/bin/uv tool install --force --editable {world.clone}" in lines
    assert lines[-1].endswith("tools/bootstrap.sh --app-only")
    assert [p.out_root for p in world.installed] == [Path("/somewhere/else")]
    assert selfupdate.state_view(world.paths) == {"state": "done", "message": None}
    # второй раз обновлять нечего, и прежняя точка отката цела
    assert selfupdate.apply(world.env())["status"] == "current"
    assert selfupdate.read_state(world.paths)["to"]["commit"] == target


def test_foreign_service_and_missing_parts_are_left_alone(world: World) -> None:
    world.publish("0.99.0")
    world.link = Link()
    _plist(world, world.user / "another-checkout", "/x")
    assert selfupdate.apply(world.env())["status"] == "done"
    assert world.installed == []
    assert any("не из этой папки" in s for s in world.said)
    assert not any("bootstrap.sh" in " ".join(c) for c in world.commands)


def test_update_refuses_to_touch_own_work(world: World) -> None:
    world.publish("0.99.0")
    start = git(world.clone, "rev-parse", "HEAD")
    (world.clone / "VERSION").write_text("моя правка")
    with pytest.raises(MTError, match="свои правки"):
        selfupdate.apply(world.env())
    git(world.clone, "checkout", "-q", "--", "VERSION")
    git(world.clone, "checkout", "-q", "-b", "feature")
    with pytest.raises(MTError, match="ветка feature"):
        selfupdate.apply(world.env())
    git(world.clone, "checkout", "-q", "main")
    (world.clone / "own").write_text("x")
    git(world.clone, "add", "own")
    git(world.clone, "commit", "-qm", "own")
    with pytest.raises(MTError, match="свои коммиты"):
        selfupdate.apply(world.env())
    assert git(world.clone, "rev-parse", "HEAD~1") == start
    assert selfupdate.state_view(world.paths)["state"] == "failed"


def test_update_from_tag_checkout_stays_detached(world: World) -> None:
    git(world.clone, "checkout", "-q", "--detach")
    target = world.publish("0.99.0")
    assert selfupdate.apply(world.env())["status"] == "done"
    assert git(world.clone, "rev-parse", "HEAD") == target
    assert git(world.clone, "branch", "--show-current") == ""


def test_step_too_long_aborts_and_removes_own_pause(world: World) -> None:
    world.publish("0.99.0")
    start = git(world.clone, "rev-parse", "HEAD")
    world.link = Link(running=10_000)
    with pytest.raises(selfupdate.StillRunning):
        selfupdate.apply(world.env(), wait=10)
    assert not world.link.reasons and git(world.clone, "rev-parse", "HEAD") == start
    assert world.commands == []


def test_old_service_gets_user_pause_and_keeps_owners_one(world: World) -> None:
    link = Link(caps=())
    world.link = link
    assert selfupdate.drain(world.env(), now=True, wait=1) == "user"
    assert selfupdate.drain(world.env(), now=True, wait=1) is None  # пауза уже стояла — не наша
    assert link.reasons == {"user"}


def test_failed_sync_returns_the_old_code(world: World) -> None:
    world.publish("0.99.0")
    start = git(world.clone, "rev-parse", "HEAD")
    world.link = Link()
    world.codes = {"sync --frozen": 1}
    with pytest.raises(MTError, match="uv sync"):
        selfupdate.apply(world.env())
    assert git(world.clone, "rev-parse", "HEAD") == start
    assert not world.link.reasons
    assert "to" not in selfupdate.read_state(world.paths)


def test_broken_second_half_is_reported_and_unpauses(world: World) -> None:
    world.publish("0.99.0")
    world.link = Link()
    world.codes = {"--finish": 3}
    state = selfupdate.apply(world.env())
    assert state["status"] == "failed" and "код 3" in state["message"]
    assert not world.link.reasons


def test_rollback_restores_code_and_newer_database_only_with_consent(world: World) -> None:
    with pytest.raises(MTError, match="откатывать нечего"):
        selfupdate.rollback(world.env())
    start = git(world.clone, "rev-parse", "HEAD")
    world.publish("0.99.0")
    selfupdate.apply(world.env())
    with sqlite3.connect(world.paths.db) as db:  # новая версия «сменила схему»
        db.execute(f"PRAGMA user_version={store.SCHEMA_VERSION + 1}")
    db.close()
    with pytest.raises(MTError, match="--yes"):
        selfupdate.rollback(world.env())
    state = selfupdate.rollback(world.env(), yes=True)
    assert state["status"] == "rolled_back", state
    assert git(world.clone, "rev-parse", "HEAD") == start
    assert git(world.clone, "branch", "--show-current") == "main"
    assert store.schema_of(world.paths.db) == store.SCHEMA_VERSION
    assert store.schema_of(world.paths.home / "backups/queue-rolled-back.sqlite3") == store.SCHEMA_VERSION + 1


def test_local_reapplies_current_code(world: World) -> None:
    world.link = Link()
    head = git(world.clone, "rev-parse", "HEAD")
    state = selfupdate.apply(world.env(), local=True)
    assert state["status"] == "done" and git(world.clone, "rev-parse", "HEAD") == head
    assert "db_backup" not in state


def test_copy_without_git_is_told_how_to_install(world: World, tmp_path: Path) -> None:
    with pytest.raises(MTError, match="git clone") as caught:
        selfupdate.apply(replace(world.env(), project=tmp_path))
    assert caught.value.code == E.UNSUPPORTED


def test_second_update_at_once_is_refused(world: World) -> None:
    with selfupdate._lock(world.paths), pytest.raises(MTError, match="уже идёт"):  # pyright: ignore[reportPrivateUsage]
        selfupdate.apply(world.env())


def test_models_are_refreshed_only_if_installed_and_stale(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []
    current = [True]

    def setup(asr: MacAsr, models: list[str], say: Callable[[str], None]) -> None:
        asked.append(models)

    def venv_current(asr: MacAsr) -> bool:
        return current[0]

    monkeypatch.setattr(asr_setup, "setup", setup)
    monkeypatch.setattr(asr_setup, "venv_current", venv_current)
    env = replace(world.env(), asr=MacAsr(asr_root()))
    selfupdate.finish(env)
    assert asked == []  # всё поставлено и совпадает с закреплённым
    current[0] = False
    selfupdate.finish(env)
    assert asked and "parakeet" in asked[0]


def test_interrupted_update_is_seen_as_failed(world: World) -> None:
    selfupdate.write_state(world.paths, {"status": "running", "pid": 2**22 + 12345})
    assert selfupdate.state_view(world.paths)["state"] == "failed"
    selfupdate.write_state(world.paths, {"status": "running", "pid": None, "started": "2000-01-01T00:00:00+00:00"})
    assert selfupdate.state_view(world.paths)["state"] == "failed"


def test_button_starts_one_shot_launch_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = Paths(home=tmp_path / "home", out_root=tmp_path / "out", logs=tmp_path / "logs")
    ctl = Launchctl()
    real = launchagent.start_update

    def start(p: Paths, python: str, env: Mapping[str, str]) -> Path:
        return real(p, python, env, launchctl=ctl)

    monkeypatch.setattr(launchagent, "start_update", start)
    monkeypatch.setattr(asr_setup, "find_uv", lambda: "/opt/uv/bin/uv")
    updates = selfupdate.ServiceUpdates(paths)
    updates.start()
    data = plistlib.loads((paths.home / "update.plist").read_bytes())
    assert data["Label"] == launchagent.UPDATE_LABEL != launchagent.LABEL
    assert data["ProgramArguments"][1:] == ["-P", "-m", "media_transcribe", "update"]
    assert data["WorkingDirectory"] == str(paths.home)
    assert data["EnvironmentVariables"]["MT_HOME"] == str(paths.home)
    assert data["EnvironmentVariables"]["PATH"].startswith("/opt/uv/bin:")
    assert ctl.calls == ["bootout", "print", "bootstrap"]
    assert updates.state()["state"] == "running"
    with pytest.raises(MTError, match="уже идёт"):
        updates.start()


def test_stream_runs_in_given_folder(tmp_path: Path) -> None:
    code = selfupdate._stream(["/bin/sh", "-c", "pwd > here"], 30, tmp_path)  # pyright: ignore[reportPrivateUsage]
    assert code == 0 and Path((tmp_path / "here").read_text().strip()).resolve() == tmp_path.resolve()


# --- служба ---


def _service(tmp_path: Path, updates: FakeUpdates) -> tuple[Service, SQLiteStore, list[tuple[str, Any]]]:
    paths = Paths(home=tmp_path / "home", out_root=tmp_path / "out")
    paths.ensure_home()
    db = SQLiteStore(paths.db)
    service = Service(db, replace(Fakes().ports, updates=updates), paths)
    events: list[tuple[str, Any]] = []
    service.subscribe(lambda name, data: events.append((name, data)))
    return service, db, events


def test_service_checks_daily_and_tells_once(tmp_path: Path) -> None:
    updates = FakeUpdates("0.99.0")
    service, db, events = _service(tmp_path, updates)
    ops = service._updates  # pyright: ignore[reportPrivateUsage]
    assert ops.due() == 0
    view = asyncio.run(service.update_check())
    assert view["available"] and view["latest"] == "0.99.0" and view["current"] == __version__
    due = ops.due()
    assert due is not None and due > releases.CHECK_EVERY - 60
    asyncio.run(service.update_check())
    assert [d["code"] for n, d in events if n == "alert"] == ["UPDATE"]
    updates.fail = OSError("нет сети")
    view = asyncio.run(service.update_check())
    assert view["error"] == "нет сети" and view["latest"] == "0.99.0"
    due = ops.due()
    assert due is not None and due <= releases.CHECK_RETRY
    asyncio.run(service.settings_set(UPDATE_CHECK_SETTING, False))
    assert ops.due() is None and service.settings_get()[UPDATE_CHECK_SETTING] is False
    with pytest.raises(MTError):
        asyncio.run(service.settings_set(UPDATE_CHECK_SETTING, "да"))
    updates.auto = False
    asyncio.run(service.settings_set(UPDATE_CHECK_SETTING, None))
    assert ops.due() is None
    db.close()


def test_service_prober_checks_when_due(tmp_path: Path) -> None:
    updates = FakeUpdates()
    service, db, _ = _service(tmp_path, updates)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(service.run(stop))
        await wait_for(lambda: updates.asked)
        stop.set()
        await task

    asyncio.run(go())
    assert updates.asked == 1
    db.close()


def test_service_reports_progress_and_drops_stale_pause(tmp_path: Path) -> None:
    updates = FakeUpdates()
    service, db, events = _service(tmp_path, updates)
    ops = service._updates  # pyright: ignore[reportPrivateUsage]
    updates.status = {"state": "running", "message": None}
    service.pause(None, UPDATE_PAUSE)
    assert ops.watch_once() < ops.watch_once() + 1
    assert UPDATE_PAUSE in service.pause_reasons()
    events.clear()
    updates.status = {"state": "failed", "message": "прервано"}
    ops.watch_once()
    assert UPDATE_PAUSE not in service.pause_reasons()
    assert events and events[-1][1]["update"]["state"] == "failed"
    asyncio.run(service.update_start())
    assert updates.started == 1
    db.close()


def test_service_without_adapter_says_unsupported(tmp_path: Path) -> None:
    paths = Paths(home=tmp_path, out_root=tmp_path / "out")
    db = SQLiteStore(paths.db)
    service = Service(db, Fakes().ports, paths)
    assert service.queue_view()["update"]["available"] is False
    with pytest.raises(MTError) as caught:
        asyncio.run(service.update_check())
    assert caught.value.code == E.UNSUPPORTED
    db.close()


# --- CLI ---


def _cli(world: World, *argv: str, patch: Callable[[selfupdate.Env], selfupdate.Env] | None = None) -> int:
    args = cli.build_parser().parse_args(["update", *argv])
    env = world.env()
    return cli.run_update(args, patch(env) if patch else env)


def test_cli_check_and_update(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    assert _cli(world, "--check") == 0
    assert "версий пока нет" in capsys.readouterr().out
    world.publish("0.99.0")
    assert _cli(world, "--check", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["update"]["available"] is True and data["update"]["latest"] == "0.99.0"
    assert _cli(world, "--check") == 0
    assert "обновить: media-transcribe update" in capsys.readouterr().out
    assert _cli(world) == 0
    assert "стоит версия 0.99.0" in capsys.readouterr().out
    assert _cli(world) == 0
    assert "обновлять нечего" in capsys.readouterr().out
    assert _cli(world, "--rollback") == 0
    assert f"вернул версию {__version__}" in capsys.readouterr().out


def test_cli_reports_failures(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.publish("0.99.0")
    world.link = Link(running=10_000)
    assert _cli(world, "--wait", "0.1") == cli.EXIT_WAIT_TIMEOUT
    capsys.readouterr()
    world.link = None
    world.codes = {"--finish": 1}
    assert _cli(world, "--json") == cli.EXIT_ERROR
    data = json.loads(capsys.readouterr().out)
    assert data["error"]["code"] == "UPDATE_FAILED" and data["error"]["hint"]

    def offline(env: selfupdate.Env) -> selfupdate.Env:
        def fail() -> releases.Release | None:
            raise OSError("нет сети")

        return replace(env, latest=fail)

    assert _cli(world, "--check", patch=offline) == cli.EXIT_ERROR
    assert "нет сети" in capsys.readouterr().err


def test_status_mentions_new_version() -> None:
    queue: dict[str, Any] = {"paused": False, "update": {"available": True, "latest": "0.99.0", "state": "idle"}}
    assert "вышла версия 0.99.0" in cli.format_status({"queue": queue, "jobs": []})
    queue["update"]["state"] = "running"
    assert "идёт обновление" in cli.format_status({"queue": queue, "jobs": []})
    assert cli.settings_value("update_check", "off") is False
    assert cli.settings_value("update_check", "") is None
