"""Порт `Fetcher` службы: кто ведёт источник — yt-dlp, Telegram или локальный файл (docs/architecture.md, «Связь»).

Выбор по источнику задания (`route`): путь (не ссылка) — локальный файл; ссылка Telegram (`t.me`) — tg-read;
любая другая разрешённая ссылка (YouTube, Rutube, VK, GetCourse, `extra_hosts`) — yt-dlp. Готовые субтитры
ищутся только у ссылок yt-dlp: у файла и поста Telegram их нет (`subtitles` → None, дальше Krisp).

Сайты-скачиватели (`adapters/sites.py`, демон CDP) служба не зовёт никогда: это ручной запасной путь владельца
(`media_transcribe.lib.download_via_site`), а не автоматический.

- yt-dlp: сведения — `-J --skip-download`, скачивание — mp4 до 720p (`ytdlp.VIDEO_FORMAT`) в `media.<ext>`; кадры
  не нужны и исходник не хранится (`audio_only`) — только звук (`ytdlp.AUDIO_FORMAT`),
  паузы между запросами (`subtitles.SLEEP`). Гостем; отказ «нужен вход» у YouTube — один повтор с cookies из
  моста (`--cookies <временный файл>`, как субтитры; ADR 0006). Программа идёт через `proc.run`: отмена задания
  её останавливает.
- Telegram: tg-read качает вложение поста ещё на шаге сведений (название и длительность иначе не узнать) в
  кэш службы `<MT_HOME>/cache/telegram/<хеш ссылки>/`; шаг скачивания переносит файл оттуда. Готовый кэш
  (`probe.json` пишется после удачной загрузки) повтор шага берёт без новой загрузки; недокачанное — удаляет и
  качает заново, как и при пустом кэше. tg-read идёт через `proc.run`: пауза и отмена задания его останавливают,
  предел — `FETCH_TIMEOUT`.
- Файл: жёсткая ссылка (тот же диск) или копия в папку задания; ключ дубля по sha256 считает служба при `add`.
- Скачанное проходит проверку медиа (`ffmpeg.probe`: размер, контейнер, звук, длительность) — иначе
  `UNAVAILABLE`.

Ошибки — `MTError` с кодом протокола: yt-dlp — по его выводу (`subtitles.failure`), остальное — через
`errors.translated()` (`MediaError` → `NETWORK`/`UNAVAILABLE`/`NOT_LOGGED_IN`, `ProbeError` → `UNAVAILABLE`,
нет места на диске → `DISK_FULL`).
"""

import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, cast

from ..app.ports import JSON, Probe, StepContext
from ..core import errors as E
from ..core import jobkey
from ..core.errors import MTError
from . import ffmpeg, proc, subtitles, telegram, ytdlp
from .common import YTDLP as YTDLP_CMD
from .errors import translated

YTDLP, TELEGRAM, FILE = "yt-dlp", "telegram", "file"
PROBE_TIMEOUT = 300.0
FETCH_TIMEOUT = 6 * 3600.0
_LEFTOVERS = (".part", ".ytdl", ".json", ".temp")

type Run = Callable[[list[str], StepContext, float], subprocess.CompletedProcess[str]]
type Check = Callable[[Path], dict[str, Any]]
type TgDownload = Callable[[str, Path, StepContext], tuple[Path, dict[str, Any]]]


def route(source: str) -> str:
    """Кто ведёт источник: `file` (путь), `telegram` (ссылка t.me) или `yt-dlp` (прочие ссылки)."""
    if not jobkey.is_url(source):
        return FILE
    return TELEGRAM if jobkey.site_of(source) == "telegram" else YTDLP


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
    cmd = [*YTDLP_CMD, "--ignore-config", "--no-cache-dir", "--no-playlist", "--no-warnings", "--skip-download", "-J"]
    return [*cmd, *subtitles.SLEEP, *(subtitles.cookies_args(cookies) if cookies else []), "--", url]


def audio_only(frames: str, keep_media: bool) -> bool:
    """Видео не нужно: кадров не будет и исходный файл в результат не кладётся — хватит звука."""
    return frames == "none" and not keep_media


