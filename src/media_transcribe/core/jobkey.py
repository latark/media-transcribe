"""Нормализация ссылки и ключ дубля (docs/architecture.md, «Задание»).

Ключ — `площадка:id`: `youtube:<id>`, `rutube:<id>`, `vk:<владелец>_<id>`, `instagram:<shortcode>`,
`tiktok:<id>`, `file:<sha256>`; для остальных разрешённых площадок и ссылок без id (короткие vm./vt.tiktok.com,
профиль) — `url:<нормализованная ссылка>`. Площадка не из белого списка — MTError(NOT_ALLOWED).
Ядро без ввода-вывода: urllib сюда не импортируется, ссылку разбираем сами.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from .errors import BAD_REQUEST, NOT_ALLOWED, MTError

# Белый список: площадка → домены (поддомены тоже подходят).
SITES: dict[str, tuple[str, ...]] = {
    "youtube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "rutube": ("rutube.ru",),
    "vk": ("vk.com", "vk.ru", "vkvideo.ru"),
    "getcourse": ("getcourse.ru",),
    "instagram": ("instagram.com", "instagr.am"),
    "tiktok": ("tiktok.com",),
}

# Человеческие названия площадок для списка «известные площадки» (настройки приложения и CLI); ключи — как у `SITES`.
SITE_TITLES: dict[str, str] = {
    "youtube": "YouTube",
    "rutube": "Rutube",
    "vk": "VK Видео",
    "getcourse": "GetCourse",
    "instagram": "Instagram",
    "tiktok": "TikTok",
}

# Виды ключа, которые строит `parse`/`file_key`. Ключ другого вида — у задания, поставленного прежней версией
# (площадку убрали из белого списка): оно живёт в базе и читается, но источник заново не обрабатывается.
KEY_KINDS = frozenset({"youtube", "rutube", "vk", "instagram", "tiktok", "url", "file"})

_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_RUTUBE_ID = re.compile(r"^[0-9a-f]{32}$")
_VK_ID = re.compile(r"(?:video|clip)(-?\d+_\d+)")
_IG_CODE = re.compile(r"^[A-Za-z0-9_-]{5,64}$")
_IG_KINDS = frozenset({"reel", "reels", "p", "tv"})
_TIKTOK_ID = re.compile(r"^\d{6,25}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_URL = re.compile(
    r"^(?P<scheme>https?)://(?P<host>[^/?#]+)(?P<path>[^?#]*)(?:\?(?P<query>[^#]*))?(?:#.*)?$", re.IGNORECASE
)
_TRACKING = re.compile(r"^(utm_[a-z]+|fbclid|gclid|yclid|si|feature|ref|from)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Link:
    """Разобранная ссылка: площадка, ключ дубля и нормализованный адрес."""

    site: str
    key: str
    url: str


@dataclass(frozen=True, slots=True)
class _Parts:
    host: str
    path: str
    query: list[tuple[str, str]]


def is_url(target: str) -> bool:
    """Похоже ли на ссылку (иначе вызывающий считает это путём к файлу)."""
    t = target.strip().lower()
    return t.startswith(("http://", "https://")) or "://" in t


def file_key(sha256: str) -> str:
    """Ключ файла по его sha256 (хеш считает вызывающий: в ядре нет чтения файлов)."""
    sha = sha256.lower()
    if not _SHA256.match(sha):
        raise MTError(BAD_REQUEST, "sha256 файла — 64 шестнадцатеричных знака")
    return f"file:{sha}"


def parse(target: str, extra_hosts: Iterable[str] = ()) -> Link:
    """Нормализует ссылку и строит ключ дубля. `extra_hosts` — разрешённые владельцем домены сверх списка."""
    parts = _split(target.strip())
    site = _site(parts.host, extra_hosts)
    if site == "youtube":
        vid = _youtube_id(parts)
        return Link(site, f"youtube:{vid}", f"https://www.youtube.com/watch?v={vid}")
    if site == "rutube":
        rid = _rutube_id(parts)
        if rid:
            return Link(site, f"rutube:{rid}", f"https://rutube.ru/video/{rid}/")
    elif site == "vk":
        vk = _vk_id(parts)
        if vk:
            return Link(site, f"vk:{vk}", f"https://vk.com/video{vk}")
    elif site == "instagram":
        code = _instagram_code(parts)
        if code:
            return Link(site, f"instagram:{code}", f"https://www.instagram.com/reel/{code}/")
    elif site == "tiktok":
        found = _tiktok_id(parts)
        if found:
            user, tid = found
            return Link(site, f"tiktok:{tid}", f"https://www.tiktok.com/@{user}/video/{tid}")
    url = _normalized(parts)
    return Link(site, f"url:{url}", url)


def site_of(url: str) -> str:
    """Площадка ссылки — имя из `SITES` или `other`, без проверки белого списка: её делает `parse` при `add`, а
    здесь площадка нужна, чтобы выбрать, кто скачивает."""
    host = _split(url.strip()).host
    for site, domains in SITES.items():
        if _host_in(host, domains):
            return site
    return "other"


def key_supported(key: str) -> bool:
    """Строит ли `parse`/`file_key` ключи такого вида; `False` — запись прежней версии с убранной площадкой."""
    return key.partition(":")[0] in KEY_KINDS


def result_folder_name(date: str, title: str) -> str:
    """Имя папки результата `<ГГГГ-ММ-ДД>_<название>`: без `/`, `:` и управляющих знаков, до 80 знаков."""
    clean = re.sub(r"[\x00-\x1f/\\:*?\"<>|]+", " ", title)
    clean = re.sub(r"\s+", " ", clean).strip(" .")[:80].strip(" .")
    return f"{date}_{clean or 'без названия'}"


def _split(target: str) -> _Parts:
    m = _URL.match(target)
    if not m:
        raise MTError(BAD_REQUEST, f"не ссылка http(s): {target[:200]}")
    host = m["host"].lower().rsplit("@", 1)[-1]
    host = re.sub(r":\d+$", "", host).rstrip(".")
    if not host:
        raise MTError(BAD_REQUEST, "в ссылке нет адреса сайта")
    query: list[tuple[str, str]] = []
    for item in (m["query"] or "").split("&"):
        if item:
            k, _, v = item.partition("=")
            query.append((k, v))
    path = re.sub(r"/{2,}", "/", m["path"] or "/")
    return _Parts(host, path, query)


def _host_in(host: str, domains: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _site(host: str, extra_hosts: Iterable[str]) -> str:
    for site, domains in SITES.items():
        if _host_in(host, domains):
            return site
    extra = [h.lower().strip(".") for h in extra_hosts if h.strip(".")]
    if _host_in(host, extra):
        return "other"
    raise MTError(NOT_ALLOWED, f"площадки {host} нет в белом списке")


def _param(parts: _Parts, name: str) -> str | None:
    for k, v in parts.query:
        if k == name:
            return v
    return None


def _segments(path: str) -> list[str]:
    return [s for s in path.split("/") if s]


def _youtube_id(parts: _Parts) -> str:
    seg = _segments(parts.path)
    candidate: str | None = None
    if parts.host.endswith("youtu.be"):
        candidate = seg[0] if seg else None
    elif seg[:1] == ["watch"]:
        candidate = _param(parts, "v")
    elif len(seg) >= 2 and seg[0] in {"shorts", "live", "embed", "v", "e"}:
        candidate = seg[1]
    if candidate is None or not _YT_ID.match(candidate):
        raise MTError(BAD_REQUEST, "в ссылке YouTube нет id ролика")
    return candidate


def _rutube_id(parts: _Parts) -> str | None:
    for s in _segments(parts.path):
        if _RUTUBE_ID.match(s.lower()):
            return s.lower()
    return None


def _vk_id(parts: _Parts) -> str | None:
    for text in (_param(parts, "z") or "", parts.path):
        m = _VK_ID.search(text)
        if m:
            return m[1]
    return None


def _instagram_code(parts: _Parts) -> str | None:
    """Код ролика или поста: `/reel/<код>`, `/reels/`, `/p/`, `/tv/`, в том числе после имени автора."""
    seg = _segments(parts.path)
    for i, s in enumerate(seg[:-1]):
        if s.lower() in _IG_KINDS and _IG_CODE.match(seg[i + 1]):
            return seg[i + 1]
    return None


def _tiktok_id(parts: _Parts) -> tuple[str, str] | None:
    """Автор и id ролика из `/@<автор>/video/<id>`; у `/video/<id>` без автора — `_` (TikTok сам перенаправит).
    Короткие ссылки vm./vt.tiktok.com id не содержат: их разворачивает yt-dlp, ключ — по ссылке."""
    seg = _segments(parts.path)
    for i, s in enumerate(seg[:-1]):
        if s == "video" and _TIKTOK_ID.match(seg[i + 1]):
            user = seg[i - 1][1:] if i > 0 and seg[i - 1].startswith("@") and len(seg[i - 1]) > 1 else "_"
            return user, seg[i + 1]
    return None


def _normalized(parts: _Parts) -> str:
    host = parts.host.removeprefix("www.")
    path = parts.path.rstrip("/") or "/"
    query = sorted((k, v) for k, v in parts.query if not _TRACKING.match(k))
    q = "&".join(f"{k}={v}" if v else k for k, v in query)
    return f"https://{host}{path}" + (f"?{q}" if q else "")
