"""Составной `Fetcher` службы (adapters/fetchers.py): выбор по площадке, субтитры только у yt-dlp, коды ошибок.

Внешних программ нет: yt-dlp — подмена запуска, ffprobe — подмена проверки, tg-read — подмена загрузки.
"""

import contextlib
import subprocess
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from fakes import QuietCtx

from media_transcribe.adapters import fetchers as fx
from media_transcribe.adapters import ytdlp
from media_transcribe.adapters.ffmpeg import ProbeError
from media_transcribe.app.ports import JSON, Probe, StepContext
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MediaError, MTError, StepInterrupted

YT = "https://www.youtube.com/watch?v=AbCdEfGhI_-"
RUTUBE = "https://rutube.ru/video/0123456789abcdef0123456789abcdef/"
TG = "https://t.me/somechannel/42"
BOT = "ERROR: [youtube] x: Sign in to confirm you’re not a bot. Use --cookies"


@pytest.mark.parametrize(
    ("source", "want"),
    [
        (YT, fx.YTDLP),
        (RUTUBE, fx.YTDLP),
        ("https://vk.com/video-1_2", fx.YTDLP),
        ("https://school.getcourse.ru/lesson/1", fx.YTDLP),
        ("https://example.org/v", fx.YTDLP),  # extra_hosts владельца — тоже yt-dlp
        (TG, fx.TELEGRAM),
        ("https://telegram.me/somechannel/42", fx.TELEGRAM),
        ("/Users/x/Movies/rec.mp4", fx.FILE),
    ],
)
def test_route(source: str, want: str) -> None:
    assert fx.route(source) == want


class Spy:
    """Источник-подделка: запоминает, кого позвали."""

    def __init__(self, name: str, calls: list[str]) -> None:
        self.name = name
        self.calls = calls

    def probe(self, source: str, ctx: StepContext) -> Probe:
        self.calls.append(f"{self.name}.probe")
        return Probe(self.name, 1.0, True)

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path:
        self.calls.append(f"{self.name}.fetch")
        return dest_dir / "media.mp4"

    def subtitles(self, source: str, auto: bool, ctx: StepContext) -> JSON | None:
        self.calls.append(f"{self.name}.subtitles")
        return {"words": []}


def composite(calls: list[str]) -> fx.MediaFetcher:
    return fx.MediaFetcher(
        ytdlp=Spy("ytdlp", calls), telegram=Spy("tg", calls), local=Spy("file", calls), subs=Spy("subs", calls)
    )


@pytest.mark.parametrize(("source", "who"), [(YT, "ytdlp"), (TG, "tg"), ("/x/rec.mp3", "file")])
def test_composite_picks_by_route(source: str, who: str, tmp_path: Path) -> None:
    calls: list[str] = []
    f = composite(calls)
    assert f.probe(source, QuietCtx()).title == who
    f.fetch(source, tmp_path, QuietCtx())
    assert calls == [f"{who}.probe", f"{who}.fetch"]


def test_subtitles_only_for_ytdlp() -> None:
    calls: list[str] = []
    f = composite(calls)
    assert f.subtitles(YT, False, QuietCtx()) == {"words": []}
    assert f.subtitles(RUTUBE, True, QuietCtx()) == {"words": []}
    assert f.subtitles(TG, False, QuietCtx()) is None
    assert f.subtitles("/x/rec.mp3", False, QuietCtx()) is None
    assert calls == ["subs.subtitles", "subs.subtitles"]


def test_default_composite_has_real_sources(tmp_path: Path) -> None:
    f = fx.MediaFetcher.default(tmp_path)
    by = f._by_route  # pyright: ignore[reportPrivateUsage]
    assert isinstance(by[fx.YTDLP], fx.YtDlpMedia)
    assert isinstance(by[fx.TELEGRAM], fx.TelegramMedia)
    assert isinstance(by[fx.FILE], fx.LocalMedia)