def fetch_command(url: str, dest_dir: Path, cookies: Path | None, *, audio: bool = False) -> list[str]:
    cmd = [*YTDLP_CMD, "--ignore-config", "--no-cache-dir", "--no-playlist", "--no-progress", "--no-warnings"]
    cmd += ["-f", ytdlp.AUDIO_FORMAT if audio else ytdlp.VIDEO_FORMAT, "--merge-output-format", "mp4", *subtitles.SLEEP]
    cmd += ["-P", str(dest_dir), "-o", "media.%(ext)s"]
    return [*cmd, *(subtitles.cookies_args(cookies) if cookies else []), "--", url]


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
        title = info.get("title")
        language = info.get("language")  # язык ролика по площадке (`en`, `en-US`…); обрезает core/language.py
        return Probe(
            title=title if isinstance(title, str) and title else source,
            duration=_number(info.get("duration")),
            has_video=has_video(info),
            language=language if isinstance(language, str) and language else None,
            upload_date=_ymd(info.get("upload_date")),
            channel=_text(info.get("channel")) or _text(info.get("uploader")),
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


# --- Telegram ---


def tg_download(url: str, work: Path, ctx: StepContext, run: Run = _run_default) -> tuple[Path, dict[str, Any]]:
    """tg-read в своей группе процессов (`proc.run`): отмена или пауза задания его останавливает."""
    work.mkdir(parents=True, exist_ok=True)
    try:
        done = run(telegram.command(url, work), ctx, FETCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise MTError(E.NETWORK, f"tg-read: нет итога за {FETCH_TIMEOUT / 60:g} мин") from None
    return telegram.collect(url, work, done)


class TelegramMedia:
    """Вложение поста через tg-read; скачивание — на шаге сведений, в кэш службы."""

    def __init__(self, cache: Path, download: TgDownload = tg_download, check: Check = ffmpeg.probe) -> None:
        self.cache = cache
        self._download = download
        self._check = check

    def _dir(self, url: str) -> Path:
        return self.cache / hashlib.sha256(url.encode()).hexdigest()[:24]

    def _get(self, url: str, ctx: StepContext) -> tuple[Path, str | None, str | None]:
        """Файл поста из кэша или свежая загрузка в кэш; дальше — название и дата поста (ГГГГ-ММ-ДД)."""
        d = self._dir(url)
        saved = d / "probe.json"
        try:
            data = cast(dict[str, Any], json.loads(saved.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            data = {}  # кэша нет или он битый — качаем заново
        media = d / str(data.get("media"))
        if data.get("media") and media.is_file():
            title, recorded = data.get("title"), data.get("recorded")
            return media, title if isinstance(title, str) else None, recorded if isinstance(recorded, str) else None
        shutil.rmtree(d, ignore_errors=True)  # недокачанное прошлой попыткой
        d.mkdir(parents=True)
        ctx.progress(None, "Telegram: скачиваю пост")
        with translated():
            media, meta = self._download(url, d, ctx)
        title = meta.get("title")
        name = title if isinstance(title, str) and title else None
        rel = str(media.relative_to(d))
        recorded = meta.get("recorded")
        when = recorded if isinstance(recorded, str) and recorded else None
        part = saved.with_name("probe.json.part")
        part.write_text(
            json.dumps({"media": rel, "title": name, "recorded": when}, ensure_ascii=False), encoding="utf-8"
        )
        part.replace(saved)
        return media, name, when

    def probe(self, source: str, ctx: StepContext) -> Probe:
        media, title, recorded = self._get(source, ctx)
        with translated():
            info = self._check(media)
        return Probe(title=title or source, duration=_number(info.get("duration")), has_video=bool(info.get("video")),
                     upload_date=recorded)  # fmt: skip

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path:
        media, _, _ = self._get(source, ctx)
        target = dest_dir / f"media{media.suffix.lower()}"
        with translated():
            shutil.move(media, target)
        shutil.rmtree(self._dir(source), ignore_errors=True)
        return target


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
    """Порт `Fetcher`: источник → yt-dlp, Telegram или файл (`route`); субтитры — только у ссылок yt-dlp."""

    def __init__(self, *, ytdlp: Source, telegram: Source, local: Source, subs: SubtitleSource) -> None:
        self._by_route: dict[str, Source] = {YTDLP: ytdlp, TELEGRAM: telegram, FILE: local}
        self._subs = subs

    @classmethod
    def default(cls, cache: Path, cookies: subtitles.CookieSource | None = None) -> "MediaFetcher":
        """Настоящие программы: yt-dlp, tg-read, ffprobe. Ничего не запускает, пока нет шага. `cookies` — файл
        cookies YouTube из моста (`YoutubeCookies.file`); без него yt-dlp ходит только гостем."""
        return cls(
            ytdlp=YtDlpMedia(cookies=cookies),
            telegram=TelegramMedia(cache / "telegram"),
            local=LocalMedia(),
            subs=subtitles.YtDlpSubtitles(cookies=cookies),
        )

    def probe(self, source: str, ctx: StepContext) -> Probe:
        with translated():
            return self._by_route[route(source)].probe(source, ctx)

    def subtitles(self, source: str, auto: bool, ctx: StepContext) -> JSON | None:
        if route(source) != YTDLP:
            return None
        with translated():
            return self._subs.subtitles(source, auto, ctx)

    def fetch(
        self, source: str, dest_dir: Path, ctx: StepContext, frames: str = "slides", keep_media: bool = True
    ) -> Path:
        with translated():
            return self._by_route[route(source)].fetch(source, dest_dir, ctx, frames, keep_media)
