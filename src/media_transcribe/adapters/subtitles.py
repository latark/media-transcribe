"""Готовые субтитры площадки через yt-dlp (порт `Fetcher.subtitles`, docs/architecture.md, «YouTube и yt-dlp»).

Один заход: `yt-dlp --skip-download --write-subs [--write-auto-subs] --dump-json --no-simulate` — описание ролика
(какие дорожки есть) и сами файлы субтитров. Выбор дорожки и разбор — `core/subtitles.py`.

Гостем (без входа), лестницей `guest_ladder` — её же проходят сведения и скачивание (`fetchers.YtDlpMedia`):
1. гость с клиентами yt-dlp по умолчанию;
2. YouTube просит «подтвердить, что вы не бот» (`bot_check`) — один повтор гостем с другими клиентами плеера
   (`OTHER_CLIENTS`);
3. снова проверка и генератор PO-токенов поставлен (`setup --pot`, `adapters/pot.py`) — повтор гостем с токеном
   (`POT_CLIENTS`); сбой генератора yt-dlp переживает сам и идёт без токена;
4. гость упёрся во вход (`needs_login`: проверка на бота, возраст, закрытый ролик) и мост есть — один заход с
   cookies профиля `youtube` из моста (`adapters/youtube_cookies.py`) во временном файле (`--cookies <файл>`);
5. иначе — ошибка этого задания, очередь идёт дальше.
Папку Chrome служба не читает (ADR 0006); CDP не используется.
Отказ «слишком много запросов» (429) cookies не лечит, а аккаунт под ним рискует: на него cookies не подставляются,
ошибка — `RateLimited` (перерыв в обращениях к YouTube, `core/cooldown.py`).
"""

import json
import re
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, cast

from ..app.ports import JSON, StepContext
from ..core import errors as E
from ..core import jobkey, retry
from ..core import subtitles as core
from ..core.errors import MTError, RateLimited
from . import proc
from .common import NO_SPACE, cookies_args, ytdlp_command

SLEEP = ["--sleep-requests", "1", "--sleep-interval", "5", "--max-sleep-interval", "10"]
SUB_LANGS = "ru.*,en.*"
TIMEOUT = 600

# Другие клиенты плеера для повтора гостя после проверки на бота — по исходнику yt-dlp 2026.12.06
# (`yt_dlp/extractor/youtube/_base.py`, `_video.py`), не наугад. По умолчанию yt-dlp идёт клиентами `tv_samsung` и
# `visionos` (`_video.py:144`, `_DEFAULT_CLIENTS`). Без входа и без PO-токена работают те, у кого нет своей
# `GVS_PO_TOKEN_POLICY` с `required=True` и нет `REQUIRE_AUTH` (умолчания — `_base.py:449-457`): `tv` (TVHTML5 7.x,
# `_base.py:361`; нужен плеер JS — Deno из Brewfile) и `ios_producer` (`_base.py:296-297`: «Only H.264 and mp4a
# formats are available with this client» — для звука и mp4 до 720p хватает, плеер JS не нужен). Клиенты web, mweb,
# android, android_vr, ios, tv_simply без PO-токена форматы не отдают, web_creator требует вход.
OTHER_CLIENTS: tuple[str, ...] = ("--extractor-args", "youtube:player_client=tv,ios_producer")
# Ступень с PO-токеном: клиенты, которым токен нужен (`mweb`, `web`: `GVS_PO_TOKEN_POLICY` с `required=True`,
# `_base.py:330-358`, `WEB_PO_TOKEN_POLICIES`), и `fetch_pot=always` — токен и на запрос плеера, где проверка на бота.
POT_CLIENTS: tuple[str, ...] = ("--extractor-args", "youtube:player_client=mweb,web;fetch_pot=always")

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
    re.IGNORECASE,
)
_RATE = re.compile(r"http error 429|too many requests", re.IGNORECASE)
# Instagram не отдал ролик гостю: закрытый аккаунт, сторис или ограничение гостей. Cookies аккаунта сюда не
# подставляем (риск блокировки аккаунта и IP), частые повторы его только продлят — сразу «недоступно» с советом.
_INSTAGRAM_WALL = re.compile(
    r"\[instagram[^\]]*\].*(registered users|login page|log in|login required|unreachable|restricted video|--cookies)",
    re.IGNORECASE,
)
INSTAGRAM_NO_GUEST = (
    "Instagram не отдал ролик без входа (закрытый аккаунт, сторис или ограничение для гостей): "
    "скачайте его сами и добавьте файл"
)
_NETWORK = re.compile(
    r"http error (429|5\d\d)|too many requests|timed out|temporary failure|connection (reset|refused)|"
    r"unable to download|name or service not known|network is unreachable",
    re.IGNORECASE,
)

type Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]
# Команда захода: файл cookies (None — гость) и лишние флаги ступени (другие клиенты, PO-токен).
type Build = Callable[[Path | None, Sequence[str]], list[str]]
# Флаги генератора PO-токенов (`pot.Pot.args`); пусто — не поставлен.
type PotArgs = Callable[[], list[str]]
# Источник файла cookies: контекстный менеджер с путём к `cookies.txt` (удаляется на выходе); ошибки моста — `MTError`.
type CookieSource = Callable[[], AbstractContextManager[Path]]


def needs_login(output: str) -> bool:
    """Гость получил отказ, который лечит вход: проверка на бота, возраст, закрытый ролик, только для участников."""
    if _RATE.search(output):  # отказ по частоте запросов вход не лечит: аккаунт под ним не подставляем
        return False
    low = output.lower()
    return any(m in low for m in LOGIN_MARKERS)


