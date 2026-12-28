"""`doctor --updates` (adapters/updates.py): сверка закреплённых версий с PyPI и Hugging Face — без сети, подменой."""

import json
import tomllib
import urllib.error
from pathlib import Path

import pytest

from media_transcribe import cli
from media_transcribe.adapters import asr_setup, updates
from media_transcribe.app.ports import JSON
from media_transcribe.core import local_asr


def fake(
    pypi: dict[str, str], hf: dict[str, str], broken: frozenset[str] = frozenset(), library: str = ""
) -> updates.Fetch:
    def fetch(url: str) -> JSON:
        for name in broken:
            if name in url:
                raise urllib.error.URLError("нет сети")
        if url.startswith("https://pypi.org/pypi/"):
            return {"info": {"version": pypi[url.split("/")[4]]}}
        if url.startswith("https://api.github.com/"):
            return {"sha": library or updates.TINYASR_LIBRARY[1]}
        assert url.startswith("https://huggingface.co/api/models/")
        return {"sha": hf[url.removeprefix("https://huggingface.co/api/models/")]}

    return fetch


def pinned() -> tuple[dict[str, str], dict[str, str]]:
    pypi: dict[str, str] = {}
    for pin in asr_setup.DEPS:
        name, _, version = pin.partition("==")
        pypi[name.split("[", 1)[0]] = version
    hf = dict(local_asr.MODEL_REPOS.values())
    return pypi, hf


def test_all_current() -> None:
    pypi, hf = pinned()
    found = updates.check(fake(pypi, hf))
    assert len(found) == len(asr_setup.DEPS) + len(local_asr.MODEL_REPOS) + 1  # и библиотека TinyASR
    assert {u.status for u in found} == {updates.CURRENT}
    assert "onnx-asr" in {u.name for u in found}  # без «[cpu,hub]»


def test_newer_package_and_model_revision() -> None:
    pypi, hf = pinned()
    pypi["parakeet-mlx"] = "0.10.0"  # 10 > 8 по числу, а не по строке
    repo = local_asr.MODEL_REPOS["parakeet"][0]
    hf[repo] = "f" * 40
    by = {u.name: u for u in updates.check(fake(pypi, hf))}
    assert (by["parakeet-mlx"].status, by["parakeet-mlx"].latest) == (updates.NEWER, "0.10.0")
    model = by[f"parakeet ({repo})"]
    assert (model.status, model.latest) == (updates.NEWER, "f" * 40)
    assert by["onnxruntime"].status == updates.CURRENT
    text = updates.format_updates(list(by.values()))
    assert f"есть новее\tparakeet-mlx {by['parakeet-mlx'].pinned} → 0.10.0" in text
    assert "есть новее 2" in text


def test_older_and_prerelease_on_pypi() -> None:
    pypi, hf = pinned()
    pypi["onnxruntime"] = "1.0.0"  # PyPI отдал старее закреплённой — не «новее»
    pypi["onnx-asr"] = "1.0rc1"  # предварительную не сравнить — отличие от закреплённой называем
    by = {u.name: u for u in updates.check(fake(pypi, hf))}
    assert by["onnxruntime"].status == updates.CURRENT
    assert by["onnx-asr"].status == updates.NEWER


def test_network_failure_is_unknown_and_others_go_on() -> None:
    pypi, hf = pinned()
    found = updates.check(fake(pypi, hf, frozenset({"onnxruntime", "gigaam-v4"})))
    by = {u.name.split(" ", 1)[0]: u for u in found}
    assert by["onnxruntime"].status == updates.UNKNOWN and "URLError" in by["onnxruntime"].reason
    assert by["gigaam"].status == updates.UNKNOWN
    assert by["parakeet-mlx"].status == updates.CURRENT
    assert updates.summary(found)[updates.UNKNOWN] == 2


@pytest.mark.parametrize("answer", [{}, {"info": None}, {"info": {}}])
def test_bad_answer_is_unknown(answer: JSON) -> None:
    def fetch(url: str) -> JSON:
        return answer

    assert {u.status for u in updates.check(fetch)} == {updates.UNKNOWN}


def test_cli_updates_json_exit_zero(capsys: pytest.CaptureFixture[str]) -> None:
    pypi, hf = pinned()
    pypi["onnxruntime"] = "9.0.0"
    args = cli.build_parser().parse_args(["doctor", "--updates", "--json"])
    assert args.updates
    assert cli.run_updates(args, fake(pypi, hf)) == 0  # только отчёт: новее — не сбой
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True and data["summary"][updates.NEWER] == 1
    assert {"kind", "name", "pinned", "latest", "status", "reason"} <= set(data["updates"][0])


def test_newer_library() -> None:
    pypi, hf = pinned()
    found = updates.check(fake(pypi, hf, library="f" * 40))
    assert [(u.kind, u.status) for u in found if u.status != updates.CURRENT] == [("library", updates.NEWER)]


def test_library_pin_matches_cargo() -> None:
    """Коммит библиотеки один: тот, что у копии в `tinyasr-cli/tinyasr/`, и тот, что сверяет `doctor --updates`."""
    cargo = tomllib.loads((Path(__file__).parents[1] / "tinyasr-cli" / "Cargo.toml").read_text(encoding="utf-8"))
    library = Path(__file__).parents[1] / "tinyasr-cli" / cargo["dependencies"]["tinyasr"]["path"]
    assert (library / "COMMIT").read_text(encoding="utf-8").strip() == updates.TINYASR_LIBRARY[1]
    assert cargo["package"]["version"] == local_asr.TINYASR_CLI_VERSION
