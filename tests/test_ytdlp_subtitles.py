"""Субтитры через yt-dlp: команда, вход только по отказу, выбор дорожки. yt-dlp подменён синтетическим выводом."""

import contextlib
import json
import os
import subprocess
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from fakes import QuietCtx

from media_transcribe.adapters import proc
from media_transcribe.adapters import subtitles as ad
from media_transcribe.core.errors import (
    NETWORK,
    NOT_LOGGED_IN,
    SHAPE,
    UNAVAILABLE,
    MTError,
    RateLimited,
    StepInterrupted,
)

VTT = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nручной текст\n"
AUTO = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nавто текст\n"
BOT = "ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies"


class FakeYtDlp:
    """Подмена запуска: пишет файлы субтитров в папку из `-P` и отвечает JSON, как `--dump-json`."""

    def __init__(self, *replies: subprocess.CompletedProcess[str], info: dict[str, object] | None = None) -> None:
        self.replies = list(replies)
        self.info = info or {}
        self.calls: list[list[str]] = []
        self.files: dict[str, str] = {}

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if self.replies:
            return self.replies.pop(0)
        out = Path(cmd[cmd.index("-P") + 1])
        for name, text in self.files.items():
            (out / name).write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "[info] строка не JSON\n" + json.dumps(self.info), "")


def fail(stderr: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 1, "", stderr)


def info(manual: list[str], auto: list[str], duration: float = 12.0) -> dict[str, object]:
    return {
        "duration": duration,
        "subtitles": {k: [{"ext": "vtt"}] for k in manual},
        "automatic_captions": {k: [{"ext": "vtt"}] for k in auto},
    }


def spoken(data: dict[str, Any]) -> list[str]:
    return [str(w["w"]) for w in data["words"]]


class FakeCookies:
    """Источник cookies вместо моста: настоящий файл на время захода, счётчик обращений."""

    def __init__(self, tmp: Path, exc: Exception | None = None) -> None:
        self.tmp = tmp
        self.exc = exc
        self.asked = 0
        self.path = tmp / "cookies.txt"

    def __call__(self) -> contextlib.AbstractContextManager[Path]:
        self.asked += 1
        if self.exc is not None:
            raise self.exc
        return self._cm()

    @contextlib.contextmanager
    def _cm(self) -> Generator[Path]:
        self.path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        try:
            yield self.path
        finally:
            self.path.unlink(missing_ok=True)


def ask(f: FakeYtDlp, cookies: ad.CookieSource | None = None, *, auto: bool = False) -> dict[str, Any] | None:
    return ad.YtDlpSubtitles(f, cookies).subtitles("https://www.youtube.com/watch?v=abcdefghijk", auto, QuietCtx())


def test_manual_track_guest_run() -> None:
    f = FakeYtDlp(info=info(["ru", "en"], []))
    f.files = {"s.ru.vtt": VTT, "s.en.vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nenglish\n"}
    data = ask(f)
    assert data is not None
    assert data["engine"] == "subtitles"
    assert data["language"] == "ru"
    assert data["duration"] == 12.0
    assert spoken(data) == ["ручной", "текст"]
    assert len(f.calls) == 1
    cmd = f.calls[0]
    assert not any(a.startswith("--cookies") for a in cmd)  # гость
    assert "--write-auto-subs" not in cmd
    assert cmd[cmd.index("--sub-format") + 1] == "vtt/json3"
    assert cmd[cmd.index("--sub-langs") + 1] == "ru.*,en.*"
    assert "--no-simulate" in cmd
    assert cmd[cmd.index("--sleep-interval") + 1 :][:3] == ["5", "--max-sleep-interval", "10"]
    assert cmd[cmd.index("--sleep-requests") + 1] == "1"
    assert cmd[-2:] == ["--", "https://www.youtube.com/watch?v=abcdefghijk"]