def bot_check(output: str) -> bool:
    """YouTube просит гостя «подтвердить, что вы не бот» (а не возраст или закрытый ролик): лечат другой клиент и
    PO-токен. Отказ по частоте запросов (429) — не она: там нужен перерыв, а не новые заходы."""
    return not _RATE.search(output) and "not a bot" in output.lower().replace("’", "'")


def command(url: str, out_dir: Path, auto: bool, cookies: Path | None, extra: Sequence[str] = ()) -> list[str]:
    """Команда одного захода. `--write-auto-subs` — только при `subs=auto`: иначе yt-dlp зря качал бы лишнюю дорожку."""
    cmd = ytdlp_command(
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
    )
    if cookies is not None:
        cmd += cookies_args(cookies)
    return [*cmd, *extra, "--", url]


def reason(output: str) -> str:
    """Строка с причиной отказа: последняя `ERROR:` yt-dlp, иначе последняя непустая строка не-JSON (`--dump-json`
    печатает описание ролика в stdout, и оно не должно закрывать причину), до 300 знаков."""
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    errors = [ln for ln in lines if ln.startswith("ERROR:")]
    plain = [ln for ln in lines if not ln.startswith("{")]
    return (errors or plain or ["?"])[-1][:300]


def failure(output: str, cookies_used: bool) -> MTError:
    """Ошибка по выводу yt-dlp. После захода с cookies вход всё ещё нужен — `NOT_LOGGED_IN` (пауза очереди)."""
    tail = reason(output)
    if NO_SPACE.search(output):  # диск полон: повтор не поможет, пока место не освободят — пауза очереди
        return MTError(E.DISK_FULL, f"yt-dlp: {tail}")
    if cookies_used and "sign in to confirm" in output.lower():
        return MTError(E.NOT_LOGGED_IN, f"{retry.YOUTUBE_NO_LOGIN} ({tail})")
    wall = bool(_INSTAGRAM_WALL.search(output))
    if wall or _UNAVAILABLE.search(output):
        return MTError(E.UNAVAILABLE, f"{INSTAGRAM_NO_GUEST} — yt-dlp: {tail}" if wall else f"yt-dlp: {tail}")
    if _RATE.search(output):
        return RateLimited(f"площадка: слишком много запросов, перерыв — yt-dlp: {tail}")
    if _NETWORK.search(output):
        return MTError(E.NETWORK, f"yt-dlp: {tail}")
    return MTError(E.INTERNAL, f"yt-dlp: {tail}")


def guest_ladder(
    url: str, build: Build, run: Runner, cookies: CookieSource | None = None, pot: PotArgs | None = None
) -> tuple[subprocess.CompletedProcess[str], bool]:
    """Лестница гостя (шапка модуля): гость → другие клиенты → PO-токен (если поставлен) → cookies из моста (если
    гость упёрся во вход и мост есть; мост зовём только тогда). Возвращает ответ и «были ли cookies». Нет входа или
    сбой моста — `MTError` с кодом моста. Ступени после первой — только у ссылок YouTube."""
    done = run(build(None, ()))
    if done.returncode == 0 or jobkey.site_of(url) != "youtube":
        return done, False
    login = needs_login(done.stderr + done.stdout)
    for step in (OTHER_CLIENTS, POT_CLIENTS):
        if not bot_check(done.stderr + done.stdout):
            break
        token = pot() if pot is not None and step is POT_CLIENTS else []
        if step is POT_CLIENTS and not token:
            break  # генератор не поставлен — ступень пропускается
        done = run(build(None, (*token, *step)))
        if done.returncode == 0:
            return done, False
        if _RATE.search(done.stderr + done.stdout):
            return done, False  # повтор упёрся в 429: аккаунт под ограничением частоты не подставляем, дальше — перерыв
        login = login or needs_login(done.stderr + done.stdout)
    if cookies is None or not login:
        return done, False
    with cookies() as path:
        return run(build(path, ())), True


def fetch_with_login_fallback(  # noqa: PLR0913 — генератор PO-токенов именованный, после *
    url: str, out_dir: Path, auto: bool, run: Runner, cookies: CookieSource | None = None, *, pot: PotArgs | None = None
) -> tuple[subprocess.CompletedProcess[str], bool]:
    """Субтитры лестницей гостя (`guest_ladder`)."""
    return guest_ladder(url, lambda c, extra: command(url, out_dir, auto, c, extra), run, cookies, pot)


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

    def __init__(
        self, run: Runner | None = None, cookies: CookieSource | None = None, pot: PotArgs | None = None
    ) -> None:
        self._run = run
        self._cookies = cookies
        self._pot = pot

    def subtitles(self, source: str, auto: bool, ctx: StepContext) -> JSON | None:
        ctx.progress(None, "Субтитры: ищу")
        run: Runner = self._run or (lambda cmd: proc.run(cmd, ctx, timeout=TIMEOUT))
        with tempfile.TemporaryDirectory(prefix="subs-") as tmp:
            out_dir = Path(tmp)
            try:
                done, cookies = fetch_with_login_fallback(source, out_dir, auto, run, self._cookies, pot=self._pot)
            except subprocess.TimeoutExpired:
                raise MTError(E.NETWORK, "yt-dlp: субтитры не получены за 10 минут") from None
            if done.returncode != 0:
                raise failure(done.stderr + done.stdout, cookies)
            return subtitles_to_words(parse_info(done.stdout), out_dir, "auto" if auto else "manual")
