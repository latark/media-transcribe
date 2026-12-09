"""Готовые субтитры площадки через yt-dlp (порт `Fetcher.subtitles`, docs/architecture.md, «YouTube и yt-dlp»).

Один заход: `yt-dlp --skip-download --write-subs [--write-auto-subs] --dump-json --no-simulate` — описание ролика
(какие дорожки есть) и сами файлы субтитров. Выбор дорожки и разбор — `core/subtitles.py`.

Гостем (без входа). Cookies профиля Chrome `YouTube` — только если гость получил «Sign in to confirm» или
закрытый ролик (`needs_login`, `fetch_with_login_fallback`). Браузер не открывается: yt-dlp читает файл
cookies профиля с диска. Мост и CDP не используются.
"""

import json
import re
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from ..app.ports import JSON, StepContext
from ..core import errors as E
from ..core import subtitles as core
from ..core.errors import MTError
from . import proc

SLEEP = ["--sleep-requests", "1", "--sleep-interval", "5", "--max-sleep-interval", "10"]
DEFAULT_PROFILE = "YouTube"
_profile = DEFAULT_PROFILE


def set_profile(profile: str) -> None:
    """Профиль Chrome для `--cookies-from-browser`: ставит служба из настройки `youtube_chrome_profile`."""
    global _profile  # noqa: PLW0603 — один процесс службы, одна настройка
    _profile = profile or DEFAULT_PROFILE


def cookies_args() -> list[str]:
    return ["--cookies-from-browser", f"chrome:{_profile}"]


SUB_LANGS = "ru.*,en.*"
TIMEOUT = 600

# Гость упёрся во вход: повторить с cookies имеет смысл.
LOGIN_MARKERS = (
    "sign in to confirm",  # «Sign in to confirm you’re not a bot», «…your age»
    "private video",
    "members-only",
    "join this channel",
    "this video is private",
)
_UNAVAILABLE = re.compile(
    r"video unavailable|has been removed|no longer available|not available in your country|"
    r"blocked it in your country|copyright|account associated with this video has been terminated|"
    r"private video|members-only|join this channel",
    re.I,
)
_NETWORK = re.compile(
    r"http error (429|5\d\d)|too many requests|timed out|temporary failure|connection (reset|refused)|"
    r"unable to download|name or service not known|network is unreachable",
    re.I,
)
_PROFILE = re.compile(r"safe storage|cookies database|failed to decrypt|could not find chrome|keyring", re.I)

type Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def needs_login(output: str) -> bool:
    """Гость получил отказ, который лечит вход: проверка на бота, возраст, закрытый ролик, только для участников."""
    low = output.lower()
    return any(m in low for m in LOGIN_MARKERS)


def command(url: str, out_dir: Path, auto: bool, cookies: bool) -> list[str]:
    """Команда одного захода. `--write-auto-subs` — только при `subs=auto`: иначе yt-dlp зря качал бы лишнюю дорожку."""
    cmd = [
        "yt-dlp",
        "--ignore-config",
        "--no-cache-dir",
        "--no-playlist",
        "--no-progress",
        "--no-warnings",
        "--skip-download",
        "--write-subs",
        *(["--write-auto-subs"] if auto else []),
        "--sub-langs",
        SUB_LANGS,
        "--sub-format",
        "vtt/json3",
        "--dump-json",
        "--no-simulate",  # без него `--dump-json` подразумевает --simulate и файлы субтитров не пишутся
        *SLEEP,
        "-P",
        str(out_dir),
        "-o",
        "s.%(ext)s",
    ]
    if cookies:
        cmd += cookies_args()
    return [*cmd, "--", url]


