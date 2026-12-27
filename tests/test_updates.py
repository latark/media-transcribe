"""`doctor --updates` (adapters/updates.py): сверка закреплённых версий с PyPI и Hugging Face — без сети, подменой."""

import json
import urllib.error

import pytest

from media_transcribe import cli
from media_transcribe.adapters import asr_setup, updates
from media_transcribe.app.ports import JSON
from media_transcribe.core import local_asr


def fake(pypi: dict[str, str], hf: dict[str, str], broken: frozenset[str] = frozenset()) -> updates.Fetch:
    def fetch(url: str) -> JSON:
        for name in broken:
            if name in url:
                raise urllib.error.URLError("нет сети")
        if url.startswith("https://pypi.org/pypi/"):
            return {"info": {"version": pypi[url.split("/")[4]]}}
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
    assert len(found) == len(asr_setup.DEPS) + len(local_asr.MODEL_REPOS)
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