def test_manual_beats_auto_when_both() -> None:
    f = FakeYtDlp(info=info(["ru"], ["ru-orig"]))
    f.files = {"s.ru.vtt": VTT, "s.ru-orig.vtt": AUTO}
    data = ask(f, auto=True)
    assert data is not None
    assert spoken(data)[0] == "ручной"
    assert "--write-auto-subs" in f.calls[0]


def test_auto_track_only_with_auto_flag() -> None:
    f = FakeYtDlp(info=info([], ["ru-orig"]))
    f.files = {"s.ru-orig.vtt": AUTO}
    assert ask(f, auto=False) is None
    data = ask(f, auto=True)
    assert data is not None
    assert data["language"] == "ru"


def test_no_subtitles_is_none() -> None:
    assert ask(FakeYtDlp(info=info([], []))) is None


def test_listed_but_file_missing_is_none() -> None:
    assert ask(FakeYtDlp(info=info(["ru"], []))) is None


def test_json3_file() -> None:
    f = FakeYtDlp(info=info(["en"], []))
    f.files = {
        "s.en.json3": json.dumps({"events": [{"tStartMs": 0, "dDurationMs": 1000, "segs": [{"utf8": "hello"}]}]})
    }
    data = ask(f)
    assert data is not None
    assert data["language"] == "en"


def test_no_json_in_output_is_shape() -> None:
    f = FakeYtDlp(subprocess.CompletedProcess([], 0, "[info] мусор\n", ""))
    with pytest.raises(MTError) as e:
        ask(f)
    assert e.value.code == SHAPE


# --- вход: только после отказа ---


def test_needs_login_markers() -> None:
    assert ad.needs_login(BOT)
    assert ad.needs_login("ERROR: [youtube] abc: Private video. Sign in if you've been granted access")
    assert ad.needs_login(
        "ERROR: [youtube] abc: This video is available to this channel's members only. Join this channel"
    )
    assert ad.needs_login("ERROR: Sign in to confirm your age")
    assert not ad.needs_login("ERROR: HTTP Error 429: Too Many Requests")
    assert not ad.needs_login("ERROR: [youtube] abc: Video unavailable")


def test_bot_check_tries_other_clients_then_cookies(tmp_path: Path) -> None:
    f = FakeYtDlp(fail(BOT), fail(BOT), info=info(["ru"], []))
    f.files = {"s.ru.vtt": VTT}
    cookies = FakeCookies(tmp_path)
    data = ask(f, cookies)
    assert data is not None
    assert len(f.calls) == 3 and cookies.asked == 1
    assert not any(a.startswith("--cookies") for a in f.calls[0])  # гость — без cookies
    assert "youtube:player_client=tv,ios_producer" in f.calls[1]
    assert not any(a.startswith("--cookies") for a in f.calls[1])
    second = f.calls[2]
    assert second[second.index("--cookies") + 1] == str(cookies.path)
    assert "--cookies-from-browser" not in second
    assert not cookies.path.exists()  # файл убран


def test_other_clients_pass_without_bridge(tmp_path: Path) -> None:
    f = FakeYtDlp(fail(BOT), info=info(["ru"], []))
    f.files = {"s.ru.vtt": VTT}
    cookies = FakeCookies(tmp_path)
    assert ask(f, cookies) is not None
    assert cookies.asked == 0 and len(f.calls) == 2


def test_pot_step_between_clients_and_cookies(tmp_path: Path) -> None:
    f = FakeYtDlp(fail(BOT), fail(BOT), info=info(["ru"], []))
    f.files = {"s.ru.vtt": VTT}
    cookies = FakeCookies(tmp_path)
    data = ad.YtDlpSubtitles(f, cookies, lambda: ["--plugin-dirs", "/p"]).subtitles(
        "https://www.youtube.com/watch?v=abcdefghijk", False, QuietCtx()
    )
    assert data is not None and cookies.asked == 0
    third = f.calls[2]
    assert third[third.index("--plugin-dirs") + 1] == "/p"
    assert "youtube:player_client=mweb,web;fetch_pot=always" in third


