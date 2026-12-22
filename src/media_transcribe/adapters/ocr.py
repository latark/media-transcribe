"""Текст на кадрах — встроенное распознавание macOS (Apple Vision через `ocrmac`), единственный движок OCR.

Tesseract убран 22.12.2026: на 40 кадрах записей экрана (1280×720, Excalidraw, браузер) Vision прочёл блоки целиком,
Tesseract терял блоки, путал «а»/«о» и давал мусор на кадрах без текста; Vision ещё и быстрее (~140 против ~325 мс
на кадр). Замер и источники: ~/ai/knowledge/inbox/research-2026-12-22-ocr-apple-vision-vs-tesseract.md.
Режим `accurate` (по умолчанию в `ocrmac`), языки — русский, затем английский.
"""

import importlib
from pathlib import Path
from typing import Any

from ..core import errors as E
from ..core.errors import MTError

LANGUAGES = ["ru-RU", "en-US"]
MISSING = "текст с кадров требует ocrmac (Apple Vision, только macOS): uv sync на Mac"


def _module(name: str) -> Any:  # ocrmac и pyobjc без типов
    try:
        return importlib.import_module(name)
    except ImportError:
        raise MTError(E.BAD_REQUEST, MISSING) from None


def ready() -> None:
    """`ocrmac` на месте — до запуска ffmpeg, чтобы не резать кадры впустую."""
    _module("ocrmac.ocrmac")


def macos_ocr(image: Path) -> str:
    """Текст кадра строками сверху вниз; пакета нет — понятная ошибка, а не падение импорта."""
    mod = _module("ocrmac.ocrmac")
    found: list[tuple[str, float, Any]] = mod.OCR(str(image), language_preference=LANGUAGES).recognize()
    return "\n".join(str(row[0]) for row in found)


def languages() -> list[str]:
    """Языки, которые Vision умеет в режиме `accurate` на этом Mac (для doctor)."""
    vision = _module("Vision")
    req = vision.VNRecognizeTextRequest.alloc().init()
    pair: tuple[list[str] | None, object] = req.supportedRecognitionLanguagesAndReturnError_(None)
    return [str(x) for x in pair[0] or []]
