"""Настройки службы без SQLite: `settings_get` / `settings_set` и `media-transcribe settings`."""

import asyncio
import json
from pathlib import Path

import pytest
from test_cli import Background
from test_socket import connect, running

from media_transcribe.cli import EXIT_ERROR, format_settings, main
from media_transcribe.core import errors as E
from media_transcribe.core import jobkey, krisp_space

DEFAULT = krisp_space.CORE_LIMIT_BYTES


def test_get_defaults_and_roundtrip(home: Path) -> None:
    async def go() -> None:
        async with running(home) as (paths, service):
            c = await connect(paths)
            await c.request("hello", {"v": 1})
            got = (await c.request("settings_get", {}))["result"]
            assert got == {
                "extra_hosts": [],
                "krisp_limit_bytes": DEFAULT,
                "krisp_limit_default_bytes": DEFAULT,
                "engine": "auto",
                "krisp_failure": "local",
                "local_model": "auto",
                "hotwords": [],
                "krisp_vocabulary": "off",
                "update_check": True,
                "local_hint": "в этой службе нет расшифровки на Mac",
                "known_sites": [
                    {"site": site, "title": jobkey.SITE_TITLES[site], "domains": list(domains)}
                    for site, domains in jobkey.SITES.items()
                ],
            }
            assert [s["site"] for s in got["known_sites"]] == [
                "youtube",
                "rutube",
                "vk",
                "getcourse",
                "instagram",
                "tiktok",
            ]
            assert got["known_sites"][0] == {
                "site": "youtube",
                "title": "YouTube",
                "domains": ["youtube.com", "youtu.be", "youtube-nocookie.com"],
            }
            hosts = [" Example.ORG ", "a.example.com", "example.org", ""]
            assert (await c.request("settings_set", {"key": "extra_hosts", "value": hosts}))["ok"]
            assert service.store.setting("extra_hosts") == ["example.org", "a.example.com"]
            assert (await c.request("settings_set", {"key": "krisp_limit_bytes", "value": 5_000_000_000}))["ok"]
            got = (await c.request("settings_get", {}))["result"]
            assert got["extra_hosts"] == ["example.org", "a.example.com"]
            assert got["krisp_limit_bytes"] == 5_000_000_000
            # null — вернуть умолчание
            assert (await c.request("settings_set", {"key": "krisp_limit_bytes", "value": None}))["ok"]
            assert (await c.request("settings_set", {"key": "extra_hosts", "value": None}))["ok"]
            got = (await c.request("settings_get", {}))["result"]
            assert got["krisp_limit_bytes"] == DEFAULT
            assert got["extra_hosts"] == []

    asyncio.run(go())


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("extra_hosts", "example.org"),  # не список
        ("extra_hosts", [5]),
        ("extra_hosts", ["https://example.org/x"]),  # не домен
        ("extra_hosts", ["with space.org"]),
        ("extra_hosts", ["localhost"]),  # без точки — не домен
        ("krisp_limit_bytes", "1"),
        ("krisp_limit_bytes", 0),
        ("krisp_limit_bytes", -5),
        ("krisp_limit_bytes", True),
        ("krisp_limit_bytes", 1.5),
        ("youtube_chrome_profile", "Default"),  # настройка убрана: профиль выбирает мост (ADR 0006)
        ("youtube_chrome_profile", None),
        ("nope", "x"),
        ("engine", "whisper"),
        ("engine", 1),
        ("krisp_failure", "skip"),
        ("local_model", "large-v3"),
    ],
)
def test_set_rejects_bad_values(home: Path, key: str, value: object) -> None:
    async def go() -> None:
        async with running(home) as (paths, service):
            c = await connect(paths)
            await c.request("hello", {"v": 1})
            before = service.settings_get()
            res = await c.request("settings_set", {"key": key, "value": value})
            assert res["error"]["code"] == E.BAD_REQUEST
            assert service.settings_get() == before  # ничего не записано

    asyncio.run(go())


def test_extra_host_allows_link_and_limit_applies(home: Path) -> None:
    async def go() -> None:
        async with running(home) as (paths, service):
            c = await connect(paths)
            await c.request("hello", {"v": 1})
            denied = await c.request("add", {"target": "https://cdn.example.org/v/1"})
            assert denied["error"]["code"] == E.NOT_ALLOWED
            await c.request("settings_set", {"key": "extra_hosts", "value": ["example.org"]})
            allowed = await c.request("add", {"target": "https://cdn.example.org/v/1"})
            assert allowed["ok"]
            await c.request("settings_set", {"key": "krisp_limit_bytes", "value": 4242})
            assert service.settings_get()["krisp_limit_bytes"] == 4242

    asyncio.run(go())