def test_bot_check_and_429_is_not_retried() -> None:
    """429 вместе с «не бот» — перерыв, а не новые заходы другими клиентами."""
    f = FakeYtDlp(fail(BOT + "\nERROR: HTTP Error 429: Too Many Requests"))
    with pytest.raises(MTError):
        ask(f)
    assert len(f.calls) == 1
    assert not ad.bot_check("ERROR: Sign in to confirm your age")
    assert ad.bot_check(BOT.replace("’", "'"))


def test_bot_check_then_429_never_uses_cookies(tmp_path: Path) -> None:
    """Гость — «не бот», другой клиент — 429: дальше ни PO-токена, ни cookies аккаунта, итог — перерыв."""
    rate = "ERROR: [youtube] abc: HTTP Error 429: Too Many Requests"
    f = FakeYtDlp(fail(BOT), fail(rate))
    cookies = FakeCookies(tmp_path)
    with pytest.raises(RateLimited):
        ad.YtDlpSubtitles(f, cookies, lambda: pytest.fail("PO-токен после 429")).subtitles(
            "https://www.youtube.com/watch?v=abcdefghijk", False, QuietCtx()
        )
    assert cookies.asked == 0 and len(f.calls) == 2


def test_guest_success_does_not_call_bridge(tmp_path: Path) -> None:
    f = FakeYtDlp(info=info(["ru"], []))
    f.files = {"s.ru.vtt": VTT}
    cookies = FakeCookies(tmp_path)
    assert ask(f, cookies) is not None
    assert cookies.asked == 0


def test_no_login_from_bridge_is_not_logged_in(tmp_path: Path) -> None:
    f = FakeYtDlp(fail(BOT), fail(BOT))
    cookies = FakeCookies(tmp_path, MTError(NOT_LOGGED_IN, "YouTube: нет входа — войдите в Chrome в профиле youtube"))
    with pytest.raises(MTError) as e:
        ask(f, cookies)
    assert e.value.code == NOT_LOGGED_IN and "профиле youtube" in e.value.message
    assert len(f.calls) == 2


def test_bridge_error_keeps_its_code(tmp_path: Path) -> None:
    f = FakeYtDlp(fail(BOT), fail(BOT))
    with pytest.raises(MTError) as e:
        ask(f, FakeCookies(tmp_path, MTError("PROFILE_NOT_RUNNING", "мост: профиль не запущен")))
    assert e.value.code == "PROFILE_NOT_RUNNING"


def test_bot_check_with_cookies_still_failing_is_not_logged_in(tmp_path: Path) -> None:
    f = FakeYtDlp(fail(BOT), fail(BOT), fail(BOT))
    with pytest.raises(MTError) as e:
        ask(f, FakeCookies(tmp_path))
    assert e.value.code == NOT_LOGGED_IN
    assert "профиле youtube" in e.value.message
    assert len(f.calls) == 3


def test_private_video_with_cookies_is_unavailable(tmp_path: Path) -> None:
    private = "ERROR: [youtube] abc: Private video. Sign in if you've been granted access to this video"
    f = FakeYtDlp(fail(private), fail("ERROR: [youtube] abc: Private video"))
    with pytest.raises(MTError) as e:
        ask(f, FakeCookies(tmp_path))
    assert e.value.code == UNAVAILABLE


def test_other_failure_does_not_touch_cookies() -> None:
    f = FakeYtDlp(fail("ERROR: unable to download video data: HTTP Error 429: Too Many Requests"))
    with pytest.raises(MTError) as e:
        ask(f)
    assert e.value.code == NETWORK
    assert len(f.calls) == 1
    assert not any(a.startswith("--cookies") for a in f.calls[0])


