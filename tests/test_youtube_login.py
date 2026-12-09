"""Вход в YouTube и выбор профиля Chrome: разбор `Local State`, проверка cookies, операции службы и профиль для yt-dlp.
Профили, почты и cookies — синтетические, в базе cookies только имена и сроки."""

import asyncio
import json
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import Fakes, QuietCtx
from test_fetchers import BOT, YT, Run, checked, fail, ok
from test_socket import connect, running

from media_transcribe.adapters import chrome_profiles as cp
from media_transcribe.adapters import fetchers as fx
from media_transcribe.adapters import subtitles
from media_transcribe.app.ports import JSON
from media_transcribe.app.service import YOUTUBE_PROFILE_SETTING
from media_transcribe.core import errors as E

CHROME_EPOCH = 11_644_473_600


@pytest.fixture
def short_root() -> Iterator[Path]:
    root = Path(tempfile.mkdtemp(prefix="mt-"))  # короткий путь: сокет на macOS не длиннее 103 байт
    yield root
    shutil.rmtree(root, ignore_errors=True)


def make_root(tmp: Path, names: dict[str, tuple[str, str | None]]) -> Path:
    """Папка «Chrome»: `Local State` с профилями {папка: (имя, почта)}."""
    info: dict[str, JSON] = {}
    for d, (name, mail) in names.items():
        info[d] = {"name": name, **({"user_name": mail} if mail else {})}
        (tmp / d).mkdir(parents=True)
    (tmp / "Local State").write_text(json.dumps({"profile": {"info_cache": info}}), encoding="utf-8")
    return tmp


def put_cookies(root: Path, profile: str, rows: list[tuple[str, str, float]], *, network: bool = True) -> None:
    """База cookies профиля: (узел, имя, срок в секундах Unix; 0 — сессионная)."""
    db = root / profile / ("Network/Cookies" if network else "Cookies")
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, expires_utc INTEGER, encrypted_value BLOB)")
    for host, name, exp in rows:
        utc = 0 if exp == 0 else int((exp + CHROME_EPOCH) * 1_000_000)
        con.execute("INSERT INTO cookies VALUES (?,?,?,?)", (host, name, utc, b"v10-synthetic"))
    con.commit()
    con.close()


SOON = time.time() + 86400
GONE = time.time() - 86400


def test_profiles_parsed_from_local_state(tmp_path: Path) -> None:
    root = make_root(tmp_path, {"Default": ("Person 1", "a@example.test"), "Profile 3": ("Видео", None)})
    assert cp.profiles(root) == [
        {"dir": "Default", "name": "Person 1", "user_name": "a@example.test"},
        {"dir": "Profile 3", "name": "Видео"},
    ]


def test_profiles_broken_or_missing_state(tmp_path: Path) -> None:
    assert cp.profiles(tmp_path) == []
    (tmp_path / "Local State").write_text("{не json", encoding="utf-8")
    assert cp.profiles(tmp_path) == []
    (tmp_path / "Local State").write_text('{"profile": {"info_cache": 5}}', encoding="utf-8")
    assert cp.profiles(tmp_path) == []


def test_default_profile_is_the_one_named_youtube(tmp_path: Path) -> None:
    root = make_root(tmp_path, {"Default": ("Person 1", None), "Profile 7": ("YouTube", None)})
    assert cp.default_profile(root) == "Profile 7"
    assert cp.effective_profile(None, root) == "Profile 7"
    assert cp.effective_profile("Default", root) == "Default"
    assert cp.default_profile(tmp_path / "нет") == "YouTube"


@pytest.mark.parametrize("name", ["LOGIN_INFO", "__Secure-3PSID", "SAPISID"])
def test_login_cookie_alive_means_logged_in(tmp_path: Path, name: str) -> None:
    root = make_root(tmp_path, {"P": ("YouTube", None)})
    put_cookies(root, "P", [(".youtube.com", name, SOON)])
    assert cp.logged_in(root, "P") is True


def test_login_expired_foreign_or_other_cookie_is_not_login(tmp_path: Path) -> None:
    root = make_root(tmp_path, {"A": ("a", None), "B": ("b", None), "C": ("c", None), "D": ("d", None)})
    put_cookies(root, "A", [(".youtube.com", "LOGIN_INFO", GONE)])  # просрочена
    put_cookies(root, "B", [(".example.test", "SAPISID", SOON)])  # чужой узел
    put_cookies(root, "C", [(".youtube.com", "PREF", SOON), (".youtube.com", "VISITOR_INFO1_LIVE", SOON)])
    assert [cp.logged_in(root, p) for p in "ABC"] == [False, False, False]
    assert cp.logged_in(root, "D") is False  # базы нет
    assert cp.logged_in(root, "../A") is False  # из корня профилей не выходим
    assert cp.logged_in(root, "") is False


def test_session_cookie_and_old_cookies_location(tmp_path: Path) -> None:
    root = make_root(tmp_path, {"P": ("p", None)})
    put_cookies(root, "P", [(".google.com", "SAPISID", 0)], network=False)  # сессионная, база без Network/
    assert cp.logged_in(root, "P") is True


