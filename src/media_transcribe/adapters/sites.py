# Ответы ffprobe, Krisp, демона CDP и yt-dlp — JSON без схемы; код перенесён из expert-corpus без
# переписывания, поэтому строгий pyright не требует здесь типов у полей этих ответов (остальное — strict).
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Запасной путь для YouTube: сайт-скачиватель в рабочей вкладке браузера (решение пользователя 14.10.2026).

Перенесено из expert-corpus/sites.py (и `download_via_site` из add.py) без изменения поведения. Это
единственный модуль `src/`, который ходит в демон CDP (AGENTS.md; проверяет tests/test_no_cdp.py).

YouTube с наших адресов требует вход («Sign in to confirm you're not a bot»), а свой аккаунт отдавать
`yt-dlp` пользователь не хочет. Порядок в `corpus add`: YouTube напрямую → тот же ролик на Rutube-канале
автора → этот модуль → файл от пользователя (`--file`).

Сейчас — q-saver.com: без капчи, 720p бесплатно (1080p — платный тариф), 3 ролика в день без регистрации
(5 — с регистрацией; аккаунты на чужих сайтах заводит пользователь, не мы). Как он работает (проверено
14.10.2026): поле `#urlInput` → «Найти» → кнопки качества `.q-btn` (у платных — класс `q-btn-locked`) →
нажатая кнопка становится «Подготовка...», сервер собирает файл, затем браузер сам скачивает
`<название>_720p.mp4`.

Второй — savefrom.ru (проверено 14.10.2026): поле `#sf_url` → «Скачать» → ссылка «Скачать mp4» с
атрибутом `download` на их конвертер (`sf-converter.com`); качество сайт выбирает сам. Ссылку отдаёт только
браузеру (curl получает 400 на их прокси) — поэтому нажатием, загрузка вкладки — в рабочую папку. На
странице бывает капча: тогда вкладка выводится на экран, приходит уведомление macOS, и мы ждём, пока
пользователь её пройдёт (до 10 мин), — сами капчу не проходим.

Инкогнито (по предложению пользователя 14.10.2026): каждый сайт открывается в новом временном контексте
браузера (`Target.createBrowserContext`) — без cookie, входов и истории браузера; загрузки всего контекста
(`Browser.setDownloadBehavior` с его id) — в рабочую папку, в том числе из новой вкладки, куда savefrom
уводит ссылку на файл; в конце контекст уничтожается (`Target.disposeBrowserContext`) со всем, что сайт
успел записать. Рабочая вкладка демона не трогается.

Демон принимает команды только с паролем: файл `~/.config/cdp-daemon/token` (значение не печатаем).
Нет файла или демон ответил 401 — `SiteError`; демон запускают `node ~/.claude/tools/cdp-daemon.mjs <браузер>`.

Браузер и порт демона — из `~/.config/cdp-daemon/default.json` (`_cdp_default`, expert-corpus deef3e8): с
04.12.2026 это Chrome на 9334, Comet выведен из работы. Нет файла или он битый — Chrome, 9334.

Безопасность: сайты живут на рекламе. Работаем только в своей рабочей вкладке; загрузки этой вкладки —
в рабочую папку корпуса (загрузки только этого временного контекста); вкладки, которые
открыла реклама, закрываем; жмём только кнопку качества в блоке результата (рекламная «Скачать» с
отсчётом — класс `ad-countdown-btn` — мимо); принимаем только видео, длительность сверяет `download_via_site`.
Капча или исчерпанный лимит — стоп с просьбой к пользователю, сами капчу не проходим.
"""

import contextlib
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlparse

from ..core.errors import MediaError
from . import proc
from .common import Log, log
from .ffmpeg import duration, has_video
from .lock import comet
from .ytdlp import same_length


def _cdp_default() -> tuple[str, int]:
    """(браузер, порт) демона CDP из `~/.config/cdp-daemon/default.json`; копия — tools/cdp_default.py."""
    browser, port = "chrome", 9334
    try:
        d = json.loads((Path.home() / ".config" / "cdp-daemon" / "default.json").read_text())
        if isinstance(d.get("browser"), str) and re.fullmatch(r"[A-Za-z0-9_-]+", d["browser"]):
            browser = d["browser"]
        if isinstance(d.get("port"), int) and not isinstance(d["port"], bool) and 0 < d["port"] < 65536:
            port = d["port"]
    except Exception:  # noqa: S110 — нет файла или он битый: значение по умолчанию
        pass
    return browser, port


BROWSER, _PORT = _cdp_default()
DAEMON = f"http://127.0.0.1:{_PORT}"
# Имя приложения для osascript и bundle id для terminal-notifier: щелчок по уведомлению выводит браузер
APPS = {"chrome": ("Google Chrome", "com.google.Chrome"), "comet": ("Comet", "ai.perplexity.comet")}
NOTIFY_TIMEOUT = 30.0  # osascript и terminal-notifier: уведомление за секунду; без предела завис бы ожидающий капчу шаг
APP_NAME, APP_BUNDLE = APPS.get(BROWSER, (BROWSER.capitalize(), ""))
QSAVER = "https://q-saver.com/ru/"
SAVEFROM = "https://savefrom.ru/quick-way-to-download-from-youtube/1"
QUALITY = ("1080p", "720p", "480p", "360p")  # первое доступное (не платное)


class SiteError(MediaError):
    pass


def _cdp_token() -> str:  # пароль демона CDP (~/.claude/tools/cdp-daemon.mjs, с 27.10.2026); значение не печатаем
    try:
        token = (Path.home() / ".config" / "cdp-daemon" / "token").read_text().strip()
    except OSError:
        token = ""
    if not token:
        raise SiteError(
            f"нет пароля демона ~/.config/cdp-daemon/token — запусти `node ~/.claude/tools/cdp-daemon.mjs {BROWSER}`"
        )
    return token


def _call(path: str, body: dict[str, Any] | None = None, timeout: int = 120) -> Any:
    req = urllib.request.Request(
        DAEMON + path,
        data=json.dumps(body).encode() if body is not None else None,
        method="POST" if body is not None else "GET",
        headers={"content-type": "application/json", "X-CDP-Token": _cdp_token()},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            res = json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise SiteError(
                "демон CDP отклонил пароль (401) — проверь ~/.config/cdp-daemon/token и перезапусти "
                f"`node ~/.claude/tools/cdp-daemon.mjs {BROWSER}`"
            ) from None
        raise
    return res.get("result", res) if isinstance(res, dict) and "result" in res else res


_TARGET = "work"  # вкладка, в которой работают помощники ниже; incognito() подменяет её на свою


def _cmd(method: str, params: dict[str, Any] | None = None) -> Any:
    return _call("/cmd", {"method": method, "params": params or {}, "target": _TARGET})


def _browser(method: str, params: dict[str, Any] | None = None) -> Any:
    return _call("/cmd", {"method": method, "params": params or {}})


def _goto(url: str, wait_sec: int = 30) -> None:
    _cmd("Page.navigate", {"url": url})
    for _ in range(wait_sec):
        time.sleep(1)
        try:
            if _eval("document.readyState") == "complete":
                return
        except SiteError:
            pass


class incognito:  # имя из expert-corpus/sites.py
    """Временный контекст браузера на одну операцию: своя вкладка, загрузки — в work, в конце — уничтожить."""

    ctx: str
    tab: str

    def __init__(self, work: Path, allow_popups: tuple[str, ...] = ()) -> None:
        self.work, self.allow = work, allow_popups

    def __enter__(self) -> Self:
        global _TARGET  # noqa: PLW0603 — помощники модуля работают во вкладке текущей операции
        self.ctx = _browser("Target.createBrowserContext", {"disposeOnDetach": False})["browserContextId"]
        _browser(
            "Browser.setDownloadBehavior",
            {"behavior": "allow", "browserContextId": self.ctx, "downloadPath": str(self.work), "eventsEnabled": True},
        )
        self.tab = _browser(
            "Target.createTarget", {"url": "about:blank", "browserContextId": self.ctx, "background": True}
        )["targetId"]
        _TARGET = self.tab  # pyright: ignore[reportConstantRedefinition] — имя из expert-corpus/sites.py
        _cmd("Emulation.setFocusEmulationEnabled", {"enabled": True})  # вкладка фоновая, страница должна «видеть» себя
        return self

    def allowed(self, url: str) -> bool:
        """Вкладку с файлом оставляем, только если её ХОСТ — разрешённый домен или его поддомен. Сравнение по
        подстроке адреса пропускало бы рекламу вида `реклама.com/?x=sf-converter.com` (проверка безопасности)."""
        host = (urlparse(url).hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in self.allow)

    def close_popups(self) -> None:
        """Чужие вкладки этого контекста — закрыть; вкладки файла (хост из allow) — оставить: из них идёт загрузка."""
        for t in (_browser("Target.getTargets") or {}).get("targetInfos", []):
            if (
                t.get("browserContextId") == self.ctx
                and t["targetId"] != self.tab
                and t.get("type") == "page"
                and not self.allowed(t.get("url") or "")
            ):
                _browser("Target.closeTarget", {"targetId": t["targetId"]})

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        global _TARGET  # noqa: PLW0603 — вернуть вкладку по умолчанию
        _TARGET = "work"  # pyright: ignore[reportConstantRedefinition] — имя из expert-corpus/sites.py
        with contextlib.suppress(Exception):
            _browser("Target.disposeBrowserContext", {"browserContextId": self.ctx})


def _eval(expr: str) -> Any:
    """Значение выражения из вкладки _TARGET. Демон отдаёт JSON значения; строка — уже разобранная."""
    for _ in range(30):  # пока страница перезагружается (отправка формы), демон отвечает пустым телом
        try:
            res = _call("/eval", {"expr": f"JSON.stringify({expr})", "target": _TARGET})
        except json.JSONDecodeError:
            time.sleep(1)
            continue
        if isinstance(res, str):  # JSON.stringify(…) пришёл строкой — разобрать; не JSON — это и есть значение
            try:
                return json.loads(res)
            except json.JSONDecodeError:
                return res
        return res
    raise SiteError("демон CDP не отвечает на /eval")


def _click(find_js: str) -> dict[str, Any]:
    p = _eval(
        f"(()=>{{const el={find_js};if(!el)return null;el.scrollIntoView({{block:'center'}});"
        "const r=el.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2,"
        "t:(el.innerText||'').trim().slice(0,40)}})()"
    )
    if not p:
        raise SiteError(f"на странице нет нужного элемента: {find_js[:80]}")
    for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
        _cmd("Input.dispatchMouseEvent", {"type": kind, "x": p["x"], "y": p["y"], "button": "left", "clickCount": 1})
    return p


def _captcha() -> bool:
    return bool(
        _eval(
            "/captcha|turnstile|hcaptcha|не робот|подтвердите, что вы человек/i"
            ".test(document.body.innerHTML.slice(0,300000))"
        )
    )


def _wait_file(  # noqa: PLR0913, PLR0917 — сигнатура из expert-corpus/sites.py
    work: Path, tab: incognito, started: float, wait_min: int, site: str, start_sec: int | None = None
) -> Path:
    """Ждать, пока браузер докачает mp4 в work (нет .crdownload, размер не меняется).

    start_sec — сколько ждать НАЧАЛА загрузки: не началась — сайт не справился, а не «ждём час»."""
    deadline = time.monotonic() + wait_min * 60
    start_deadline = time.monotonic() + start_sec if start_sec else None
    last, stable = -1, 0
    while time.monotonic() < deadline:
        time.sleep(5)
        tab.close_popups()
        files = [p for p in work.iterdir() if p.is_file() and p.stat().st_mtime >= started - 5]
        # Загрузки этой вкладки запускает чужая страница с рекламой: всё, что не видео и не недокачанное, —
        # сразу удалить, не открывая (установщики, архивы, «кодеки»)
        for stray in [p for p in files if p.suffix.lower() not in (".mp4", ".crdownload")]:
            stray.unlink(missing_ok=True)
            print(f"{site}: удалён посторонний файл из загрузки: {stray.name}", flush=True)
        files = [p for p in files if p.exists()]
        if start_deadline and not files and time.monotonic() > start_deadline:
            raise SiteError(f"{site}: загрузка не началась за {start_sec} с")
        partial = [p for p in files if p.suffix == ".crdownload"]
        done = [p for p in files if p.suffix.lower() == ".mp4"]
        size = sum(p.stat().st_size for p in files)
        if done and not partial and size == last:
            stable += 1
            if stable >= 2:
                if len(done) > 1:
                    raise SiteError(
                        f"{site}: пришло несколько видеофайлов ({', '.join(p.name for p in done)}) — "
                        "какой из них ролик, непонятно"
                    )
                if not _is_mp4(done[0]):
                    done[0].unlink(missing_ok=True)
                    raise SiteError(f"{site}: файл {done[0].name} — не MP4 (нет сигнатуры ftyp), удалён")
                return done[0]
        else:
            stable = 0
        last = size
    raise SiteError(f"{site}: за {wait_min} мин файл не скачался")


def _is_mp4(path: Path) -> bool:
    """Настоящий MP4/MOV: в начале файла блок `ftyp` (байты 4–8). Проверка до ffprobe: разбирать медиа
    программой стоит только у файла, который им и является."""
    with path.open("rb") as f:
        head = f.read(12)
    return len(head) == 12 and head[4:8] == b"ftyp"


def _ask_user_captcha(site: str, log: Log, wait_min: int = 10) -> None:
    """Капча: вкладку — на экран, уведомление пользователю, ждать, пока он её пройдёт."""
    log(f"{site}: капча — нужна ваша помощь: вкладка {site} открыта в {APP_NAME}, пройдите проверку")
    _cmd("Page.bringToFront")
    proc.call(["osascript", "-e", f'tell application "{APP_NAME}" to activate'], timeout=NOTIFY_TIMEOUT, capture=False)
    # terminal-notifier 3 (UserNotifications): щелчок по уведомлению выводит браузер; без него — обычное уведомление
    text = f"Пройдите проверку на {site} во вкладке {APP_NAME}"
    activate = ["-activate", APP_BUNDLE] if APP_BUNDLE else []
    sent = any(
        Path(tn).exists()
        and proc.call(
            [tn, "-title", "corpus add", "-message", text, *activate, "-group", "corpus-captcha"],
            timeout=NOTIFY_TIMEOUT,
            capture=False,
        ).returncode
        == 0
        for tn in ("/opt/homebrew/bin/terminal-notifier", "/usr/local/bin/terminal-notifier")
    )
    if not sent:
        proc.call(
            ["osascript", "-e", f'display notification "{text}" with title "corpus add"'],
            timeout=NOTIFY_TIMEOUT,
            capture=False,
        )
    deadline = time.monotonic() + wait_min * 60
    while time.monotonic() < deadline:
        time.sleep(5)
        if not _captcha():
            log(f"{site}: проверка пройдена, продолжаю")
            return
    raise SiteError(f"{site}: капчу за {wait_min} мин не прошли")


def savefrom(url: str, work: Path, log: Log = print, wait_min: int = 60) -> Path:
    """Скачать ролик через savefrom.ru (инкогнито) в папку work. Возвращает путь к mp4."""
    work.mkdir(parents=True, exist_ok=True)
    # Ссылка на файл открывается новой вкладкой конвертера — её не закрываем: из неё идёт загрузка
    # Домены точные: не «workers.dev» целиком (там живёт кто угодно), а замеченный прокси savefrom
    allow = ("sf-converter.com", "proxy-redirect.services-1dd.workers.dev", "googlevideo.com")
    with comet("savefrom", log=log), incognito(work, allow_popups=allow) as tab:
        started = time.time()  # wall-clock: сравнивается с mtime файлов
        _goto(SAVEFROM)
        if _captcha():
            _ask_user_captcha("savefrom.ru", log)
        _click("document.querySelector('#sf_url')")
        _cmd("Input.insertText", {"text": url})
        _click(
            "[...document.querySelectorAll('button,input[type=submit]')].find(b=>b.getClientRects().length&&"
            "(b.innerText||b.value||'').trim()==='Скачать')"
        )
        link = None
        for _ in range(45):
            time.sleep(2)
            tab.close_popups()
            if _captcha():
                _ask_user_captcha("savefrom.ru", log)
            link = _eval(
                "(()=>{const a=[...document.querySelectorAll('a[download]')].find(a=>a.getClientRects().length&&"
                "/sf-converter|googlevideo/.test(a.href)&&/mp4/i.test(a.innerText+a.getAttribute('download')));"
                "return a?a.getAttribute('download'):null})()"
            )
            if link:
                break
        if not link:
            raise SiteError("savefrom.ru не дал ссылку на mp4")
        log(f"savefrom.ru: {link}")
        _click(
            "[...document.querySelectorAll('a[download]')].find(a=>a.getClientRects().length&&"
            "/sf-converter|googlevideo/.test(a.href)&&/mp4/i.test(a.innerText+a.getAttribute('download')))"
        )
        return _wait_file(work, tab, started, wait_min, "savefrom.ru", start_sec=120)


SITES = (("q-saver.com", "qsaver"), ("savefrom.ru", "savefrom"))  # по порядку; адаптер — функция этого модуля


def qsaver(url: str, work: Path, log: Log = print, wait_min: int = 60) -> Path:
    """Скачать ролик через q-saver (инкогнито) в папку work. Возвращает путь к mp4."""
    work.mkdir(parents=True, exist_ok=True)
    health = _call("/health") or {}
    if not health.get("connected"):
        raise SiteError(f"демон CDP не подключён — `node ~/.claude/tools/cdp-daemon.mjs {BROWSER}`")
    with comet("q-saver", log=log), incognito(work) as tab:
        started = time.time()  # wall-clock: сравнивается с mtime файлов
        _goto(QSAVER)
        if _captcha():
            _ask_user_captcha("q-saver.com", log)
        _click("document.querySelector('#urlInput')")
        _cmd("Input.insertText", {"text": url})
        _click("[...document.querySelectorAll('button')].find(b=>(b.innerText||'').trim()==='Найти')")
        options: list[dict[str, Any]] = []
        for _ in range(30):
            time.sleep(2)
            tab.close_popups()
            options = (
                _eval(
                    "[...document.querySelectorAll('button.q-btn')].filter(b=>b.getClientRects().length)"
                    ".map(b=>({t:(b.innerText||'').replace(/\\s+/g,' ').trim(),locked:/locked/.test(b.className)}))"
                )
                or []
            )
            if any(re.match(r"\d{3,4}p", o["t"]) for o in options):
                break
            if _captcha():
                _ask_user_captcha("q-saver.com", log)
        left = _eval("(document.body.innerText.match(/Осталось:\\s*(\\d+)\\s*\\/\\s*(\\d+)/)||[]).slice(1)") or []
        if left and int(left[0]) == 0:
            raise SiteError("у q-saver кончился дневной лимит (3 ролика в день; с регистрацией — 5)")
        free = [o["t"] for o in options if not o["locked"]]
        pick = next((o for q in QUALITY for o in free if o.startswith(q)), None)
        if not pick:
            raise SiteError(f"q-saver не нашёл ролик или нет бесплатного качества: {[o['t'] for o in options]}")
        log(f"q-saver: {pick}, осталось сегодня {left[0] if left else '?'}")
        _click(
            "[...document.querySelectorAll('button.q-btn')]"
            f".find(b=>(b.innerText||'').replace(/\\s+/g,' ').trim()==={json.dumps(pick)})"
        )
        # Сервер собирает файл («Подготовка...»), потом браузер скачивает его сам — ждём файл в work
        return _wait_file(work, tab, started, wait_min, "q-saver")


def download_via_site(url: str, work: Path, yt: dict[str, Any], log: Log = log) -> tuple[Path, dict[str, Any]]:
    """YouTube через сайт-скачиватель в браузере; длительность сверяется с YouTube (перенесено из add.py)."""
    log(
        "YouTube требует вход, на Rutube ролика нет — качаю через сайт-скачиватель "
        f"({int(yt.get('duration') or 0) // 60} мин)"
    )
    errors: list[str] = []
    for site, fn in SITES:  # по порядку: первый не справился — следующий
        try:
            got: Path = globals()[fn](url, work, log=log)
        except SiteError as e:
            errors.append(f"{site}: {e}")
            log(f"{site} не справился: {e}")
            continue
        length = duration(got)
        if (yt.get("duration") and not same_length(length, yt["duration"])) or not has_video(got):
            errors.append(
                f"{site}: файл {got.name} не тот (длина {length} с, на YouTube {yt.get('duration')} с, или без видео)"
            )
            got.unlink()
            continue
        target = work / "video.mp4"
        got.rename(target)
        return target, {"via": site, "duration": length}
    raise MediaError(
        "сайты-скачиватели не справились:\n  "
        + "\n  ".join(errors)
        + f"\n  Запасной путь — скачать самому и дать файл: corpus add {url} --file <путь>"
    )