def test_unavailable_without_login() -> None:
    f = FakeYtDlp(fail("ERROR: [youtube] abc: Video unavailable. This video has been removed by the uploader"))
    with pytest.raises(MTError) as e:
        ask(f)
    assert e.value.code == UNAVAILABLE
    assert len(f.calls) == 1


def test_success_with_login_words_in_description_does_not_retry() -> None:
    # в описании ролика бывает «Join this channel» — это не отказ, захода с cookies быть не должно
    meta = info(["ru"], []) | {"description": "Join this channel to get access to perks. Private video? no"}
    f = FakeYtDlp(info=meta)
    f.files = {"s.ru.vtt": VTT}
    assert ask(f) is not None
    assert len(f.calls) == 1


def test_timeout_is_network() -> None:
    def slow(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, 1)

    with pytest.raises(MTError) as e:
        ad.YtDlpSubtitles(slow).subtitles("https://example.com/v", False, QuietCtx())
    assert e.value.code == NETWORK


# --- отмена: настоящий процесс в своей группе (adapters/proc.py) ---

# Поддельный модуль `yt_dlp` (служба зовёт `python -m yt_dlp`): ребёнок `sleep`, как ffmpeg слияния у yt-dlp.
SLOW_YTDLP = """import os, subprocess, time
child = subprocess.Popen(["sleep", "60"])
with open(os.environ["FAKE_CHILD"], "w") as f:
    f.write(str(child.pid))
time.sleep(60)
"""


class CancelWhenStarted(QuietCtx):
    """Отмена, как только поддельный yt-dlp запустил своего ребёнка (тот должен умереть вместе с группой)."""

    def __init__(self, marker: Path) -> None:
        super().__init__()
        self.marker = marker
        self.checks = 0

    def cancelled(self) -> bool:
        self.checks += 1
        return self.marker.is_file() and self.marker.read_text().strip() != ""


def _gone(pid: int, wait: float = 5.0) -> bool:
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_cancel_stops_ytdlp_group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = tmp_path / "pylib" / "yt_dlp"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(SLOW_YTDLP, encoding="utf-8")
    marker = tmp_path / "child.pid"
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "pylib"))
    monkeypatch.setenv("FAKE_CHILD", str(marker))
    monkeypatch.setattr(proc, "GRACE", 0.5)
    ctx = CancelWhenStarted(marker)
    started = time.monotonic()
    with pytest.raises(StepInterrupted) as e:  # не `MTError`: служба не пишет попытку за прерванный шаг
        ad.YtDlpSubtitles().subtitles("https://example.com/v", False, ctx)
    assert time.monotonic() - started < 10  # не ждал 60 с и не ждал предела 600 с
    assert "отменено" in str(e.value)
    assert _gone(int(marker.read_text()))  # ребёнок yt-dlp (как ffmpeg слияния) убит вместе с группой


def test_proc_timeout_and_output(tmp_path: Path) -> None:
    done = proc.run(["sh", "-c", "echo вывод; echo ошибка >&2; exit 3"], QuietCtx(), timeout=10)
    assert (done.returncode, done.stdout, done.stderr) == (3, "вывод\n", "ошибка\n")
    with pytest.raises(subprocess.TimeoutExpired):
        proc.run(["sleep", "30"], QuietCtx(), timeout=0.3)


def test_cookies_only_for_youtube_links(tmp_path: Path) -> None:
    """Не YouTube: отказ «нужен вход» не зовёт мост — cookies YouTube туда не идут."""
    calls: list[list[str]] = []

    def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "ERROR: Sign in to confirm you're not a bot")

    @contextlib.contextmanager
    def cookies() -> Generator[Path]:
        raise AssertionError("мост вызван для не-YouTube ссылки")
        yield tmp_path

    res, used = ad.fetch_with_login_fallback("https://vimeo.com/123", tmp_path, False, run, cookies)
    assert used is False and res.returncode == 1 and len(calls) == 1
