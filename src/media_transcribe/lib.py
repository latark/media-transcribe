"""Публичный API для expert-corpus (docs/architecture.md, «Библиотека»).

Синхронные функции без очереди; поведение — как у прежних функций expert-corpus (шаг выноса 2). Ошибки —
`MediaError` и наследники (`ProbeError`, `krisp.KrispError`, `sites.SiteError`).
"""

from .adapters import krisp_api as krisp
from .adapters import lock, sites
from .adapters.ffmpeg import (
    FORMATS,
    KRISP_CHUNK,
    MAX_BYTES,
    MAX_SECONDS,
    ProbeError,
    duration,
    has_video,
    make_audio,
    make_slides,
    probe,
)
from .adapters.files import sha256
from .adapters.sites import download_via_site
from .adapters.telegram import download_telegram
from .adapters.ytdlp import download_video, norm_title, rutube_mirror, same_length, youtube_meta, youtube_title
from .core.errors import MediaError

__all__ = [
    "FORMATS",
    "KRISP_CHUNK",
    "MAX_BYTES",
    "MAX_SECONDS",
    "MediaError",
    "ProbeError",
    "download_telegram",
    "download_via_site",
    "download_video",
    "duration",
    "has_video",
    "krisp",
    "lock",
    "make_audio",
    "make_slides",
    "norm_title",
    "probe",
    "rutube_mirror",
    "same_length",
    "sha256",
    "sites",
    "youtube_meta",
    "youtube_title",
]
