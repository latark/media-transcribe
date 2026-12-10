"""Справка по командам `media-transcribe` → docs/reference/cli.md, из argparse (`cli.build_parser`).

Файл не правят руками: `make docs` (или `uv run python tools/gen-cli-ref.py`) пишет его заново, а
`tests/test_docs.py` падает, если файл разошёлся с парсером. Ширина текста и цвет зафиксированы, чтобы вывод не
зависел от окна терминала.
"""

# pyright: reportPrivateUsage=false

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "docs" / "reference" / "cli.md"
WIDTH = "100"

HEAD = """# Справка по командам media-transcribe

<!-- Файл создан tools/gen-cli-ref.py из argparse — не править руками: make docs. -->

Обзор и примеры — [usage.md](../usage.md). Коды выхода — [там же](../usage.md#для-агентов).
`--json` есть у всех команд, что печатают (кроме `serve`, `install`, `uninstall`).
"""


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType, reportUnknownMemberType]
    return {}


def _walk(parser: argparse.ArgumentParser, path: str, out: list[str]) -> None:
    out.append(f"## {path}\n\n```\n{parser.format_help().rstrip()}\n```\n")
    for name, child in _subparsers(parser).items():
        _walk(child, f"{path} {name}", out)


def render() -> str:
    """Весь файл справки. Ширину и цвет задаёт окружение на время вызова: прежнее возвращается."""
    from media_transcribe.cli import build_parser

    saved = {k: os.environ.get(k) for k in ("COLUMNS", "NO_COLOR", "FORCE_COLOR")}
    os.environ.update(COLUMNS=WIDTH, NO_COLOR="1")
    os.environ.pop("FORCE_COLOR", None)
    try:
        parser = build_parser()
        out = [HEAD]
        _walk(parser, "media-transcribe", out)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return "\n".join(out)


def main() -> int:
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(render(), encoding="utf-8")
    print(f"записано: {TARGET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