def failure(output: str, cookies_used: bool) -> MTError:
    """Ошибка по выводу yt-dlp. После захода с cookies вход всё ещё нужен — `NOT_LOGGED_IN` (пауза очереди)."""
    tail = (output.strip().splitlines() or ["?"])[-1][:300]
    if cookies_used and (_PROFILE.search(output) or "sign in to confirm" in output.lower()):
        return MTError(E.NOT_LOGGED_IN, f"профиль Chrome «YouTube» не пустил: {tail}")
    if _UNAVAILABLE.search(output):
        return MTError(E.UNAVAILABLE, f"yt-dlp: {tail}")
    if _NETWORK.search(output):
        return MTError(E.NETWORK, f"yt-dlp: {tail}")
    return MTError(E.INTERNAL, f"yt-dlp: {tail}")


def fetch_with_login_fallback(
    url: str, out_dir: Path, auto: bool, run: Runner
) -> tuple[subprocess.CompletedProcess[str], bool]:
    """Заход гостем; отказ «нужен вход» — один повторный заход с cookies. Возвращает ответ и «были ли cookies»."""
    first = run(command(url, out_dir, auto, cookies=False))
    if first.returncode == 0 or not needs_login(first.stderr + first.stdout):
        return first, False
    return run(command(url, out_dir, auto, cookies=True)), True


def parse_info(stdout: str) -> dict[str, Any]:
    for line in reversed(stdout.splitlines()):
        if line.startswith("{"):
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                return cast(dict[str, Any], data)
    raise MTError(E.SHAPE, "yt-dlp не вернул описание ролика (JSON)")


def _keys(info: dict[str, Any], name: str) -> list[str]:
    value = info.get(name)
    return [str(k) for k in cast(dict[str, Any], value)] if isinstance(value, dict) else []


def _file(info: dict[str, Any], out_dir: Path, lang: str) -> Path | None:
    req = info.get("requested_subtitles")
    entry = cast(dict[str, object], req).get(lang) if isinstance(req, dict) else None
    path = cast(dict[str, object], entry).get("filepath") if isinstance(entry, dict) else None
    if isinstance(path, str) and Path(path).is_file():
        return Path(path)
    found = sorted(p for p in out_dir.glob(f"s.{lang}.*") if p.suffix in {".vtt", ".json3"})
    return found[0] if found else None


def parse_file(path: Path, track: core.Track) -> list[core.Cue]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".json3":
        data = json.loads(text)
        return core.parse_json3(cast(dict[str, Any], data) if isinstance(data, dict) else {})
    cues = core.parse_vtt(text)
    return core.dedupe_rolling(cues) if track.auto else cues


def subtitles_to_words(info: dict[str, Any], out_dir: Path, subs_mode: str) -> JSON | None:
    """Описание ролика и папка со скачанными файлами → `words.json` или None (подходящих субтитров нет)."""
    track = core.pick_track(_keys(info, "subtitles"), _keys(info, "automatic_captions"), subs_mode)
    if track is None:
        return None
    path = _file(info, out_dir, track.lang)
    if path is None:
        return None
    words = core.build_words(parse_file(path, track), track.lang.split("-")[0].lower(), _duration(info.get("duration")))
    return words if words["words"] else None


def _duration(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


class YtDlpSubtitles:
    """Реализует `Fetcher.subtitles` для YouTube и других площадок yt-dlp.

    По умолчанию yt-dlp идёт через `proc.run`: своя группа процессов, отмена и пауза задания останавливают его
    (как ffmpeg кадров). `run` подменяют тесты."""

    def __init__(self, run: Runner | None = None) -> None:
        self._run = run

    def subtitles(self, source: str, auto: bool, ctx: StepContext) -> JSON | None:
        ctx.progress(None, "Субтитры: ищу")
        run: Runner = self._run or (lambda cmd: proc.run(cmd, ctx, timeout=TIMEOUT))
        with tempfile.TemporaryDirectory(prefix="subs-") as tmp:
            out_dir = Path(tmp)
            try:
                done, cookies = fetch_with_login_fallback(source, out_dir, auto, run)
            except subprocess.TimeoutExpired:
                raise MTError(E.NETWORK, "yt-dlp: субтитры не получены за 10 минут") from None
            if done.returncode != 0:
                raise failure(done.stderr + done.stdout, cookies)
            return subtitles_to_words(parse_info(done.stdout), out_dir, "auto" if auto else "manual")