def test_cli_settings(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home):
        assert main(["settings"]) == 0
        out = capsys.readouterr().out
        assert "extra_hosts\t— " in out
        assert "(по умолчанию)" in out
        assert main(["settings", "extra_hosts", "Example.org, example.com"]) == 0
        assert "extra_hosts\texample.org, example.com" in capsys.readouterr().out
        assert main(["settings", "krisp_limit_bytes", "5000000000"]) == 0
        out = capsys.readouterr().out
        assert "krisp_limit_bytes\t5000000000\n" in out
        assert main(["settings", "krisp_limit_bytes", ""]) == 0  # пусто — умолчание
        assert f"krisp_limit_bytes\t{DEFAULT} (по умолчанию)" in capsys.readouterr().out
        assert main(["settings", "extra_hosts", ""]) == 0
        assert "extra_hosts\t— " in capsys.readouterr().out
        assert main(["settings", "hotwords", " Kubernetes, Claude  Code ,kubernetes,"]) == 0
        assert "hotwords\tKubernetes, Claude Code\n" in capsys.readouterr().out
        assert main(["settings", "hotwords", ""]) == 0  # пусто — убрать
        assert "hotwords\t—" in capsys.readouterr().out
        assert main(["settings", "hotwords", "x" * 65]) == EXIT_ERROR
        assert "64" in capsys.readouterr().err


def test_cli_settings_errors(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home):
        assert main(["settings", "krisp_limit_bytes", "много"]) == EXIT_ERROR
        assert "BAD_REQUEST" in capsys.readouterr().err
        assert main(["settings", "extra_hosts", "https://x.org/a"]) == EXIT_ERROR
        assert "не домен" in capsys.readouterr().err
        assert main(["settings", "extra_hosts"]) == EXIT_ERROR  # значение не дали
        assert "нужно значение" in capsys.readouterr().err
        assert main(["settings", "other", "1"]) == EXIT_ERROR
        assert "BAD_REQUEST" in capsys.readouterr().err


def test_limit_change_pushes_queue_update(home: Path) -> None:
    async def go() -> None:
        async with running(home) as (paths, _):
            watcher = await connect(paths)
            await watcher.request("hello", {"v": 1})
            await watcher.request("subscribe")
            other = await connect(paths)
            await other.request("hello", {"v": 1})
            await other.request("settings_set", {"key": "krisp_limit_bytes", "value": 4242})
            while True:
                ev = await watcher.read()
                if ev.get("event") == "queue.updated":
                    return

    asyncio.run(go())


def test_cli_zero_limit_means_default(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home):
        assert main(["settings", "krisp_limit_bytes", "5000000000"]) == 0
        assert main(["settings", "krisp_limit_bytes", "0"]) == 0
        assert f"krisp_limit_bytes\t{DEFAULT} (по умолчанию)" in capsys.readouterr().out


def test_site_titles_match_sites() -> None:
    """У каждой площадки белого списка есть человеческое название, лишних названий нет."""
    assert list(jobkey.SITE_TITLES) == list(jobkey.SITES)


def test_format_settings_lists_known_sites() -> None:

    res: dict[str, object] = {
        "extra_hosts": ["example.org"],
        "krisp_limit_bytes": DEFAULT,
        "krisp_limit_default_bytes": DEFAULT,
        "known_sites": [
            {"site": "youtube", "title": "YouTube", "domains": ["youtube.com", "youtu.be"]},
            {"site": "rutube", "title": "Rutube", "domains": ["rutube.ru"]},
        ],
    }
    lines = format_settings(res).splitlines()  # type: ignore[arg-type]
    assert lines[0] == "известные площадки\tYouTube (youtube.com, youtu.be); Rutube (rutube.ru)"
    assert lines[1] == "extra_hosts\texample.org"
    del res["known_sites"]  # старая служба: строки нет
    assert format_settings(res).splitlines()[0].startswith("extra_hosts\t")  # type: ignore[arg-type]


def test_cli_engine_settings(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home):
        assert main(["settings"]) == 0
        out = capsys.readouterr().out
        assert "engine\tauto (по умолчанию)" in out
        assert "krisp_failure\tlocal (по умолчанию)" in out
        assert "local_model\tauto (по умолчанию)" in out
        assert "расшифровка на Mac\tв этой службе нет расшифровки на Mac" in out
        assert main(["settings", "engine", "local"]) == 0
        assert "engine\tlocal\n" in capsys.readouterr().out
        assert main(["settings", "krisp_failure", "pause"]) == 0
        assert "krisp_failure\tpause\n" in capsys.readouterr().out
        assert main(["settings", "engine", ""]) == 0
        assert "engine\tauto (по умолчанию)" in capsys.readouterr().out
        assert main(["settings", "local_model", "whisper"]) == EXIT_ERROR
        assert "local_model — одно из: auto, parakeet, tinyasr, gigaam" in capsys.readouterr().err
        assert main(["settings", "--json"]) == 0
        got = json.loads(capsys.readouterr().out)
        assert (got["contract"], got["settings"]["engine"]) == ("1.10", "auto")