def test_service_never_returns_cookie_values(tmp_path: Path) -> None:
    root = make_root(tmp_path, {"P": ("p", "a@example.test")})
    put_cookies(root, "P", [(".youtube.com", "LOGIN_INFO", SOON)])
    ops = cp.YoutubeChrome(root)
    assert ops.login("P") is True  # да/нет, ничего больше


class FakeYoutube:
    def __init__(self, logged: dict[str, bool]) -> None:
        self.logged = logged
        self.used: list[object] = []
        self.checked: list[str] = []

    def profiles(self) -> list[JSON]:
        return [{"dir": "Default", "name": "Person 1", "user_name": "a@example.test"}, {"dir": "P3", "name": "YouTube"}]

    def use_profile(self, setting: object) -> str:
        self.used.append(setting)
        return setting if isinstance(setting, str) and setting else "P3"

    def login(self, profile: str) -> bool:
        self.checked.append(profile)
        return self.logged.get(profile, False)


def test_youtube_login_op_and_startup_check(short_root: Path) -> None:
    yt = FakeYoutube({"P3": True})

    async def go() -> None:
        async with running(short_root, workers=True, fakes=Fakes(youtube=yt)) as (paths, service):
            await asyncio.sleep(0.2)  # проверка при старте службы
            q = service.queue_view()["youtube"]
            assert isinstance(q, dict)
            assert q["logged_in"] is True
            assert q["profile"] == "P3"
            assert isinstance(q["checked"], str)
            c = await connect(paths)
            await c.request("hello", {"v": 1})
            res = await c.request("youtube_login")
            assert res["result"]["logged_in"] is True
            assert res["result"]["profile"] == "P3"
            assert set(res["result"]) == {"logged_in", "profile", "checked"}

    asyncio.run(go())
    assert yt.checked[0] == "P3"  # первая проверка — при старте


def test_profile_change_rechecks_login(short_root: Path) -> None:
    yt = FakeYoutube({"P3": True, "Default": False})

    async def go() -> None:
        async with running(short_root, fakes=Fakes(youtube=yt)) as (paths, service):
            c = await connect(paths)
            await c.request("hello", {"v": 1})
            profiles = (await c.request("chrome_profiles"))["result"]
            assert profiles["selected"] == "P3"
            assert profiles["profiles"][0]["user_name"] == "a@example.test"
            assert (await c.request("settings_set", {"key": YOUTUBE_PROFILE_SETTING, "value": "Default"}))["ok"]
            assert service.store.setting(YOUTUBE_PROFILE_SETTING) == "Default"
            q = service.queue_view()["youtube"]
            assert isinstance(q, dict)
            assert (q["profile"], q["logged_in"]) == ("Default", False)  # перепроверено сразу, без вызова youtube_login
            await c.request("settings_set", {"key": YOUTUBE_PROFILE_SETTING, "value": None})
            assert service.store.setting(YOUTUBE_PROFILE_SETTING) is None

    asyncio.run(go())
    assert yt.checked == ["Default", "P3"]


def test_settings_set_whitelist_and_types(short_root: Path) -> None:
    async def go() -> None:
        async with running(short_root, fakes=Fakes(youtube=FakeYoutube({}))) as (paths, _):
            c = await connect(paths)
            await c.request("hello", {"v": 1})
            assert (await c.request("settings_set", {"key": "krisp_limit_bytes", "value": "1"}))["error"][
                "code"
            ] == E.BAD_REQUEST
            assert (await c.request("settings_set", {"value": "x"}))["error"]["code"] == E.BAD_REQUEST
            bad = await c.request("settings_set", {"key": YOUTUBE_PROFILE_SETTING, "value": 5})
            assert bad["error"]["code"] == E.BAD_REQUEST

    asyncio.run(go())


def test_without_adapter_ops_are_unsupported(short_root: Path) -> None:
    async def go() -> None:
        async with running(short_root) as (paths, _):
            c = await connect(paths)
            await c.request("hello", {"v": 1})
            for op in ("youtube_login", "chrome_profiles"):
                assert (await c.request(op))["error"]["code"] == E.UNSUPPORTED

    asyncio.run(go())


def test_ytdlp_gets_selected_profile(tmp_path: Path) -> None:
    root = make_root(tmp_path, {"Profile 3": ("Видео", None)})
    ops = cp.YoutubeChrome(root)
    try:
        assert ops.use_profile("Profile 3") == "Profile 3"
        run = Run(fail(BOT), ok('{"title": "Т"}'))
        assert fx.YtDlpMedia(run, checked).probe(YT, QuietCtx()).title == "Т"
        assert run.cmds[1][run.cmds[1].index("--cookies-from-browser") + 1] == "chrome:Profile 3"
        assert "chrome:Profile 3" in fx.fetch_command(YT, tmp_path, True)
        assert "chrome:Profile 3" in fx.probe_command(YT, True)
    finally:
        subtitles.set_profile("")  # соседние тесты ждут «YouTube»
    assert subtitles.cookies_args()[1] == "chrome:YouTube"
