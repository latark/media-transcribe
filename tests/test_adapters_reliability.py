"""Надёжность адаптеров (ревизия 10.12.2026): пределы времени внешних программ, «нет места» в выводе yt-dlp,
yt-dlp из окружения службы, откат транзакции при сбое COMMIT. Внешних программ и сети нет — подмены и SQLite в памяти.
"""

import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from media_transcribe.adapters import common, fetchers, ffmpeg, krisp_api, store, subtitles, ytdlp
from media_transcribe.adapters.errors import to_mt
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MediaError

# --- пределы времени ---


def _hang(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
    assert kw.get("timeout"), f"{cmd[0]} без предела времени"
    raise subprocess.TimeoutExpired(cmd, float(str(kw["timeout"])))


def test_keychain_hang_is_not_logged_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """`security` ждёт разблокировки Связки: через 30 с — понятная ошибка с кодом NOT_LOGGED_IN, а не вечный шаг."""
    seen: list[object] = []

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen.append(kw.get("timeout"))
        return _hang(cmd, **kw)

    monkeypatch.setattr(krisp_api.proc, "call", run)
    with pytest.raises(krisp_api.KrispError) as e:
        krisp_api._key()  # pyright: ignore[reportPrivateUsage]
    assert seen == [30]
    assert "Связка ключей" in str(e.value)
    assert to_mt(e.value).code == E.NOT_LOGGED_IN


def test_ffprobe_hang_has_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """ffprobe завис на файле: `duration` — None, `has_video` — False через 60 с, а не поток шага навсегда."""
    seen: list[object] = []

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen.append(kw.get("timeout"))
        return _hang(cmd, **kw)

    monkeypatch.setattr(ffmpeg.proc, "call", run)
    assert ffmpeg.duration(tmp_path / "a.mp3") is None
    assert ffmpeg.has_video(tmp_path / "a.mp4") is False
    assert seen == [60, 60]


# --- нет места на диске ---


@pytest.mark.parametrize(
    "text",
    [
        "ERROR: unable to write data: [Errno 28] No space left on device",
        "ERROR: Postprocessing: Conversion failed! … No space left on device",
    ],
)
def test_ytdlp_no_space_is_disk_full(text: str) -> None:
    """yt-dlp пишет «нет места» текстом: это `DISK_FULL` (пауза очереди), а не сеть или INTERNAL с повторами."""
    assert subtitles.failure(text, False).code == E.DISK_FULL
    assert subtitles.failure(text, True).code == E.DISK_FULL
    assert to_mt(MediaError(f"yt-dlp: {text}")).code == E.DISK_FULL


@pytest.mark.parametrize(
    "text",
    [
        "ERROR: [Instagram] DhLYNDoOpah: The webpage request was redirected to the login page. You have exceeded "
        "the rate-limit for accessing posts anonymously. Use --cookies-from-browser or --cookies.",
        "ERROR: [Instagram] X: This content is only available for registered users who follow this account",
        "ERROR: [instagram:story] X: You need to log in to access this content",
    ],
)
def test_instagram_login_wall_is_unavailable_not_retried(text: str) -> None:
    err = subtitles.failure(text, False)
    assert err.code == E.UNAVAILABLE
    assert subtitles.INSTAGRAM_NO_GUEST in str(err)


def test_other_ytdlp_failure_is_not_disk_full() -> None:
    assert subtitles.failure("ERROR: HTTP Error 503", False).code == E.NETWORK
    assert to_mt(MediaError("yt-dlp: обрыв")).code == E.NETWORK


# --- yt-dlp из окружения службы ---


def test_ytdlp_runs_as_module_of_service_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Все запуски yt-dlp — `<python службы> -m yt_dlp`, а не первый `yt-dlp` из PATH (под launchd он другой)."""
    prefix = [sys.executable, "-m", "yt_dlp"]
    assert list(common.YTDLP) == prefix
    url = "https://www.youtube.com/watch?v=abcdefghijk"
    cookies = tmp_path / "c.txt"
    built = [
        fetchers.probe_command(url, None),
        fetchers.fetch_command(url, tmp_path, cookies),
        subtitles.command(url, tmp_path, False, cookies),
    ]
    calls: list[list[str]] = []

    def run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(ytdlp.proc, "call", run)
    ytdlp.youtube_meta(url)
    with pytest.raises(MediaError):
        ytdlp.download_video(url, tmp_path / "dl", cookies)
    for cmd in [*built, *calls]:
        assert cmd[:3] == prefix, cmd
        assert "yt-dlp" not in cmd
    assert calls[1][3:5] == ["--cookies", str(cookies)]  # cookies — после запуска модуля, а не внутри него


# --- транзакция SQLite ---


@pytest.fixture
def deferred_fk_db() -> Iterator[sqlite3.Connection]:
    """Сбой COMMIT вживую: отложенный внешний ключ проверяется только при COMMIT, и SQLite оставляет транзакцию
    открытой — как при «database or disk is full» на COMMIT."""
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    db.execute(
        "CREATE TABLE child (id INTEGER PRIMARY KEY, p INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)"
    )
    yield db
    db.close()


def test_tx_commit_failure_rolls_back_and_raises(deferred_fk_db: sqlite3.Connection) -> None:
    db = deferred_fk_db
    with pytest.raises(sqlite3.IntegrityError), store._Tx(db):  # pyright: ignore[reportPrivateUsage]
        db.execute("INSERT INTO child (id, p) VALUES (1, 99)")
    assert not db.in_transaction  # иначе следующий BEGIN упал бы «within a transaction»
    assert db.execute("SELECT count(*) FROM child").fetchone()[0] == 0
    with store._Tx(db):  # pyright: ignore[reportPrivateUsage]
        db.execute("INSERT INTO parent (id) VALUES (1)")
    assert db.execute("SELECT count(*) FROM parent").fetchone()[0] == 1


def test_tx_error_inside_keeps_original_exception(deferred_fk_db: sqlite3.Connection) -> None:
    db = deferred_fk_db
    with pytest.raises(KeyError), store._Tx(db):  # pyright: ignore[reportPrivateUsage]
        db.execute("INSERT INTO parent (id) VALUES (5)")
        raise KeyError("исходная")
    assert not db.in_transaction
    assert db.execute("SELECT count(*) FROM parent").fetchone()[0] == 0


# --- скачивание вне шага: предел времени и понятная ошибка ---


def test_downloads_have_limit_and_report_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """yt-dlp вне шага (`corpus add`) шли без предела; теперь — 4 ч и `MediaError`, а не вечный процесс."""
    seen: list[object] = []

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen.append(kw.get("timeout"))
        return _hang(cmd, **kw)

    monkeypatch.setattr(ytdlp.proc, "call", run)
    with pytest.raises(MediaError, match="yt-dlp: не закончил за 4 ч"):
        ytdlp.download_video("https://www.youtube.com/watch?v=abcdefghijk", tmp_path / "dl")
    assert seen == [4 * 3600.0]