class Raising(Spy):
    def __init__(self, exc: BaseException) -> None:
        super().__init__("x", [])
        self.exc = exc

    def probe(self, source: str, ctx: StepContext) -> Probe:
        raise self.exc


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (MediaError("tg-read (код 1): обрыв"), E.NETWORK),
        (MediaError("ERROR: Video unavailable"), E.UNAVAILABLE),
        (ProbeError("no_audio"), E.UNAVAILABLE),
        (OSError(28, "No space left on device"), E.DISK_FULL),
        (MTError(E.NOT_FOUND, "нет файла"), E.NOT_FOUND),
    ],
)
def test_composite_translates_errors(exc: BaseException, code: str) -> None:
    f = fx.MediaFetcher(ytdlp=Raising(exc), telegram=Raising(exc), local=Raising(exc), subs=Spy("s", []))
    for source in (YT, TG, "/x/a.mp3"):
        with pytest.raises(MTError) as e:
            f.probe(source, QuietCtx())
        assert e.value.code == code


# --- yt-dlp ---


class Run:
    def __init__(self, *replies: subprocess.CompletedProcess[str]) -> None:
        self.replies = list(replies)
        self.cmds: list[list[str]] = []

    def __call__(self, cmd: list[str], ctx: StepContext, timeout: float) -> subprocess.CompletedProcess[str]:
        self.cmds.append(cmd)
        reply = self.replies.pop(0)
        if "-P" in cmd and reply.returncode == 0:
            out = Path(cmd[cmd.index("-P") + 1])
            (out / "media.f137.mp4").write_bytes(b"x")  # обрывок слияния — не итог
            (out / "media.mp4").write_bytes(b"video")
        return reply


def ok(stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, stdout, "")


def fail(stderr: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 1, "", stderr)


def checked(path: Path) -> dict[str, Any]:
    return {"duration": 3.0, "video": True}


def test_ytdlp_probe_reads_info() -> None:
    run = Run(ok('[info] x\n{"title": "Ролик", "duration": 61.5, "vcodec": "none"}'))
    p = fx.YtDlpMedia(run, checked).probe(YT, QuietCtx())
    assert p == Probe("Ролик", 61.5, False)
    assert run.cmds[0][-2:] == ["--", YT] and "-J" in run.cmds[0]
    assert not any(a.startswith("--cookies") for a in run.cmds[0])


def test_ytdlp_probe_passes_language_as_is() -> None:
    """Язык ролика из `-J` — как есть (обрезку до двух букв делает core/language.py); пустой и не строка — None."""
    for raw, want in (('"en-US"', "en-US"), ('""', None), ("5", None), ("null", None)):
        run = Run(ok(f'{{"title": "T", "duration": 1, "language": {raw}}}'))
        assert fx.YtDlpMedia(run, checked).probe(YT, QuietCtx()).language == want


class Cookies:
    """Подмена источника cookies: путь к настоящему файлу на время захода, счётчик обращений."""

    def __init__(self, tmp: Path, exc: Exception | None = None) -> None:
        self.tmp = tmp
        self.exc = exc
        self.asked = 0
        self.path: Path | None = None

    def __call__(self) -> contextlib.AbstractContextManager[Path]:
        self.asked += 1
        if self.exc is not None:
            raise self.exc
        self.path = self.tmp / "c.txt"
        self.path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        return self._cm()

    @contextlib.contextmanager
    def _cm(self) -> Generator[Path]:
        assert self.path is not None
        try:
            yield self.path
        finally:
            self.path.unlink(missing_ok=True)


def test_ytdlp_youtube_login_retry_with_cookies(tmp_path: Path) -> None:
    run = Run(fail(BOT), ok('{"title": "Т"}'))
    cookies = Cookies(tmp_path)
    assert fx.YtDlpMedia(run, checked, cookies).probe(YT, QuietCtx()).title == "Т"
    assert not any(a.startswith("--cookies") for a in run.cmds[0])  # гость — без cookies и без моста
    assert cookies.asked == 1
    assert cookies.path is not None
    assert run.cmds[1][run.cmds[1].index("--cookies") + 1] == str(cookies.path)
    assert "--cookies-from-browser" not in run.cmds[1]
    assert not cookies.path.exists()  # файл убран после захода


