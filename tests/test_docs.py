"""Стражи документации: справка по командам не расходится с argparse, команды и флаги в текстах существуют,
относительные ссылки ведут на файлы, коды выхода в таблице совпадают с кодом, описание навыка в пределе.
Сети нет: проверяются только файлы репозитория."""

# pyright: reportPrivateUsage=false

import argparse
import importlib.util
import re
from pathlib import Path
from types import ModuleType

import pytest

from media_transcribe import cli

ROOT = Path(__file__).resolve().parents[1]
DOCS = [ROOT / "README.md", ROOT / "AGENTS.md", *sorted((ROOT / "docs").rglob("*.md"))]
SKILL = ROOT / "skills" / "media-transcribe" / "SKILL.md"
# Команды проверяются во всех документах и в навыке. Исключение — improvements.md: это предложения, в них нарочно
# названы команды и ключи, которых ещё нет (`uninstall --purge`, `install --agent`). Справка cli.md — из парсера.
SKIPPED = {ROOT / "docs" / "improvements.md", ROOT / "docs" / "reference" / "cli.md"}
TEXTS = [*(p for p in DOCS if p not in SKIPPED), SKILL]
SKILL_DESCRIPTION_MAX = 1024


def _gen() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gen_cli_ref", ROOT / "tools" / "gen-cli-ref.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_reference_matches_argparse() -> None:
    expected = _gen().render()
    actual = (ROOT / "docs" / "reference" / "cli.md").read_text(encoding="utf-8")
    assert actual == expected, "docs/reference/cli.md разошёлся с парсером: запустите `make docs`"


def test_cli_reference_does_not_depend_on_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    gen = _gen()
    base = gen.render()
    monkeypatch.setenv("COLUMNS", "40")
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert gen.render() == base


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType, reportUnknownMemberType]
    return {}


def _options(parser: argparse.ArgumentParser) -> set[str]:
    return {opt for action in parser._actions for opt in action.option_strings}


# Команда в тексте: после `media-transcribe` — слово-подкоманда. Перед ним не буква, не `/`, не кавычка и не точка:
# так пути (`Application Support/media-transcribe`) и имя сертификата («media-transcribe dev») не принимаются.
_CMD = re.compile(r"(?<![\w/.\"«'-])media-transcribe[ \t]+([a-z][a-z-]*)(?:[ \t]+([a-z][a-z-]*))?([^\n`|&;#]*)")
_FENCE = re.compile(r"^```.*?^```", re.DOTALL | re.MULTILINE)
_INLINE = re.compile(r"`([^`\n]+)`")


def _code_spans(text: str) -> list[str]:
    """Куски кода: блоки ``` и строчные `…` (строки блока остаются строками)."""
    fenced = [m.group(0) for m in _FENCE.finditer(text)]
    rest = _FENCE.sub("", text)
    return [*fenced, *(m.group(1) for m in _INLINE.finditer(rest))]


def commands_in(text: str) -> list[tuple[str, str | None, str]]:
    """(подкоманда, вторая подкоманда или None, хвост строки) для каждой `media-transcribe <слово>` в коде."""
    return [(m.group(1), m.group(2), m.group(3)) for span in _code_spans(text) for m in _CMD.finditer(span)]


def command_problems(text: str) -> list[str]:
    """Команды и флаги из кода в тексте, которых нет в парсере."""
    top = _subparsers(cli.build_parser())
    bad: list[str] = []
    for name, second, tail in commands_in(text):
        if name not in top:
            bad.append(f"media-transcribe {name}: такой команды нет")
            continue
        parser = top[name]
        nested = _subparsers(parser)
        if nested:
            if second not in nested:
                bad.append(f"media-transcribe {name} {second}: такой подкоманды нет")
                continue
            parser = nested[second]
        known = _options(parser) | {"--json"}
        bad.extend(
            f"media-transcribe {name}: флага {flag} нет"
            for flag in re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", tail)
            if flag not in known
        )
    return bad


@pytest.mark.parametrize("path", TEXTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_documented_commands_exist(path: Path) -> None:
    bad = command_problems(path.read_text(encoding="utf-8"))
    assert not bad, f"{path.relative_to(ROOT)}: " + "; ".join(bad)


def test_command_finder_sees_commands_and_ignores_paths() -> None:
    text = (
        "Запуск: `media-transcribe add <ссылка> --wait`\n```\nuv run media-transcribe krisp probe --create\n```\n"
        'Папка `~/Library/Application Support/media-transcribe` и сертификат `"media-transcribe dev"`.\n'
    )
    assert commands_in(text) == [
        ("krisp", "probe", " --create"),
        ("add", None, " <ссылка> --wait"),
    ]


def test_command_checker_catches_unknown_command_subcommand_and_flag() -> None:
    assert command_problems("`media-transcribe add x --wait --json` `media-transcribe krisp space`") == []
    assert command_problems("`media-transcribe bootstrap`") == ["media-transcribe bootstrap: такой команды нет"]
    assert command_problems("`media-transcribe krisp nope`") == ["media-transcribe krisp nope: такой подкоманды нет"]
    assert command_problems("`media-transcribe add x --nope`") == ["media-transcribe add: флага --nope нет"]


_LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")


@pytest.mark.parametrize("path", DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_relative_links_exist(path: Path) -> None:
    missing: list[str] = []
    text = _FENCE.sub("", path.read_text(encoding="utf-8"))
    for target in _LINK.findall(text):
        if re.match(r"[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
            continue
        file_part = target.split("#", 1)[0]
        if file_part and not (path.parent / file_part).exists():
            missing.append(target)
    assert not missing, f"{path.relative_to(ROOT)}: ссылки на несуществующие файлы: {missing}"


def test_link_checker_catches_missing_file(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("", encoding="utf-8")
    text = "[ok](a.md) [нет](b.md#x)"
    targets = [t for t in _LINK.findall(text) if t.split("#", 1)[0]]
    assert [t for t in targets if not (tmp_path / t.split("#", 1)[0]).exists()] == ["b.md#x"]


def test_exit_code_table_matches_cli() -> None:
    """Таблица кодов выхода живёт в docs/usage.md («Для агентов»): коды — те же, что в cli.py."""
    usage = (ROOT / "docs" / "usage.md").read_text(encoding="utf-8")
    codes = {int(m) for m in re.findall(r"^\| (\d) \|", usage, re.MULTILINE)}
    in_code = {
        0,
        cli.EXIT_ERROR,
        cli.EXIT_USAGE,
        cli.EXIT_NOT_RUNNING,
        cli.EXIT_ALREADY,
        cli.EXIT_JOB_FAILED,
        cli.EXIT_WAIT_TIMEOUT,
        cli.EXIT_DOCTOR_FAIL,
    }
    assert codes == in_code


def test_skill_description_fits_limit() -> None:
    text = SKILL.read_text(encoding="utf-8")
    m = re.search(r"^description: (.+)$", text, re.MULTILINE)
    assert m is not None
    assert len(m.group(1)) <= SKILL_DESCRIPTION_MAX
