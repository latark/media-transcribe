"""Порт `Fetcher` службы: кто ведёт источник — yt-dlp или локальный файл (docs/architecture.md, «Связь»).

Выбор по источнику задания (`route`): путь (не ссылка) — локальный файл;
любая другая разрешённая ссылка (YouTube, Rutube, VK, GetCourse, `extra_hosts`) — yt-dlp. Готовые субтитры
ищутся только у ссылок yt-dlp: у файла их нет (`subtitles` → None, дальше Krisp).

Сайты-скачиватели (`adapters/sites.py`, демон CDP) служба не зовёт никогда: это ручной запасной путь владельца
(`media_transcribe.lib.download_via_site`), а не автоматический.

- yt-dlp: сведения — `-J --skip-download`, скачивание — mp4 до 720p (`ytdlp.VIDEO_FORMAT`) в `media.<ext>`; кадры
  не нужны и исходник не хранится (`audio_only`) — только звук (`ytdlp.AUDIO_FORMAT`),
  паузы между запросами (`subtitles.SLEEP`). Гостем; отказ «нужен вход» у YouTube — один повтор с cookies из
  моста (`--cookies <временный файл>`, как субтитры; ADR 0006). Программа идёт через `proc.run`: отмена задания
  её останавливает.
- Файл: жёсткая ссылка (тот же диск) или копия в папку задания; ключ дубля по sha256 считает служба при `add`.
- Скачанное проходит проверку медиа (`ffmpeg.probe`: размер, контейнер, звук, длительность) — иначе
  `UNAVAILABLE`.

Ошибки — `MTError` с кодом протокола: yt-dlp — по его выводу (`subtitles.failure`), остальное — через
`errors.translated()` (`MediaError` → `NETWORK`/`UNAVAILABLE`/`NOT_LOGGED_IN`, `ProbeError` → `UNAVAILABLE`,
нет места на диске → `DISK_FULL`).
"""

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, cast

from ..app.ports import JSON, Probe, StepContext
from ..core import errors as E
from ..core import jobkey
from ..core.errors import MTError
from . import ffmpeg, proc, subtitles, ytdlp
from .common import cookies_args, ytdlp_command
from .errors import translated

YTDLP, FILE = "yt-dlp", "file"
PROBE_TIMEOUT = 300.0
FETCH_TIMEOUT = 6 * 3600.0
_LEFTOVERS = (".part", ".ytdl", ".json", ".temp")
NO_SUBTITLES = frozenset({"instagram", "tiktok"})
DESCRIPTION_MAX = 5000
_PLACEHOLDER_TITLE = re.compile(r"^(video|reel|post) by \S+$", re.IGNORECASE)
_HASHTAGS_TAIL = re.compile(r"(\s+#\S+)+\s*$")

type Run = Callable[[list[str], StepContext, float], subprocess.CompletedProcess[str]]
type Check = Callable[[Path], dict[str, Any]]


def route(source: str) -> str:
    """Кто ведёт источник: `file` (путь) или `yt-dlp` (любая ссылка)."""
    return YTDLP if jobkey.is_url(source) else FILE


def _run_default(cmd: list[str], ctx: StepContext, timeout: float) -> subprocess.CompletedProcess[str]:
    return proc.run(cmd, ctx, timeout=timeout)


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _ymd(value: object) -> str | None:
    """Дата выкладки yt-dlp `ГГГГММДД` → `ГГГГ-ММ-ДД`; другого вида — None."""
    if isinstance(value, str) and len(value) == 8 and value.isdigit():
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return None


def title_of(info: dict[str, Any], source: str) -> str:
    """Название записи. У Instagram yt-dlp даёт заглушку «Video by <автор>»: тогда — первая строка подписи без
    хештегов в конце (до 100 знаков); подписи нет — заглушка как есть."""
    title = _text(info.get("title")) or source
    desc = _text(info.get("description"))
    if desc and _PLACEHOLDER_TITLE.match(title.strip()):
        first = next((ln.strip() for ln in desc.splitlines() if ln.strip()), "")
        first = _HASHTAGS_TAIL.sub("", first).strip()
        if first and not first.startswith("#"):
            return first[:100].rstrip()
    return title


def has_video(info: dict[str, Any]) -> bool:
    """Есть ли картинка по описанию yt-dlp: `vcodec` выбранного формата, иначе — у любого формата; неизвестно —
    да (кадры сами проверят дорожку)."""
    v = info.get("vcodec")
    if isinstance(v, str):
        return v != "none"
    formats = info.get("formats")
    if isinstance(formats, list):
        codecs = [cast(dict[str, Any], f).get("vcodec") for f in cast(list[object], formats) if isinstance(f, dict)]
        known = [c for c in codecs if isinstance(c, str)]
        if known:
            return any(c != "none" for c in known)
    return True


class Source(Protocol):
    def probe(self, source: str, ctx: StepContext) -> Probe: ...

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path: ...


class SubtitleSource(Protocol):
    def subtitles(self, source: str, auto: bool, ctx: StepContext) -> JSON | None: ...


# --- yt-dlp ---


def probe_command(url: str, cookies: Path | None) -> list[str]:
    cmd = ytdlp_command("--no-warnings", "--skip-download", "-J")
    return [*cmd, *subtitles.SLEEP, *(cookies_args(cookies) if cookies else []), "--", url]


def audio_only(frames: str, keep_media: bool) -> bool:
    """Видео не нужно: кадров не будет и исходный файл в результат не кладётся — хватит звука."""
    return frames == "none" and not keep_media


