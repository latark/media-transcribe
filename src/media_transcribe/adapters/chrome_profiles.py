"""Профили Chrome и вход в YouTube (ADR 0006).

yt-dlp берёт cookies профиля сам (`--cookies-from-browser chrome:<папка профиля>`). Здесь — какой это профиль и есть
ли в нём живой вход: в базе cookies ищем по именам `LOGIN_INFO`, `__Secure-3PSID`, `SAPISID` у узлов youtube.com и
google.com, срок которых не вышел. Значения не читаются и не расшифровываются (окна Связки ключей нет), в журнал и
ответы не попадает ничего, кроме да/нет. Почта профиля — из `Local State`, отдаётся только приложению по сокету.
"""

import json
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import cast

from ..app.ports import JSON
from . import subtitles


def chrome_root() -> Path:
    """Папка Chrome; `MT_CHROME_ROOT` — для тестов, чтобы они не трогали настоящую."""
    return Path(os.environ.get("MT_CHROME_ROOT") or Path.home() / "Library/Application Support/Google/Chrome")


CHROME_ROOT = chrome_root()
DEFAULT_NAME = "YouTube"
LOGIN_COOKIES = ("LOGIN_INFO", "__Secure-3PSID", "SAPISID")
_HOSTS = ("youtube.com", "google.com")
_EPOCH_DELTA = 11_644_473_600  # секунд между 1601 и 1970: так считает время Chrome


def profiles(root: Path = CHROME_ROOT) -> list[JSON]:
    """`Local State` → `profile.info_cache` → `[{"dir", "name", "user_name"?}]`; нет файла или не разобрался — пусто."""
    try:
        data = cast(JSON, json.loads((root / "Local State").read_text(encoding="utf-8")))
        cache = cast(object, cast(JSON, data["profile"])["info_cache"])
    except (OSError, ValueError, KeyError, TypeError):
        return []
    out: list[JSON] = []
    if not isinstance(cache, dict):
        return out
    entries = cast(dict[str, object], cache)
    for dir_name, info in entries.items():
        if not isinstance(info, dict):
            continue
        meta = cast(JSON, info)
        name = meta.get("name")
        item: JSON = {"dir": dir_name, "name": name if isinstance(name, str) and name else dir_name}
        user = meta.get("user_name")
        if isinstance(user, str) and user:
            item["user_name"] = user
        out.append(item)
    return sorted(out, key=lambda p: str(p["dir"]).lower())


def default_profile(root: Path = CHROME_ROOT) -> str:
    """Профиль по умолчанию — тот, что называется «YouTube» (папка из `Local State`, иначе папка `YouTube`)."""
    for p in profiles(root):
        if p["name"] == DEFAULT_NAME:
            return str(p["dir"])
    return DEFAULT_NAME


def effective_profile(setting: object, root: Path = CHROME_ROOT) -> str:
    return setting if isinstance(setting, str) and setting else default_profile(root)


def _cookies_db(root: Path, profile: str) -> Path | None:
    base = root / profile
    for rel in ("Network/Cookies", "Cookies"):
        if (base / rel).is_file():
            return base / rel
    return None


def logged_in(root: Path, profile: str, now: float | None = None) -> bool:
    """Есть ли в профиле живые cookies входа. Нет профиля или базы — False."""
    if "/" in profile or profile in ("", ".", ".."):
        return False
    db = _cookies_db(root, profile)
    if db is None:
        return False
    chrome_now = ((time.time() if now is None else now) + _EPOCH_DELTA) * 1_000_000
    with tempfile.TemporaryDirectory(prefix="mt-cookies-") as tmp:
        copy = Path(tmp) / "Cookies"
        shutil.copy2(db, copy)  # Chrome держит базу открытой: читаем копию, как yt-dlp
        wal = db.with_name(db.name + "-wal")
        if wal.is_file():
            shutil.copy2(wal, copy.with_name("Cookies-wal"))
        con = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT host_key FROM cookies WHERE name IN (?, ?, ?) AND (expires_utc = 0 OR expires_utc > ?)",
                (*LOGIN_COOKIES, chrome_now),
            ).fetchall()
        except sqlite3.Error:
            return False
        finally:
            con.close()
    return any(str(r[0]).lstrip(".").endswith(_HOSTS) for r in rows)


class YoutubeChrome:
    """Порт `YoutubeOps`: список профилей, проверка входа и выбор профиля для yt-dlp."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or chrome_root()

    def profiles(self) -> list[JSON]:
        return profiles(self.root)

    def use_profile(self, setting: object) -> str:
        profile = effective_profile(setting, self.root)
        subtitles.set_profile(profile)
        return profile

    def login(self, profile: str) -> bool:
        return logged_in(self.root, profile)
