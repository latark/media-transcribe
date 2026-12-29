"""Версии и релизы программы (ADR 0012): тег `vX.Y.Z` = опубликованный релиз. Только правила, без сети."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, cast

REPO: Final = "latark/media-transcribe"
RELEASES_URL: Final = f"https://api.github.com/repos/{REPO}/releases?per_page=30"
CHECK_EVERY: Final = 24 * 60 * 60.0  # служба спрашивает о новой версии раз в сутки, с
CHECK_RETRY: Final = 6 * 60 * 60.0  # после неудачи — раньше

_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")

type Version = tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class Release:
    version: str  # без «v»
    tag: str
    url: str  # страница релиза: что изменилось


def parse(version: str) -> Version | None:
    """`0.2.0` или `v0.2.0`; прочее (предварительные, чужие теги вроде `tinyasr-cli-v0.1.0`) — None."""
    m = _TAG.fullmatch(version if version.startswith("v") else f"v{version}")
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def newer(candidate: str, current: str) -> bool:
    a, b = parse(candidate), parse(current)
    return a is not None and b is not None and a > b


def newest(releases: Sequence[object]) -> Release | None:
    """Старшая версия из ответа GitHub `releases`: без черновиков, предварительных и тегов не вида `vX.Y.Z`.
    Отметка «Latest» на GitHub не используется: в репозитории есть и релизы `tinyasr-cli-v*`."""
    best: tuple[Version, Release] | None = None
    for item in releases:
        if not isinstance(item, Mapping):
            continue
        r = cast(Mapping[str, object], item)
        tag = r.get("tag_name")
        if not isinstance(tag, str) or not tag.startswith("v") or r.get("draft") or r.get("prerelease"):
            continue
        v = parse(tag)
        if v is None or (best is not None and v <= best[0]):
            continue
        url = r.get("html_url")
        link = url if isinstance(url, str) and url.startswith("https://github.com/") else ""
        best = (v, Release(tag[1:], tag, link or f"https://github.com/{REPO}/releases/tag/{tag}"))
    return best[1] if best else None
