"""`media-transcribe doctor` (adapters/doctor.py): каждая проверка на подменах — ok, warn, fail, служба не запущена,
форма `--json` и код выхода. Настоящие программы, Связка, мост и служба не трогаются: `Env.run`, `Env.connect` и
`Env.bridge_call` — подделки, папки — во временной папке теста. И сверка требования к подписи `requirement.sh`."""

import json
import os
import plistlib
import shutil
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from media_transcribe import __version__, cli
from media_transcribe.adapters import doctor, launchagent
from media_transcribe.adapters.local_asr import MacAsr, asr_root
from media_transcribe.adapters.pot import SCRIPT, WHEEL_NAME, Pot
from media_transcribe.adapters.socket_client import NotRunning
from media_transcribe.app.paths import Paths
from media_transcribe.core import errors as E
from media_transcribe.core import protocol
from media_transcribe.core.errors import MTError

ROOT = Path(__file__).resolve().parents[1]
REQUIREMENT_SH = ROOT / "app" / "scripts" / "requirement.sh"
REQ = 'designated => identifier "com.latark.media-transcribe.bar" and certificate leaf = H"00aa"'

type Answer = subprocess.CompletedProcess[str] | Exception


def _done(cmd: list[str], code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(cmd, code, out, err)


def _key(cmd: list[str]) -> str:
    """Ключ ответа подделки: имя программы и первый аргумент (`codesign -d`, `security find-identity`)."""
    return f"{Path(cmd[0]).name} {cmd[1] if len(cmd) > 1 else ''}".strip()


@dataclass
class FakeRun:
    """Подделка `proc.call`: ответ по ключу `_key`, все вызовы — в `calls`."""

    answers: dict[str, tuple[int, str]] = field(default_factory=dict[str, tuple[int, str]])
    raises: dict[str, Exception] = field(default_factory=dict[str, Exception])
    calls: list[list[str]] = field(default_factory=list[list[str]])

    def __call__(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        assert timeout > 0  # предел у каждого вызова
        self.calls.append(cmd)
        key = _key(cmd)
        if key in self.raises:
            raise self.raises[key]
        if key == "security find-generic-password":  # ответ на конкретную службу Связки важнее общего
            service = cmd[cmd.index("-s") + 1]
            code, out = self.answers.get(f"{key} {service}", self.answers[key])
            return _done(cmd, code, out)
        code, out = self.answers[key]
        return _done(cmd, code, out)


@dataclass
class FakeLink:
    hello: dict[str, Any]
    status: dict[str, Any] | Exception
    closed: bool = False

    def request(self, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        assert op == "status"
        if isinstance(self.status, Exception):
            raise self.status
        return self.status

    def close(self) -> None:
        self.closed = True


def _exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@dataclass
class World:
    """Исправная установка во временной папке; тест портит одну часть и смотрит итог."""

    root: Path
    run: FakeRun
    link: FakeLink
    bridge: Callable[[str, dict[str, Any]], object]
    connect_error: Exception | None = None
    langs: Callable[[], list[str]] = lambda: ["en-US", "ru-RU"]

    @property
    def user(self) -> Path:
        return self.root / "user"

    @property
    def bin(self) -> Path:
        return self.root / "brew" / "bin"

    @property
    def plist(self) -> Path:
        return launchagent.plist_path(self.user)

    @property
    def app(self) -> Path:
        return self.user / "Applications" / doctor.APP_NAME

    @property
    def paths(self) -> Paths:
        return Paths(home=self.root / "home", out_root=self.root / "out")

    def env(self) -> doctor.Env:
        def connect(path: Path) -> doctor.Link:
            assert path == self.paths.socket
            if self.connect_error is not None:
                raise self.connect_error
            return self.link

        return doctor.Env(
            paths=self.paths,
            user=self.user,
            run=self.run,
            ocr_languages=self.langs,
            connect=connect,
            bridge_call=self.bridge,
            bridge_dir=self.root / "bridge",
            project=self.root / "proj",
            uid=501,
            path_env=str(self.root / "agent-bin"),
        )

    def checks(self) -> dict[str, doctor.Check]:
        return {c.name: c for c in doctor.run_checks(self.env())}


def _bridge_ok(op: str, args: dict[str, Any]) -> object:
    assert (op, args) == ("krisp.list", {"page": 1, "limit": 1})
    return {"rows": [], "page": 1, "limit": 1}


@pytest.fixture
def world(tmp_path: Path) -> World:
    root = tmp_path
    for name in ("ffmpeg", "ffprobe", "deno"):
        _exe(root / "brew" / "bin" / name)
    python = _exe(root / "proj" / ".venv" / "bin" / "python")
    (root / "proj" / ".git").mkdir(parents=True)
    (root / "bridge").mkdir()  # мост на машине подключён
    _exe(root / "agent-bin" / "media-transcribe")
    plist = launchagent.plist_path(root / "user")
    plist.parent.mkdir(parents=True)
    paths = Paths(home=root / "home", out_root=root / "out")
    data = launchagent.plist_data(paths, str(python))
    env_vars: dict[str, str] = data["EnvironmentVariables"]  # type: ignore[assignment]
    env_vars["PATH"] = str(root / "brew" / "bin")
    plist.write_bytes(plistlib.dumps(data))
    app = root / "user" / "Applications" / doctor.APP_NAME / "Contents"
    app.mkdir(parents=True)
    (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleVersion": "72"}))
    paths.home.mkdir(parents=True)
    (paths.home / doctor.REQUIREMENT_FILE).write_text(REQ + "\n", encoding="utf-8")
    skill = root / "proj" / "skills" / "media-transcribe"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\n", encoding="utf-8")
    (root / "user" / ".claude" / "skills").mkdir(parents=True)
    (root / "user" / ".claude" / "skills" / "media-transcribe").symlink_to(skill)
    pot_ready(Pot(asr_root()))  # генератор PO-токенов поставлен (`setup --pot`)
    run = FakeRun(
        answers={
            "ffmpeg -version": (0, "ffmpeg version 7.1 Copyright"),
            "ffprobe -version": (0, "ffprobe version 7.1 Copyright"),
            "deno --version": (0, "deno 2.1.0"),
            "plutil -lint": (0, f"{plist}: OK"),
            "launchctl print": (0, "gui/501/com.latark.media-transcribe = {\n\tstate = running\n}"),
            "security find-generic-password": (0, 'keychain: "login"\nattributes: …'),
            "say -v": (0, "Alex                en_US    # Hello\nMilena              ru_RU    # Здравствуйте\n"),
            "security find-identity": (0, '  1) ABCDEF "media-transcribe dev" (CSSMERR_TP_NOT_TRUSTED)\n'),
            "codesign --verify": (0, ""),
            "codesign -d": (0, f"Executable=…\n{REQ}\n"),
            "git -C": (0, "72\n"),
        }
    )
    hello = {"v": protocol.VERSION, "min_v": protocol.MIN_VERSION, "caps": list(protocol.CAPS), "server": __version__}
    status: dict[str, Any] = {
        "queue": {
            "krisp": {"ok": True, "last_probe": "2026-12-11T05:00:00+07:00", "meeting": "0" * 32},
            "youtube": {"logged_in": True, "reason": None, "checked": "2026-12-11T04:00:00+07:00"},
        },
        "jobs": [],
    }
    return World(root, run, FakeLink(hello, status), _bridge_ok)


def pot_ready(pot: Pot) -> None:
    for f in (pot.plugins / WHEEL_NAME, pot.server / SCRIPT):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("")
    (pot.server / "node_modules").mkdir(exist_ok=True)
    pot.marker.write_text(json.dumps({"version": "2.0.2"}))


def _status_of(world: World) -> dict[str, str]:
    return {name: c.status for name, c in world.checks().items()}


# --- всё исправно, форма вывода, код выхода ---


def test_healthy_install_all_ok(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    statuses = _status_of(world)
    assert set(statuses.values()) == {doctor.OK}, statuses
    assert len(statuses) == 19
    assert world.link.closed  # соединение со службой закрыто
    code = cli.run_doctor(cli.build_parser().parse_args(["doctor"]), world.env())
    assert code == 0
    out = capsys.readouterr().out
    assert out.rstrip().endswith("итог: ok 19, warn 0, fail 0")
    assert "исправить:" not in out


def test_json_shape_and_exit_code_on_fail(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.connect_error = NotRunning("mt.sock")
    code = cli.run_doctor(cli.build_parser().parse_args(["doctor", "--json"]), world.env())
    assert code == cli.EXIT_DOCTOR_FAIL != 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False
    assert data["error"]["code"] == "DOCTOR_FAIL"
    assert "socket" in data["error"]["message"]
    assert data["summary"] == {"ok": 16, "warn": 0, "fail": 3, "off": 0}
    for check in data["checks"]:
        assert set(check) == {"name", "title", "status", "detail", "fix"}
        assert check["status"] in ("ok", "warn", "fail", "off")
        if check["status"] != "ok":
            assert check["fix"]  # у каждой проблемы — команда исправления


def test_json_ok_and_warn_only_exit_zero(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.run.answers["say -v"] = (0, "Alex                en_US    # Hello\n")
    code = cli.run_doctor(cli.build_parser().parse_args(["doctor", "--json"]), world.env())
    assert code == 0  # warn не меняет код выхода
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True and "error" not in data
    assert data["summary"] == {"ok": 18, "warn": 1, "fail": 0, "off": 0}


def test_main_dispatches_doctor_without_service(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[doctor.Env] = []

    def fake(env: doctor.Env) -> list[doctor.Check]:
        seen.append(env)
        return [doctor.Check("x", "x", doctor.FAIL, "плохо", "починить")]

    monkeypatch.setattr(doctor, "run_checks", fake)
    assert cli.main(["doctor"]) == cli.EXIT_DOCTOR_FAIL
    assert "FAIL  x: плохо" in capsys.readouterr().out
    assert seen[0].paths == Paths.from_env()


# --- служба не запущена ---


def test_service_not_in_launchd_socket_fix_is_install(world: World) -> None:
    world.connect_error = NotRunning("mt.sock")
    world.run.answers["launchctl print"] = (113, "Could not find service")
    c = world.checks()["socket"]
    assert c.status == doctor.FAIL and str(c.fix).endswith("uv run media-transcribe install")
    assert "kickstart" not in str(c.fix)


def test_service_not_running_fails_service_checks_only(world: World) -> None:
    world.connect_error = NotRunning("mt.sock")
    checks = world.checks()
    for name in ("socket", "youtube", "krisp_probe"):
        assert checks[name].status == doctor.FAIL
        assert "служба не запущена" in checks[name].detail
    # launchd держит процесс, а сокет молчит — не переустановка, а журнал и перезапуск
    assert "launchctl kickstart -k gui/501/com.latark.media-transcribe" in str(checks["socket"].fix)
    assert "state = running" in checks["socket"].detail
    assert "сокет службы" in str(checks["youtube"].fix) and "сокет службы" in str(checks["krisp_probe"].fix)
    others = {n: c.status for n, c in checks.items() if n not in ("socket", "youtube", "krisp_probe")}
    assert set(others.values()) == {doctor.OK}


def test_real_connect_without_socket_is_not_running(world: World, home: Path) -> None:
    env = world.env()
    env.paths = Paths.from_env()  # короткий путь сокета (`home`): длинный macOS не принимает вовсе
    env.connect = doctor.Env(paths=env.paths).connect  # настоящий Client, сокета нет
    checks = {c.name: c for c in doctor.run_checks(env)}
    assert checks["socket"].status == doctor.FAIL
    assert "служба не запущена" in checks["socket"].detail


def test_service_hangs_on_hello(world: World) -> None:
    world.connect_error = TimeoutError()
    checks = world.checks()
    assert checks["socket"].status == doctor.FAIL
    assert "не ответила на hello" in checks["socket"].detail


def test_status_request_fails(world: World) -> None:
    world.link.status = ConnectionError("служба закрыла соединение")
    checks = world.checks()
    assert checks["socket"].status == doctor.OK
    for name in ("youtube", "krisp_probe"):
        assert checks[name].status == doctor.FAIL
        assert "не ответила на status" in checks[name].detail


def test_not_running_message_points_to_doctor(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["status"]) == cli.EXIT_NOT_RUNNING
    assert "media-transcribe doctor" in capsys.readouterr().err
    assert cli.main(["status", "--json"]) == cli.EXIT_NOT_RUNNING
    data = json.loads(capsys.readouterr().out)
    assert data["error"]["code"] == "NOT_RUNNING"
    assert "media-transcribe doctor" in data["error"]["message"]


# --- программы Homebrew ---


def test_program_missing_from_service_path(world: World) -> None:
    (world.bin / "ffmpeg").unlink()
    _exe(world.root / "agent-bin" / "ffmpeg")  # в PATH сессии есть — не в счёт: служба его не увидит
    c = world.checks()["ffmpeg"]
    assert c.status == doctor.FAIL
    assert "не найден в PATH службы" in c.detail and c.fix == "brew install ffmpeg"


def test_service_path_from_plist_or_default(world: World) -> None:
    assert doctor._service_path(world.env()) == str(world.bin)  # pyright: ignore[reportPrivateUsage]
    world.plist.unlink()
    assert doctor._service_path(world.env()) == launchagent.SERVICE_PATH  # pyright: ignore[reportPrivateUsage]


def test_program_does_not_start(world: World) -> None:
    world.run.answers["deno --version"] = (1, "dyld: Library not loaded")
    c = world.checks()["deno"]
    assert c.status == doctor.FAIL and "код 1" in c.detail and c.fix == "brew install deno"


def test_ocr_needs_russian_in_apple_vision(world: World) -> None:
    assert world.checks()["ocr"].status == doctor.OK
    world.langs = lambda: ["en-US", "fr-FR"]
    c = world.checks()["ocr"]
    assert c.status == doctor.FAIL
    assert "ru-RU" in c.detail

    def missing() -> list[str]:
        raise MTError(E.BAD_REQUEST, "нет ocrmac")

    world.langs = missing
    c = world.checks()["ocr"]
    assert c.status == doctor.FAIL
    assert c.fix is not None
    assert "uv sync" in c.fix


def test_plist_missing(world: World) -> None:
    world.plist.unlink()
    c = world.checks()["plist"]
    assert c.status == doctor.FAIL and "не поставлена" in c.detail
    assert str(c.fix).endswith("uv run media-transcribe install")


def test_plist_lint_fails(world: World) -> None:
    world.run.answers["plutil -lint"] = (1, "x.plist: Encountered unknown tag")
    c = world.checks()["plist"]
    assert c.status == doctor.FAIL and "plutil -lint" in c.detail


def test_plist_python_missing(world: World) -> None:
    (world.root / "proj" / ".venv" / "bin" / "python").unlink()
    c = world.checks()["plist"]
    assert c.status == doctor.FAIL and "python службы не найден" in c.detail
    assert "uv sync" in str(c.fix)


def test_launchd_unknown_or_not_running(world: World) -> None:
    world.run.answers["launchctl print"] = (113, "Could not find service")
    c = world.checks()["launchd"]
    assert c.status == doctor.FAIL and "не знает службу gui/501/" in c.detail
    world.run.answers["launchctl print"] = (0, "\tstate = waiting\n")
    c = world.checks()["launchd"]
    assert c.status == doctor.FAIL and "state = waiting" in c.detail


def test_socket_other_version_or_caps_warn(world: World) -> None:
    world.link.hello["server"] = "0.0.9"
    c = world.checks()["socket"]
    assert c.status == doctor.WARN and "0.0.9" in c.detail
    world.link.hello["server"] = __version__
    world.link.hello["caps"] = list(protocol.CAPS[:-1])
    c = world.checks()["socket"]
    assert c.status == doctor.WARN and protocol.CAPS[-1] in c.detail
    world.link.hello["caps"] = list(protocol.CAPS)
    world.link.hello["v"] = protocol.VERSION + 1
    assert world.checks()["socket"].status == doctor.WARN


# --- ключ Krisp ---


def test_key_check_never_reads_value(world: World) -> None:
    assert "-w" not in doctor.key_command() and "-g" not in doctor.key_command()
    world.checks()
    calls = [c for c in world.run.calls if _key(c) == "security find-generic-password"]
    assert len(calls) == 1
    assert "-w" not in calls[0] and "-g" not in calls[0]
    assert calls[0][-4:] == ["-s", "media-transcribe-krisp", "-a", "token"]


def test_key_under_old_name(world: World) -> None:
    world.run.answers["security find-generic-password media-transcribe-krisp"] = (doctor.ITEM_NOT_FOUND, "")
    c = world.checks()["krisp_key"]
    assert c.status == doctor.OK and "expert-corpus-krisp/token" in c.detail
    asked = [c[-3] for c in world.run.calls if _key(c) == "security find-generic-password"]
    assert asked == ["media-transcribe-krisp", "expert-corpus-krisp"]


def test_key_missing_or_keychain_locked(world: World) -> None:
    world.run.answers["security find-generic-password"] = (doctor.ITEM_NOT_FOUND, "")
    c = world.checks()["krisp_key"]
    assert c.status == doctor.OFF and "не подключён" in c.detail
    assert str(c.fix).startswith("security add-generic-password -U -s media-transcribe-krisp -a token -w ")
    world.run.answers["security find-generic-password"] = (51, "")
    checks = world.checks()
    assert checks["krisp_key"].status == doctor.FAIL and "код 51" in checks["krisp_key"].detail
    assert checks["bridge_krisp"].status == doctor.OK  # Krisp настроен, но не читается: мост проверяется


def test_without_krisp_and_bridge_doctor_is_ok(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.run.answers["security find-generic-password"] = (doctor.ITEM_NOT_FOUND, "")
    (world.root / "bridge").rmdir()
    Pot(asr_root()).marker.unlink()  # и PO-токенов нет: всё это по желанию

    def never(op: str, args: dict[str, Any]) -> object:
        raise AssertionError("мост не спрашивают, когда его нет")

    world.bridge = never
    code = cli.run_doctor(cli.build_parser().parse_args(["doctor", "--json"]), world.env())
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True and "error" not in data
    off = [c["name"] for c in data["checks"] if c["status"] == "off"]
    assert off == ["pot", "krisp_key", "bridge_krisp", "youtube", "krisp_probe"]
    assert data["summary"] == {"ok": 14, "warn": 0, "fail": 0, "off": 5}
    text = doctor.format_checks(doctor.run_checks(world.env()))
    assert "off   ключ Krisp в Связке" in text and "подключить: security add-generic-password" in text
    assert text.endswith("итог: ok 14, warn 0, fail 0, не подключено 5")


def test_bridge_absent_with_krisp_key_is_off(world: World) -> None:
    (world.root / "bridge").rmdir()
    checks = world.checks()
    assert checks["bridge_krisp"].status == checks["youtube"].status == doctor.OFF
    assert "расшифровка идёт на Mac" in checks["bridge_krisp"].detail
    assert checks["krisp_key"].status == checks["krisp_probe"].status == doctor.OK


def test_bridge_krisp_not_asked_without_krisp(world: World) -> None:
    """Мост есть, ключа Krisp нет: модуль krisp моста не спрашивают."""
    world.run.answers["security find-generic-password"] = (doctor.ITEM_NOT_FOUND, "")
    checks = world.checks()
    assert checks["bridge_krisp"].status == doctor.OFF
    assert checks["youtube"].status == doctor.OK


# --- мост, YouTube, проба ---


@pytest.mark.parametrize(
    ("code", "fix_part"),
    [
        (E.NO_BRIDGE, "bridge status"),
        (E.NOT_LOGGED_IN, "app.krisp.ai"),
        (E.WRONG_PROFILE, "bind krisp"),
        (E.AMBIGUOUS_PROFILE, "default"),
        (E.INTERNAL, "bridge status"),
    ],
)
def test_bridge_errors(world: World, code: str, fix_part: str) -> None:
    def failing(op: str, args: dict[str, Any]) -> object:
        raise MTError(code, "мост krisp.list: нет")

    world.bridge = failing
    c = world.checks()["bridge_krisp"]
    assert c.status == doctor.FAIL and c.detail.startswith(code)
    assert fix_part in str(c.fix)


@pytest.mark.parametrize(("code", "calls"), [(E.NETWORK, 2), (E.INTERNAL, 2), (E.NOT_LOGGED_IN, 1)])
def test_bridge_retries_transient_error_once(world: World, code: str, calls: int) -> None:
    seen: list[str] = []

    def flaky(op: str, args: dict[str, Any]) -> object:
        seen.append(op)
        if len(seen) == 1:
            raise MTError(code, "мост krisp.list: нет ответа")
        return _bridge_ok(op, args)

    world.bridge = flaky
    c = world.checks()["bridge_krisp"]
    assert len(seen) == calls
    assert c.status == (doctor.OK if calls == 2 else doctor.FAIL)


def test_bridge_wrong_shape(world: World) -> None:
    world.bridge = lambda op, args: ["не объект"]
    c = world.checks()["bridge_krisp"]
    assert c.status == doctor.FAIL and "не той формы" in c.detail


def _queue(world: World, key: str) -> dict[str, Any]:
    """Часть `queue` поддельного status — тест меняет её на месте."""
    status = world.link.status
    assert isinstance(status, dict)
    part: dict[str, Any] = status["queue"][key]
    return part


def test_youtube_states(world: World) -> None:
    yt = _queue(world, "youtube")
    yt.update(logged_in=False, reason="Мост: модуль youtube не привязан к профилю")
    c = world.checks()["youtube"]
    assert c.status == doctor.WARN and "не привязан" in c.detail and "bind youtube" in str(c.fix)
    yt.update(logged_in=None, reason=None)
    c = world.checks()["youtube"]
    assert c.status == doctor.WARN and "ещё не проверяла" in c.detail


def test_krisp_probe_states(world: World) -> None:
    krisp = _queue(world, "krisp")
    krisp.clear()
    krisp.update(ok=True, last_probe=None, skipped="нет адаптера или тестовой встречи")
    c = world.checks()["krisp_probe"]
    assert c.status == doctor.WARN and c.fix == "media-transcribe krisp probe --create"
    krisp.update(ok=False, last_probe="2026-12-11T05:00:00+07:00", error={"code": "NOT_LOGGED_IN", "message": "нет"})
    c = world.checks()["krisp_probe"]
    assert c.status == doctor.FAIL and "NOT_LOGGED_IN" in c.detail


# --- голос, сертификат, приложение, команда, навык ---


def test_milena_missing_is_warn(world: World) -> None:
    world.run.answers["say -v"] = (0, "Milenax             ru_RU    # нет\n")
    c = world.checks()["milena"]
    assert c.status == doctor.WARN and "Milena" in str(c.fix)


def test_certificate_missing(world: World) -> None:
    world.run.answers["security find-identity"] = (0, "     0 identities found\n")
    c = world.checks()["certificate"]
    assert c.status == doctor.WARN and str(c.fix).endswith("tools/make-signing-identity.sh")
    keychain = next(cmd for cmd in world.run.calls if _key(cmd) == "security find-identity")[-1]
    assert keychain.endswith("Library/Keychains/login.keychain-db")


def test_app_missing_is_warn(world: World) -> None:

    shutil.rmtree(world.app)
    checks = world.checks()
    assert checks["app_signature"].status == doctor.WARN
    assert checks["app_build"].status == doctor.WARN
    assert not any(Path(c[0]).name == "codesign" for c in world.run.calls)


def test_app_signature_invalid(world: World) -> None:
    world.run.answers["codesign --verify"] = (1, "a sealed resource is missing or invalid")
    c = world.checks()["app_signature"]
    assert c.status == doctor.FAIL and "не валидна" in c.detail


def test_app_signature_adhoc(world: World) -> None:
    world.run.answers["codesign -d"] = (0, 'designated => cdhash H"1234"\n')
    c = world.checks()["app_signature"]
    assert c.status == doctor.FAIL and "ad-hoc" in c.detail and "make-signing-identity" in str(c.fix)


def test_app_signature_without_reference(world: World) -> None:
    (world.paths.home / doctor.REQUIREMENT_FILE).unlink()
    c = world.checks()["app_signature"]
    assert c.status == doctor.WARN and "эталона нет" in c.detail and "bundle.sh" in str(c.fix)


def test_app_signature_changed(world: World) -> None:
    world.run.answers["codesign -d"] = (0, REQ.replace("00aa", "11bb"))
    c = world.checks()["app_signature"]
    assert c.status == doctor.FAIL and "изменилось" in c.detail and "11bb" in c.detail and "00aa" in c.detail


def test_app_signature_no_requirement_line(world: World) -> None:
    world.run.answers["codesign -d"] = (1, "code object is not signed at all")
    assert world.checks()["app_signature"].status == doctor.FAIL


def test_app_build_differs_from_git(world: World) -> None:
    world.run.answers["git -C"] = (0, "75\n")
    c = world.checks()["app_build"]
    assert c.status == doctor.WARN and "сборка 72, коммитов 75" in c.detail


def test_app_build_without_git_skips(world: World) -> None:
    (world.root / "proj" / ".git").rmdir()
    c = world.checks()["app_build"]
    assert c.status == doctor.OK and "пропущена" in c.detail
    assert not any(_key(cmd) == "git -C" for cmd in world.run.calls)


def test_command_and_skill_missing_are_warn(world: World) -> None:
    (world.root / "agent-bin" / "media-transcribe").unlink()
    (world.user / ".claude" / "skills" / "media-transcribe").unlink()
    checks = world.checks()
    assert checks["command"].status == doctor.WARN and "uv tool install -e" in str(checks["command"].fix)
    assert checks["skill"].status == doctor.WARN and "ln -sfn" in str(checks["skill"].fix)


# --- проверка не роняет остальные ---


def test_crashing_check_is_fail_and_others_go_on(world: World) -> None:
    world.run.raises["launchctl print"] = subprocess.TimeoutExpired(["/bin/launchctl", "print"], 15)
    world.run.raises["say -v"] = OSError("нет программы")
    checks = world.checks()
    assert checks["launchd"].status == doctor.FAIL
    assert checks["launchd"].detail == "проверка упала: launchctl не ответил за 15 с"
    assert checks["milena"].status == doctor.FAIL and "OSError" in checks["milena"].detail
    assert checks["certificate"].status == doctor.OK  # после упавших — дальше


def test_every_external_program_has_absolute_or_known_name(world: World) -> None:
    world.checks()
    names = {Path(cmd[0]).name for cmd in world.run.calls}
    assert names == {
        "ffmpeg",
        "ffprobe",
        "deno",
        "plutil",
        "launchctl",
        "security",
        "say",
        "codesign",
        "git",
    }


def test_default_env_runs_through_proc_call(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    seen: list[tuple[list[str], float]] = []

    def fake_call(cmd: list[str], *, timeout: float, **_: object) -> subprocess.CompletedProcess[str]:
        seen.append((cmd, timeout))
        return _done(cmd)

    monkeypatch.setattr(doctor.proc, "call", fake_call)
    doctor.Env(paths=world.paths).run(["/usr/bin/true"], doctor.PROGRAM_TIMEOUT)
    assert seen == [(["/usr/bin/true"], doctor.PROGRAM_TIMEOUT)]


# --- requirement.sh: эталон требования к подписи ---


def _requirement(tmp_path: Path, designated: str) -> subprocess.CompletedProcess[str]:
    """`requirement.sh` с поддельным `codesign` в PATH: он печатает `designated` как `codesign -d -r-`."""
    fake = _exe(tmp_path / "bin" / "codesign")
    fake.write_text(f"#!/bin/sh\nprintf '%s\\n' '{designated}'\n", encoding="utf-8")
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "MT_HOME": str(tmp_path / "home")}
    return subprocess.run(
        ["/bin/bash", str(REQUIREMENT_SH), str(tmp_path / "X.app")],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=30,
    )


def test_requirement_first_build_writes_reference(tmp_path: Path) -> None:
    done = _requirement(tmp_path, REQ)
    assert done.returncode == 0
    ref = tmp_path / "home" / "app-requirement.txt"
    assert ref.read_text(encoding="utf-8") == REQ + "\n"
    assert REQ in done.stdout and "Эталон требования записан" in done.stdout
    assert "ВНИМАНИЕ" not in done.stderr
    again = _requirement(tmp_path, REQ)
    assert "совпадает с эталоном" in again.stdout and "ВНИМАНИЕ" not in again.stderr


def test_requirement_changed_is_loud_and_keeps_reference(tmp_path: Path) -> None:
    _requirement(tmp_path, REQ)
    changed = REQ.replace("00aa", "11bb")
    done = _requirement(tmp_path, changed)
    assert done.returncode == 0  # предупреждение, не сбой сборки
    assert "ВНИМАНИЕ: требование к подписи изменилось" in done.stderr
    assert "11bb" in done.stderr and "00aa" in done.stderr
    assert (tmp_path / "home" / "app-requirement.txt").read_text(encoding="utf-8") == REQ + "\n"


def test_requirement_adhoc_is_loud_and_writes_nothing(tmp_path: Path) -> None:
    done = _requirement(tmp_path, 'designated => cdhash H"1234"')
    assert done.returncode == 0
    assert "ВНИМАНИЕ: подпись ad-hoc" in done.stderr
    assert not (tmp_path / "home" / "app-requirement.txt").exists()


def test_bundle_calls_requirement_after_signing() -> None:
    text = (ROOT / "app" / "scripts" / "bundle.sh").read_text(encoding="utf-8")
    sign = text.index('codesign --force --sign "$SIGN_WITH"')
    assert text.index('"$APP_DIR/scripts/requirement.sh" "$OUT"') > sign
    assert os.access(REQUIREMENT_SH, os.X_OK)


def test_command_only_in_project_venv_is_warn(world: World) -> None:
    (world.root / "agent-bin" / "media-transcribe").unlink()
    (world.root / "agent-bin" / "media-transcribe").symlink_to(
        _exe(world.root / "proj" / ".venv" / "bin" / "media-transcribe")
    )
    c = world.checks()["command"]
    assert c.status == doctor.WARN
    assert "uv tool install -e" in str(c.fix)


def test_command_under_uv_run_finds_uv_tool_copy(world: World) -> None:
    """`uv run` ставит .venv проекта первым в PATH, копия uv tool — дальше: это не повод для warn."""
    venv_bin = world.root / "proj" / ".venv" / "bin"
    _exe(venv_bin / "media-transcribe")
    env = replace(world.env(), path_env=os.pathsep.join([str(venv_bin), str(world.root / "agent-bin")]))
    c = {x.name: x for x in doctor.run_checks(env)}["command"]
    assert c.status == doctor.OK
    assert c.detail == str(world.root / "agent-bin" / "media-transcribe")


# --- расшифровка на Mac ---


def test_engine_states(world: World, tmp_path: Path) -> None:
    c = world.checks()["engine"]
    assert (c.status, c.detail.split(":")[0]) == (doctor.OK, "engine auto, local_model auto")
    assert "parakeet готова; tinyasr готова; gigaam готова" in c.detail
    bare = MacAsr(tmp_path / "no-asr")

    def with_asr(asr: MacAsr) -> doctor.Check:
        env = world.env()
        env.asr = asr
        return {x.name: x for x in doctor.run_checks(env)}["engine"]

    c = with_asr(bare)  # модели нет, Krisp есть — запасной путь пуст: warn
    assert c.status == doctor.WARN and c.fix == "media-transcribe setup"
    world.run.answers["security find-generic-password"] = (doctor.ITEM_NOT_FOUND, "")
    c = with_asr(bare)  # ни Krisp, ни модели — расшифровывать нечем
    assert c.status == doctor.FAIL and "расшифровывать нечем" in c.detail
    queue = world.link.status["queue"]  # type: ignore[index]
    queue["engine"] = {"mode": "krisp", "krisp_failure": "local", "model": "gigaam", "krisp_down_until": None}
    assert with_asr(bare).status == doctor.OK  # только Krisp: модель не нужна
    queue["engine"]["mode"] = "local"
    c = with_asr(bare)
    assert c.status == doctor.FAIL and c.fix == "media-transcribe setup --model gigaam"
    world.connect_error = OSError("нет сокета")
    assert with_asr(MacAsr(Path(str(bare.root)))).status == doctor.FAIL  # служба не запущена: умолчания, модели нет


def test_engine_auto_with_one_model_and_broken_weights(world: World) -> None:
    """`auto`: готова одна модель — warn «работает только она»; вес подменён (тот же размер, время другое) — sha256
    не сошёлся, модель не готова."""
    asr = MacAsr(asr_root())
    asr.marker("parakeet").unlink()
    c = world.checks()["engine"]
    assert c.status == doctor.WARN and "работают только tinyasr, gigaam" in c.detail
    asr.marker("tinyasr").unlink()
    c = world.checks()["engine"]
    assert c.status == doctor.WARN and "работает только gigaam" in c.detail and c.fix == "media-transcribe setup"
    weights = asr.snapshot("gigaam") / "v4_rnnt_encoder.onnx"
    os.utime(weights, ns=(1, 1))
    c = world.checks()["engine"]
    assert "gigaam: веса не сошлись с закреплёнными" in c.detail
    assert c.status == doctor.WARN  # Krisp есть — запасной путь пуст


def test_pot_is_optional(world: World) -> None:
    pot = Pot(asr_root())
    pot.marker.unlink()
    c = world.checks()["pot"]
    assert c.status == doctor.OFF and c.fix == "media-transcribe setup --pot"
    pot_ready(pot)
    c = world.checks()["pot"]
    assert c.status == doctor.OK and c.detail.startswith("bgutil 2.0.2")
