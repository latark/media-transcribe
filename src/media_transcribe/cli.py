"""Команда `media-transcribe` (docs/architecture.md, «CLI»)."""

import sys

from . import __version__


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["--version"]:
        print(__version__)
        return 0
    print("media-transcribe: команды появятся по плану docs/architecture.md", file=sys.stderr)
    return 2
