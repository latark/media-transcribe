"""`tools/bootstrap.sh` и `Brewfile`: синтаксис, shellcheck (если есть) и прогон в пустой среде.

Сам bootstrap на живой машине не запускается: прогон идёт с `HOME` во временной папке и `PATH=/usr/bin:/bin` —
ни brew, ни uv там нет, поэтому шаги, что ставят, честно говорят «не ок», а шаг навыка работает с настоящими файлами
во временной папке."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "bootstrap.sh"


def _bootstrap(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), *args], check=False, capture_output=True, text=True, env=env, timeout=60
    )


def test_syntax() -> None:
    subprocess.run(["/bin/bash", "-n", str(SCRIPT)], check=True)


def test_shellcheck_when_available() -> None:
    exe = shutil.which("shellcheck")
    if exe is None:
        pytest.skip("shellcheck не установлен")
    subprocess.run([exe, str(SCRIPT), str(ROOT / "tools" / "make-signing-identity.sh")], check=True)


def test_strict_mode_and_braced_variables() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    # `$VAR` без фигурных скобок: рядом с кириллицей bash читает следующие байты как часть имени
    bare = re.findall(r"\$[A-Za-z_]\w*", re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE))
    assert bare == [], bare


def test_brewfile_lists_install_md_programs() -> None:
    brewfile = (ROOT / "Brewfile").read_text(encoding="utf-8")
    formulas = set(re.findall(r'^brew "([^"]+)"', brewfile, flags=re.MULTILINE))
    assert {"ffmpeg", "deno", "uv"} <= formulas
    assert not {"tesseract", "tesseract-lang"} & formulas  # текст с кадров — Apple Vision (adapters/ocr.py)
    assert "tg-read" not in formulas
    install_md = (ROOT / "docs" / "install.md").read_text(encoding="utf-8")
    line = next(ln for ln in install_md.splitlines() if ln.startswith("brew install "))
    assert set(line.split()[2:]) <= formulas  # шаг 1 install.md — подмножество Brewfile


def test_unknown_argument_exits_2(tmp_path: Path) -> None:
    done = _bootstrap(tmp_path, "--nope")
    assert done.returncode == 2
    assert "неизвестный аргумент" in done.stderr


def test_help_exits_0(tmp_path: Path) -> None:
    done = _bootstrap(tmp_path, "--help")
    assert done.returncode == 0
    assert "--no-app" in done.stdout


def test_no_brew_is_clear_error_and_exit_1(tmp_path: Path) -> None:
    done = _bootstrap(tmp_path, "--no-app")
    assert done.returncode == 1
    assert "не ок: Homebrew: brew не найден" in done.stderr
    assert "пропущено: сертификат и приложение: --no-app" in done.stdout
    assert "Остаётся сделать руками" in done.stdout
    assert "docs/install.md#5-мост" in done.stdout
    assert not (tmp_path / "Applications").exists()  # --no-app: приложение не копируется


def test_skill_link_created_then_skipped(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    link = tmp_path / ".claude/skills/media-transcribe"
    first = _bootstrap(tmp_path, "--no-app")
    assert link.is_symlink()
    assert link.resolve() == (ROOT / "skills/media-transcribe").resolve()
    assert f"ок: навык: ссылка {link}" in first.stdout
    second = _bootstrap(tmp_path, "--no-app")
    assert "пропущено: навык: ссылка" in second.stdout


def test_skill_directory_is_left_alone(tmp_path: Path) -> None:
    folder = tmp_path / ".claude/skills/media-transcribe"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("свой навык")
    done = _bootstrap(tmp_path, "--no-app")
    assert not folder.is_symlink()
    assert (folder / "SKILL.md").read_text() == "свой навык"
    assert "а не ссылка; не трогаю" in done.stderr


def test_skill_skipped_without_claude_dir(tmp_path: Path) -> None:
    done = _bootstrap(tmp_path, "--no-app")
    assert "пропущено: навык: нет ~/.claude" in done.stdout
    assert not (tmp_path / ".claude").exists()


def test_foreign_skill_link_not_replaced(tmp_path: Path) -> None:
    link = tmp_path / ".claude/skills/media-transcribe"
    link.parent.mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    link.symlink_to(other)
    done = _bootstrap(tmp_path, "--no-app")
    assert link.readlink() == other
    assert "ссылка на другое место" in done.stderr


def test_app_only_branch_ends_before_other_steps() -> None:
    """`--app-only` (его зовёт `update`): только сертификат и приложение. Запуском не проверяется — это сборка Swift."""
    text = SCRIPT.read_text(encoding="utf-8")
    branch = text[text.index('if [[ "${APP_ONLY}" == "1" ]]; then') :]
    body = branch[: branch.index("\nfi\n")]
    assert body.split()[-4:] == ["step_cert", "step_app", "exit", '"${FAILED}"']
    assert text.index(body) < text.index("\nstep_brew\n")