def fetch_command(url: str, dest_dir: Path, cookies: Path | None, *, audio: bool = False) -> list[str]:
    cmd = ytdlp_command("--no-progress", "--no-warnings")
    cmd += ["-f", ytdlp.AUDIO_FORMAT if audio else ytdlp.VIDEO_FORMAT, "--merge-output-format", "mp4", *subtitles.SLEEP]
    cmd += ["-P", str(dest_dir), "-o", "media.%(ext)s"]
    return [*cmd, *(cookies_args(cookies) if cookies else []), "--", url]


class YtDlpMedia:
    """Сведения и скачивание ссылок, которые ведёт yt-dlp."""

    def __init__(
        self, run: Run = _run_default, check: Check = ffmpeg.probe, cookies: subtitles.CookieSource | None = None
    ) -> None:
        self._run = run
        self._check = check
        self._cookies = cookies

    def _call(
        self, url: str, build: Callable[[Path | None], list[str]], ctx: StepContext, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        """Гостем; YouTube ответил «нужен вход» — один повтор с cookies из моста. Ошибка — `MTError`."""
        cookies = False
        try:
            done = self._run(build(None), ctx, timeout)
            if (
                done.returncode != 0
                and self._cookies is not None
                and jobkey.site_of(url) == "youtube"
                and subtitles.needs_login(done.stderr + done.stdout)
            ):
                cookies = True
                with self._cookies() as path:  # файл живёт только на время захода; ошибки моста — со своими кодами
                    done = self._run(build(path), ctx, timeout)
        except subprocess.TimeoutExpired:
            raise MTError(E.NETWORK, f"yt-dlp: нет итога за {timeout / 60:g} мин") from None
        if done.returncode != 0:
            raise subtitles.failure(done.stderr + done.stdout, cookies)
        return done

    def probe(self, source: str, ctx: StepContext) -> Probe:
        ctx.progress(None, "Сведения о записи")
        info = subtitles.parse_info(self._call(source, lambda c: probe_command(source, c), ctx, PROBE_TIMEOUT).stdout)
        language = info.get("language")  # язык ролика по площадке (`en`, `en-US`…); обрезает core/language.py
        desc = _text(info.get("description"))
        return Probe(
            title=title_of(info, source),
            duration=_number(info.get("duration")),
            has_video=has_video(info),
            language=language if isinstance(language, str) and language else None,
            upload_date=_ymd(info.get("upload_date")),
            channel=_text(info.get("channel")) or _text(info.get("uploader")),
            description=desc[:DESCRIPTION_MAX] if desc else None,
        )

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path:
        ctx.progress(None, "Скачиваю")
        audio = audio_only(frames, keep_media)
        self._call(source, lambda c: fetch_command(source, dest_dir, c, audio=audio), ctx, FETCH_TIMEOUT)
        got = [
            p
            for p in dest_dir.glob("media.*")
            if p.is_file() and not p.name.endswith(_LEFTOVERS) and ".f" not in p.stem
        ]
        if not got:
            raise MTError(E.INTERNAL, "yt-dlp закончил без ошибки, но файла media.* нет")
        media = max(got, key=lambda p: p.stat().st_size)
        with translated():
            self._check(media)
        return media


# --- локальный файл ---


class LocalMedia:
    """Файл с диска владельца: проверка ffprobe, затем жёсткая ссылка или копия в папку задания."""

    def __init__(self, check: Check = ffmpeg.probe) -> None:
        self._check = check

    @staticmethod
    def _need(source: str) -> Path:
        path = Path(source)
        if not path.is_file():
            raise MTError(E.NOT_FOUND, f"нет файла {path}")
        return path

    def probe(self, source: str, ctx: StepContext) -> Probe:
        path = self._need(source)
        with translated():
            info = self._check(path)
        return Probe(title=path.stem, duration=_number(info.get("duration")), has_video=bool(info.get("video")))

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path:
        path = self._need(source)
        target = dest_dir / f"media{path.suffix.lower() or '.bin'}"
        ctx.progress(None, "Копирую файл")
        with translated():
            try:
                os.link(path, target)  # тот же диск: мгновенно и без второй копии
            except OSError:
                shutil.copy2(path, target)
        return target


# --- составной порт ---


class MediaFetcher:
    """Порт `Fetcher`: источник → yt-dlp или файл (`route`); субтитры — только у ссылок yt-dlp."""

    def __init__(self, *, ytdlp: Source, local: Source, subs: SubtitleSource) -> None:
        self._by_route: dict[str, Source] = {YTDLP: ytdlp, FILE: local}
        self._subs = subs

    @classmethod
    def default(cls, cookies: subtitles.CookieSource | None = None) -> MediaFetcher:
        """Настоящие программы: yt-dlp, ffprobe. Ничего не запускает, пока нет шага. `cookies` — файл
        cookies YouTube из моста (`YoutubeCookies.file`); без него yt-dlp ходит только гостем."""
        return cls(
            ytdlp=YtDlpMedia(cookies=cookies),
            local=LocalMedia(),
            subs=subtitles.YtDlpSubtitles(cookies=cookies),
        )

    def probe(self, source: str, ctx: StepContext) -> Probe:
        with translated():
            return self._by_route[route(source)].probe(source, ctx)

    def subtitles(self, source: str, auto: bool, ctx: StepContext) -> JSON | None:
        # У Instagram субтитров нет, у TikTok — автоматические самой площадки без спикеров: сразу Krisp.
        if route(source) != YTDLP or jobkey.site_of(source) in NO_SUBTITLES:
            return None
        with translated():
            return self._subs.subtitles(source, auto, ctx)

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path:
        with translated():
            return self._by_route[route(source)].fetch(source, dest_dir, ctx, frames, keep_media)