def test_ytdlp_commands_use_cookies_file(tmp_path: Path) -> None:
    c = tmp_path / "c.txt"
    assert fx.fetch_command(YT, tmp_path, c)[-4:-1] == ["--cookies", str(c), "--"]
    assert fx.probe_command(YT, c)[-4:-1] == ["--cookies", str(c), "--"]
    assert not any(a.startswith("--cookies") for a in fx.fetch_command(YT, tmp_path, None))
    assert not any(a.startswith("--cookies") for a in fx.probe_command(YT, None))


def test_ytdlp_fetch_login_retry_with_cookies(tmp_path: Path) -> None:
    run = Run(fail(BOT), ok())
    (tmp_path / "x").mkdir()
    cookies = Cookies(tmp_path / "x")
    dest = tmp_path / "dl"
    dest.mkdir()
    assert fx.YtDlpMedia(run, checked, cookies).fetch(YT, dest, QuietCtx()).name == "media.mp4"
    assert "--cookies" not in run.cmds[0] and "--cookies" in run.cmds[1]
    assert cookies.asked == 1


def test_ytdlp_not_logged_in_stops_before_second_run(tmp_path: Path) -> None:
    """Мост: нет входа — NOT_LOGGED_IN с текстом для уведомления; yt-dlp второй раз не запускается."""
    run = Run(fail(BOT))
    cookies = Cookies(tmp_path, MTError(E.NOT_LOGGED_IN, "YouTube: нет входа — войдите в Chrome в профиле youtube"))
    with pytest.raises(MTError) as e:
        fx.YtDlpMedia(run, checked, cookies).probe(YT, QuietCtx())
    assert e.value.code == E.NOT_LOGGED_IN and "профиле youtube" in e.value.message
    assert len(run.cmds) == 1


def test_ytdlp_bridge_error_keeps_its_code(tmp_path: Path) -> None:
    run = Run(fail(BOT))
    cookies = Cookies(tmp_path, MTError(E.PROFILE_NOT_RUNNING, "мост: профиль не запущен"))
    with pytest.raises(MTError) as e:
        fx.YtDlpMedia(run, checked, cookies).probe(YT, QuietCtx())
    assert e.value.code == E.PROFILE_NOT_RUNNING


def test_ytdlp_guest_success_never_asks_cookies(tmp_path: Path) -> None:
    run = Run(ok('{"title": "Т"}'))
    cookies = Cookies(tmp_path)
    fx.YtDlpMedia(run, checked, cookies).probe(YT, QuietCtx())
    assert cookies.asked == 0


def test_ytdlp_without_cookie_source_stays_guest() -> None:
    run = Run(fail(BOT))
    with pytest.raises(MTError) as e:
        fx.YtDlpMedia(run, checked).probe(YT, QuietCtx())
    assert e.value.code == E.INTERNAL and len(run.cmds) == 1


def test_ytdlp_cookies_only_for_youtube() -> None:
    run = Run(fail(BOT))
    cookies = Cookies(Path("/nonexistent"))
    with pytest.raises(MTError):
        fx.YtDlpMedia(run, checked, cookies).probe(RUTUBE, QuietCtx())
    assert cookies.asked == 0
    assert len(run.cmds) == 1  # профиль YouTube для чужой площадки не открываем


@pytest.mark.parametrize(
    ("stderr", "code"),
    [
        ("ERROR: [youtube] x: Video unavailable", E.UNAVAILABLE),
        ("ERROR: HTTP Error 429: Too Many Requests", E.NETWORK),
        ("ERROR: что-то новое", E.INTERNAL),
    ],
)
def test_ytdlp_errors_have_codes(stderr: str, code: str) -> None:
    with pytest.raises(MTError) as e:
        fx.YtDlpMedia(Run(fail(stderr)), checked).probe(YT, QuietCtx())
    assert e.value.code == code


def test_ytdlp_cookies_did_not_help_is_not_logged_in(tmp_path: Path) -> None:
    with pytest.raises(MTError) as e:
        fx.YtDlpMedia(Run(fail(BOT), fail(BOT)), checked, Cookies(tmp_path)).probe(YT, QuietCtx())
    assert e.value.code == E.NOT_LOGGED_IN
    assert "профиле youtube" in e.value.message


