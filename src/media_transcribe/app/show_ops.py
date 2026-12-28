"""Операция `show` (docs/reference/protocol.md): сведения о папке результата задания или записи реестра.

Только чтение: ни базы, ни файлов служба не меняет. Папку читаем с диска каждый раз — приложение и агенты видят
то, что лежит сейчас (папку могли переименовать или удалить).
"""

from pathlib import Path
from typing import cast

from ..core import quality, transcript
from ..core.errors import MTError
from ..core.jobs import JSON
from . import jobfiles as F


def result_view(d: Path, lang: str | None = None) -> JSON | None:
    """Что лежит в папке результата `d`: пути файлов (нет файла — `null`), число кадров, сведения из `meta.json`
    и подписи спикеров из `words.json`. Папки нет — `None`. `lang` — язык подписей, иначе из `meta.json`.
    `engine` — чем получен текст (`krisp`, `parakeet`, `gigaam`, `subtitles`; из `words.json`), `engine_fallback` —
    почему расшифровано на Mac, а не в Krisp (`{"from", "reason", "message", ...}`; не было подмены — `null`),
    `model_fallback` — какая модель заменена посреди задания и почему (`{"from", "reason", ...}`; иначе `null`),
    `gaps` — промежутки без слов из `quality.json` (`[{"start", "end", "speech_seconds"}]`; нет — пустой список),
    `warnings` — потерянная речь, которую стоит проверить (`quality.warnings_of`), `refilled` — что дорасшифровано на
    Mac (`[{"start", "end", "words", "model"}]`)."""

    if not d.is_dir():
        return None
    meta = _read(d / "meta.json")
    slides = d / "slides"
    frames = [p for p in slides.iterdir() if p.is_file()] if slides.is_dir() else []
    speakers: JSON = {}
    words: JSON = {}
    if (d / "words.json").is_file():
        words = _read(d / "words.json")
        speakers = dict(transcript.speaker_labels(words, lang or meta.get("lang") or meta.get("language")))
    report = _read(d / "quality.json")
    gaps, refilled = report.get("gaps"), report.get("refilled")
    source = meta.get("source")
    link = cast(JSON, source).get("url") if isinstance(source, dict) else None
    return {
        "out_dir": str(d),
        "transcript": _file(d / "transcript.md"),
        "words": _file(d / "words.json"),
        "meta": _file(d / "meta.json"),
        "slides": str(slides) if frames else None,
        "slides_count": len(frames),
        "title": _text(meta.get("title")),
        "duration": F.num(meta.get("duration")),
        "language": _text(meta.get("lang")) or _text(meta.get("language")),
        "upload_date": _text(meta.get("upload_date")),
        "channel": _text(meta.get("channel")),
        "source_url": _text(link),
        "speakers": speakers,
        "engine": _text(words.get("engine")),
        "engine_fallback": fallback if isinstance(fallback := meta.get("engine_fallback"), dict) else None,
        "model_fallback": swap if isinstance(swap := meta.get("model_fallback"), dict) else None,
        "gaps": _objects(gaps),
        "warnings": quality.warnings_of(report),
        "refilled": _objects(refilled),
    }


def _objects(v: object) -> list[object]:
    return [g for g in cast(list[object], v) if isinstance(g, dict)] if isinstance(v, list) else []


def _file(p: Path) -> str | None:
    return str(p) if p.is_file() else None


def _text(v: object) -> str | None:
    return v if isinstance(v, str) and v else None


def _read(p: Path) -> JSON:
    """JSON-файл папки; нет, битый или не объект — пустой: пути и сведения остальных файлов всё равно полезны."""
    try:
        return F.read_json_or_empty(p)
    except OSError, ValueError, MTError:
        return {}
