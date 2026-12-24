"""`uninstall --dry-run` и `--purge` (adapters/purge.py): только на временных корнях, настоящие launchd, `uv`,
домашняя папка и `~/Documents/media-transcribe` не участвуют. Защита путей проверена отдельными тестами."""

# pyright: reportPrivateUsage=false

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from media_transcribe.adapters import purge
from media_transcribe.adapters.launchagent import LABEL
from media_transcribe.app.paths import Paths
from media_transcribe.cli import main


class FakeRun:
    """`uv tool list` показывает инструмент `tools_has`; остальное записывается."""

    def __init__(self, *, has_tool: bool = True) -> None:
        self.has_tool = has_tool
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if cmd[:3] == ["uv", "tool", "list"]:
            out = "media-transcribe v0.1.0\n- media-transcribe\n" if self.has_tool else "ruff v0.1\n"
            return subprocess.CompletedProcess(cmd, 0, out, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


def fake_launchctl(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args, 113 if args[0] == "print" else 0, "", "")


class World:
    """Домашняя папка пользователя целиком во временной папке, с тем, что ставит bootstrap."""

    def __init__(self, root: Path) -> None:
        self.user = root / "user"
        self.paths = Paths(
            home=self.user / "Library/Application Support/media-transcribe",
            out_root=self.user / "Documents/media-transcribe",
        )
        self.plist = self.user / "Library/LaunchAgents" / f"{LABEL}.plist"
        self.app = self.user / "Applications/Media Transcribe.app"
        self.logs = self.user / "Library/Logs/media-transcribe"
        self.skill = self.user / ".claude/skills/media-transcribe"
        self.source = root / "repo-skill"
        for d in (
            self.paths.home / "jobs/1",
            self.paths.out_root / "talk",
            self.app / "Contents",
            self.logs,
            self.source,
        ):
            d.mkdir(parents=True)
        (self.paths.home / "queue.sqlite3").write_text("db")
        (self.paths.out_root / "talk/transcript.md").write_text("мои результаты")
        (self.logs / "service.log").write_text("log")
        self.plist.parent.mkdir(parents=True)
        self.plist.write_text("plist")
        self.skill.parent.mkdir(parents=True)
        self.skill.symlink_to(self.source)

    def purge(
        self,
        run: FakeRun | None = None,
        *,
        dry_run: bool = False,
        yes: bool = False,
        is_tty: Callable[[], bool] | None = None,
        ask: Callable[[str], str] = input,
    ) -> int:
        return purge.run_purge(
            self.paths,
            dry_run=dry_run,
            yes=yes,
            user_home=self.user,
            is_tty=is_tty,
            ask=ask,
            run=run or FakeRun(),
            launchctl=fake_launchctl,
        )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(tmp_path)
    monkeypatch.setenv("HOME", str(w.user))  # launchagent.plist_path берёт Path.home()
    return w


def test_dry_run_touches_nothing_and_lists_paths(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    before = sorted(p for p in world.user.parent.rglob("*"))
    assert world.purge(dry_run=True) == 0
    assert sorted(p for p in world.user.parent.rglob("*")) == before
    out = capsys.readouterr().out
    for path in (world.plist, world.app, world.paths.home, world.logs, world.skill):
        assert "[есть]" in out
        assert str(path) in out
    assert f"{world.paths.out_root} — ваши результаты" in out
    assert "security delete-identity" in out
    assert "security delete-generic-password -s media-transcribe-krisp" in out
    assert "expert-corpus-krisp" in out


def test_dry_run_marks_missing(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.plist.unlink()
    world.skill.unlink()
    assert world.purge(FakeRun(has_tool=False), dry_run=True) == 0
    out = capsys.readouterr().out
    assert f"[нет] служба (LaunchAgent): {world.plist}" in out
    assert "[нет] команда для агентов" in out
    assert "[есть] приложение" in out


def test_purge_removes_everything_except_results(world: World) -> None:
    run = FakeRun()
    assert world.purge(run, yes=True, is_tty=lambda: False) == 0
    assert not world.plist.exists()
    assert not world.app.exists()
    assert not world.paths.home.exists()
    assert not world.logs.exists()
    assert not world.skill.is_symlink()
    assert world.source.is_dir()  # цель ссылки жива
    assert (world.paths.out_root / "talk/transcript.md").read_text() == "мои результаты"
    assert ["uv", "tool", "uninstall", "media-transcribe"] in run.calls
    assert ["pkill", "-x", "MediaTranscribeBar"] in run.calls


def test_purge_removes_app_with_old_bundle_name(world: World) -> None:
    old = world.user / "Applications/MediaTranscribeBar.app"
    (old / "Contents").mkdir(parents=True)
    assert world.purge(FakeRun(), yes=True, is_tty=lambda: False) == 0
    assert not old.exists()
    assert not world.app.exists()


def test_purge_twice_is_idempotent(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    assert world.purge(FakeRun(), yes=True, is_tty=lambda: False) == 0
    capsys.readouterr()
    assert world.purge(FakeRun(has_tool=False), yes=True, is_tty=lambda: False) == 0
    assert "ок:" not in capsys.readouterr().out.replace("не ок:", "")


def test_purge_non_tty_requires_yes(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    assert world.purge(is_tty=lambda: False) == purge.EXIT_USAGE
    assert "нужен --yes" in capsys.readouterr().err
    assert world.app.exists()
    assert world.paths.home.exists()
    assert world.plist.exists()


def test_purge_tty_asks_and_declines(world: World) -> None:
    assert world.purge(is_tty=lambda: True, ask=lambda _q: "n") == purge.EXIT_USAGE
    assert world.paths.home.exists()
    assert world.purge(is_tty=lambda: True, ask=lambda _q: "y") == 0
    assert not world.paths.home.exists()


def test_purge_never_touches_out_root_even_under_mt_home(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    """MT_OUT внутри MT_HOME: корень службы не удаляется (содержит результаты), код 1."""
    nested = Paths(home=world.paths.home, out_root=world.paths.home / "results")
    (nested.out_root).mkdir()
    (nested.out_root / "keep.md").write_text("x")
    code = purge.run_purge(
        nested, user_home=world.user, run=FakeRun(), launchctl=fake_launchctl, yes=True, is_tty=lambda: False
    )
    assert code == purge.EXIT_ERROR
    assert (nested.out_root / "keep.md").exists()
    assert "содержит её" in capsys.readouterr().out


def test_purge_refuses_mt_home_equal_to_out(world: World) -> None:
    same = Paths(home=world.paths.out_root, out_root=world.paths.out_root)
    code = purge.run_purge(
        same, user_home=world.user, run=FakeRun(), launchctl=fake_launchctl, yes=True, is_tty=lambda: False
    )
    assert code == purge.EXIT_ERROR
    assert (same.out_root / "talk/transcript.md").exists()


def test_purge_refuses_paths_outside_user_home(world: World, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "file").write_text("x")
    other = Paths(home=outside, out_root=world.paths.out_root)
    code = purge.run_purge(
        other, user_home=world.user, run=FakeRun(), launchctl=fake_launchctl, yes=True, is_tty=lambda: False
    )
    assert code == purge.EXIT_ERROR
    assert (outside / "file").exists()


def test_purge_refuses_user_home_itself(world: World) -> None:
    bad = Paths(home=world.user, out_root=world.paths.out_root)
    code = purge.run_purge(
        bad, user_home=world.user, run=FakeRun(), launchctl=fake_launchctl, yes=True, is_tty=lambda: False
    )
    assert code == purge.EXIT_ERROR
    assert (world.user / "Documents").exists()


def test_guard_rejects_and_accepts(tmp_path: Path) -> None:
    user, out = tmp_path / "u", tmp_path / "u/Documents/mt"
    out.mkdir(parents=True)
    (tmp_path / "u/x").mkdir()
    assert purge._guard(tmp_path / "u/x", user, out) == (tmp_path / "u/x").resolve()
    for bad in (user, out, out / "a", tmp_path / "u/Documents", tmp_path, tmp_path / "outside"):
        with pytest.raises(purge.Refused):
            purge._guard(bad, user, out)


def test_guard_symlink_inside_home_to_outside_is_removed_as_link(world: World, tmp_path: Path) -> None:
    """Ссылка вместо корня службы: удаляется ссылка, цель цела."""
    target = tmp_path / "real"
    target.mkdir()
    (target / "keep").write_text("x")
    link = world.user / "linked-home"
    link.symlink_to(target)
    item = purge.Item("dir", "x", link, True)
    purge._delete(item, world.user, world.paths.out_root)
    assert not link.is_symlink()
    assert (target / "keep").exists()


def test_skill_directory_is_not_removed(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.skill.unlink()
    world.skill.mkdir()
    (world.skill / "SKILL.md").write_text("свой навык")
    assert world.purge(yes=True, is_tty=lambda: False) == 0
    assert (world.skill / "SKILL.md").exists()
    assert "это папка, а не ссылка" in capsys.readouterr().out


def test_mt_logs_custom_removes_only_service_log(world: World) -> None:
    custom = world.user / "mylogs"
    custom.mkdir()
    (custom / "service.log").write_text("x")
    (custom / "other.txt").write_text("keep")
    paths = Paths(home=world.paths.home, out_root=world.paths.out_root, logs=custom)
    assert (
        purge.run_purge(
            paths, user_home=world.user, run=FakeRun(), launchctl=fake_launchctl, yes=True, is_tty=lambda: False
        )
        == 0
    )
    assert not (custom / "service.log").exists()
    assert (custom / "other.txt").exists()


def test_uv_tool_failure_gives_exit_1(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["uv", "tool", "uninstall"]:
            return subprocess.CompletedProcess(cmd, 2, "", "boom")
        return FakeRun()(cmd)

    code = purge.run_purge(
        world.paths, user_home=world.user, run=run, launchctl=fake_launchctl, yes=True, is_tty=lambda: False
    )
    assert code == purge.EXIT_ERROR
    assert "не ок: команда для агентов" in capsys.readouterr().out


def test_cli_dry_run_and_purge_flags(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MT_HOME", str(world.paths.home))
    monkeypatch.setenv("MT_OUT", str(world.paths.out_root))
    monkeypatch.setattr(purge, "_run", FakeRun())
    monkeypatch.setattr(purge.run_purge.__globals__["launchagent"], "_launchctl", fake_launchctl)
    assert main(["uninstall", "--dry-run"]) == 0
    assert str(world.paths.home) in capsys.readouterr().out
    assert world.paths.home.exists()
    assert main(["uninstall", "--purge"]) == purge.EXIT_USAGE  # pytest: stdin не терминал
    assert world.paths.home.exists()
    assert main(["uninstall", "--purge", "--yes"]) == 0
    assert not world.paths.home.exists()
    assert (world.paths.out_root / "talk/transcript.md").exists()


def test_uninstall_without_flags_only_service(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MT_HOME", str(world.paths.home))
    monkeypatch.setenv("MT_OUT", str(world.paths.out_root))
    monkeypatch.setattr(purge.run_purge.__globals__["launchagent"], "_launchctl", fake_launchctl)
    assert main(["uninstall"]) == 0
    assert not world.plist.exists()
    assert world.paths.home.exists()
    assert world.app.exists()