def test_ytdlp_timeout_is_network() -> None:
    def slow(cmd: list[str], ctx: StepContext, timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, timeout)

    with pytest.raises(MTError) as e:
        fx.YtDlpMedia(slow, checked).probe(YT, QuietCtx())
    assert e.value.code == E.NETWORK


def test_ytdlp_fetch_returns_media_and_checks_it(tmp_path: Path) -> None:
    seen: list[Path] = []

    def check(p: Path) -> dict[str, Any]:
        seen.append(p)
        return {}

    run = Run(ok())
    got = fx.YtDlpMedia(run, check).fetch(YT, tmp_path, QuietCtx())
    assert got == tmp_path / "media.mp4" and seen == [got]
    cmd = run.cmds[0]
    assert cmd[cmd.index("-P") + 1] == str(tmp_path) and cmd[cmd.index("-o") + 1] == "media.%(ext)s"


def test_ytdlp_fetch_bad_media_is_unavailable(tmp_path: Path) -> None:
    def check(p: Path) -> dict[str, Any]:
        raise ProbeError("container")

    with pytest.raises(MTError) as e:
        fx.YtDlpMedia(Run(ok()), check).fetch(YT, tmp_path, QuietCtx())
    assert e.value.code == E.UNAVAILABLE


def test_has_video() -> None:
    assert fx.has_video({"vcodec": "avc1"}) is True
    assert fx.has_video({"vcodec": "none"}) is False
    assert fx.has_video({"formats": [{"vcodec": "none"}, {"vcodec": "none"}]}) is False
    assert fx.has_video({"formats": [{"vcodec": "none"}, {"vcodec": "vp9"}]}) is True
    assert fx.has_video({}) is True


# --- Telegram ---


def test_telegram_downloads_once_in_probe(tmp_path: Path) -> None:
    downloads: list[str] = []

    def download(url: str, work: Path, ctx: StepContext) -> tuple[Path, dict[str, Any]]:
        downloads.append(url)
        media = work / "files" / "video.MP4"
        media.parent.mkdir(parents=True)
        media.write_bytes(b"tg video")
        return media, {"title": "Пост канала"}

    tg = fx.TelegramMedia(tmp_path / "cache", download, lambda p: {"duration": 7.0, "video": True})
    assert tg.probe(TG, QuietCtx()) == Probe("Пост канала", 7.0, True)
    dest = tmp_path / "job"
    dest.mkdir()
    got = tg.fetch(TG, dest, QuietCtx())
    assert got == dest / "media.mp4" and got.read_bytes() == b"tg video"
    assert downloads == [TG]
    assert not any((tmp_path / "cache").iterdir())  # кэш поста убран
    # кэша нет (служба перезапущена с уборкой) — качает заново
    dest2 = tmp_path / "job2"
    dest2.mkdir()
    tg.fetch(TG, dest2, QuietCtx())
    assert downloads == [TG, TG]


def test_telegram_error_is_coded(tmp_path: Path) -> None:
    def download(url: str, work: Path, ctx: StepContext) -> tuple[Path, dict[str, Any]]:
        raise MediaError("tg-read ничего не скачал")

    f = fx.MediaFetcher.default(tmp_path)
    f._by_route[fx.TELEGRAM] = fx.TelegramMedia(tmp_path, download)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(MTError) as e:
        f.probe(TG, QuietCtx())
    assert e.value.code == E.NETWORK


def test_telegram_retry_reuses_finished_download(tmp_path: Path) -> None:
    """Пост скачан, а шаг сведений упал после (проверка медиа, остановка службы): повтор не качает заново."""
    downloads: list[str] = []
    fail = [True]

    def download(url: str, work: Path, ctx: StepContext) -> tuple[Path, dict[str, Any]]:
        downloads.append(url)
        (work / "video.mp4").write_bytes(b"tg video")
        return work / "video.mp4", {"title": "Пост"}

    def check(p: Path) -> dict[str, Any]:
        if fail.pop():
            raise OSError("ffprobe: обрыв")
        return {"duration": 7.0, "video": True}

    fail.insert(0, False)
    tg = fx.TelegramMedia(tmp_path / "cache", download, check)
    with pytest.raises(MTError):
        tg.probe(TG, QuietCtx())
    assert tg.probe(TG, QuietCtx()).duration == 7.0
    assert downloads == [TG]


