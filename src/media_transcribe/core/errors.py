"""Исключения пакета: от `MediaError` наследуют все ошибки адаптеров (скачивание, ffprobe, Krisp, сайты)."""


class MediaError(RuntimeError):
    """Базовая ошибка media-transcribe. expert-corpus ловит её под своим именем `AddError`."""