def test_telegram_unfinished_download_is_redone(tmp_path: Path) -> None:
    """Прерванная загрузка (нет probe.json) не считается готовой: папка чистится, tg-read качает заново."""
    seen: list[list[str]] = []

    def download(url: str, work: Path, ctx: StepContext) -> tuple[Path, dict[str, Any]]:
        seen.append(sorted(x.name for x in work.iterdir()))
        (work / "v.mp4").write_bytes(b"full")
        return work / "v.mp4", {}

    tg = fx.TelegramMedia(tmp_path / "cache", download, lambda p: {"duration": 1.0})
    leftover = tg._dir(TG)  # pyright: ignore[reportPrivateUsage]
    leftover.mkdir(parents=True)
    (leftover / "half.mp4").write_bytes(b"half")
    tg.probe(TG, QuietCtx())
    assert seen == [[]]


def test_tg_download_runs_through_proc(tmp_path: Path) -> None:
    """tg-read идёт через запуск шага (proc.run: своя группа процессов, отмена) с той же командой, что у lib."""
    calls: list[tuple[list[str], float]] = []

    def run(cmd: list[str], ctx: StepContext, timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, timeout))
        (tmp_path / "w" / "clip.mp4").write_bytes(b"x")
        (tmp_path / "w" / "post.md").write_text("[2026-11-02 10:00] Канал (@c): Лекция о торгах\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    media, meta = fx.tg_download(TG, tmp_path / "w", QuietCtx(), run)
    assert media == tmp_path / "w" / "clip.mp4"
    assert meta == {"title": "Лекция о торгах", "recorded": "2026-11-02", "url": TG}
    cmd, timeout = calls[0]
    assert cmd[1:3] == ["download", TG] and cmd[-2:] == ["-o", str(tmp_path / "w" / "post.md")]
    assert timeout == fx.FETCH_TIMEOUT


def test_tg_download_errors(tmp_path: Path) -> None:
    def code1(cmd: list[str], ctx: StepContext, timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", "FloodWait")

    def slow(cmd: list[str], ctx: StepContext, timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, timeout)

    with pytest.raises(MediaError, match="tg-read \\(код 1\\): FloodWait"):
        fx.tg_download(TG, tmp_path / "a", QuietCtx(), code1)
    with pytest.raises(MTError) as e:
        fx.tg_download(TG, tmp_path / "b", QuietCtx(), slow)
    assert e.value.code == E.NETWORK and "tg-read: нет итога" in e.value.message


def test_tg_download_hears_cancel(tmp_path: Path) -> None:
    """Настоящий proc.run: долгая «tg-read» (sh со sleep) останавливается отменой задания."""
    script = tmp_path / "tg_read.sh"
    script.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    script.chmod(0o755)
    ctx = QuietCtx(cancelled=True)

    def run(cmd: list[str], c: StepContext, timeout: float) -> subprocess.CompletedProcess[str]:
        return fx.proc.run([str(script), *cmd[1:]], c, timeout=timeout)

    with pytest.raises(StepInterrupted) as e:  # не ошибка шага: служба не пишет попытку
        fx.tg_download(TG, tmp_path / "w", ctx, run)
    assert "прерван" in str(e.value)


# --- файл ---


def test_local_file(tmp_path: Path) -> None:
    src = tmp_path / "Запись.M4A"
    src.write_bytes(b"audio")
    local = fx.LocalMedia(lambda p: {"duration": 5.0, "video": False})
    assert local.probe(str(src), QuietCtx()) == Probe("Запись", 5.0, False)
    dest = tmp_path / "job"
    dest.mkdir()
    got = local.fetch(str(src), dest, QuietCtx())
    assert got == dest / "media.m4a" and got.read_bytes() == b"audio"
    got.unlink()  # уборка службы не трогает исходник
    assert src.read_bytes() == b"audio"


def test_local_file_without_suffix_gets_one(tmp_path: Path) -> None:
    src = tmp_path / "rec"
    src.write_bytes(b"audio")
    dest = tmp_path / "job"
    dest.mkdir()
    assert fx.LocalMedia(checked).fetch(str(src), dest, QuietCtx()).name == "media.bin"


def test_local_file_missing_is_not_found(tmp_path: Path) -> None:
    with pytest.raises(MTError) as e:
        fx.LocalMedia(checked).probe(str(tmp_path / "нет.mp3"), QuietCtx())
    assert e.value.code == E.NOT_FOUND


def test_ytdlp_probe_reads_upload_date_and_channel() -> None:
    info = '{"title": "Р", "duration": 1, "upload_date": "20250314", "channel": "Канал", "uploader": "Автор"}'
    p = fx.YtDlpMedia(Run(ok(info)), checked).probe(YT, QuietCtx())
    assert (p.upload_date, p.channel) == ("2025-03-14", "Канал")
    # канала нет — автор; дата не того вида — None, без отдельных запросов
    info = '{"title": "Р", "duration": 1, "upload_date": "2025", "uploader": "Автор"}'
    p = fx.YtDlpMedia(Run(ok(info)), checked).probe(YT, QuietCtx())
    assert (p.upload_date, p.channel) == (None, "Автор")


def test_telegram_probe_gives_post_date_from_cache(tmp_path: Path) -> None:
    def download(url: str, work: Path, ctx: StepContext) -> tuple[Path, dict[str, Any]]:
        media = work / "video.mp4"
        media.write_bytes(b"tg video")
        return media, {"title": "Пост", "recorded": "2025-01-02"}

    tg = fx.TelegramMedia(tmp_path / "cache", download, lambda p: {"duration": 7.0, "video": True})
    assert tg.probe(TG, QuietCtx()).upload_date == "2025-01-02"
    assert tg.probe(TG, QuietCtx()).upload_date == "2025-01-02"  # из кэша probe.json


def _format_of(cmd: list[str]) -> str:
    return cmd[cmd.index("-f") + 1]


def test_video_format_is_720p_at_most() -> None:
    assert "height<=1080" not in ytdlp.VIDEO_FORMAT
    assert ytdlp.VIDEO_FORMAT.count("height<=720") == 2  # и раздельные потоки, и готовый mp4
    assert _format_of(fx.fetch_command(YT, Path("d"), None)) == ytdlp.VIDEO_FORMAT


@pytest.mark.parametrize(
    ("frames", "keep_media", "audio"),
    [("none", False, True), ("none", True, False), ("slides", False, False), ("screen", True, False)],
)
def test_audio_only_when_no_frames_and_no_keep_media(
    frames: str, keep_media: bool, audio: bool, tmp_path: Path
) -> None:
    assert fx.audio_only(frames, keep_media) is audio
    run = Run(ok())
    fx.YtDlpMedia(run, checked).fetch(YT, tmp_path, QuietCtx(), frames, keep_media)
    assert _format_of(run.cmds[0]) == (ytdlp.AUDIO_FORMAT if audio else ytdlp.VIDEO_FORMAT)
    assert ytdlp.AUDIO_FORMAT == "ba[ext=m4a]/ba"


def test_composite_fetch_passes_frames_and_keep_media(tmp_path: Path) -> None:
    got: list[tuple[str, bool]] = []

    class Rec(Spy):
        def fetch(
            self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
        ) -> Path:
            got.append((frames, keep_media))
            return super().fetch(source, dest_dir, ctx, frames, keep_media)

    calls: list[str] = []
    f = fx.MediaFetcher(
        ytdlp=Rec("ytdlp", calls), telegram=Spy("tg", calls), local=Spy("file", calls), subs=Spy("s", calls)
    )
    f.fetch(YT, tmp_path, QuietCtx(), "none", False)
    assert got == [("none", False)]
