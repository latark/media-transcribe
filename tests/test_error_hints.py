"""Подсказки в JSON-ошибках CLI (core/error_hints.py): таблица «код → hint, retryable» и страж полноты.

Страж читает исходники (`ast`): любой код ошибки, который CLI или служба могут выдать, обязан быть в `HINTS`.
"""

import ast
import json
from pathlib import Path
from typing import Any

import pytest
from fakes import Fakes
from test_cli import Background

from media_transcribe import cli
from media_transcribe.cli import EXIT_ERROR, EXIT_JOB_FAILED, EXIT_NOT_RUNNING, EXIT_USAGE, main
from media_transcribe.core import error_hints as H
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError

SRC = Path(__file__).resolve().parent.parent / "src" / "media_transcribe"
URL = "https://youtu.be/AbCdEfGhI_-"
CODE = "[A-Z][A-Z_]+"


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _constant_codes(path: Path) -> set[str]:
    """Строковые константы модуля, у которых значение равно имени (`NOT_FOUND: Final = "NOT_FOUND"`)."""
    return {
        node.target.id
        for node in _tree(path).body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and isinstance(node.value, ast.Constant)
        and node.value.value == node.target.id
    }


def _literal_codes(tree: ast.AST) -> set[str]:
    """Коды-литералы в вызове `MTError("КОД", …)`, `_fail(args, "КОД", …)` и в словаре `{"code": "КОД"}`."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            index = {"MTError": 0, "_fail": 1, "error_object": 0}.get(name)
            if index is not None and len(node.args) > index:
                arg = node.args[index]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    found.add(arg.value)
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=True):
                is_code = isinstance(k, ast.Constant) and k.value == "code"
                if is_code and isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value.isupper():
                    found.add(v.value)
    return found


def _all_codes_in_src() -> set[str]:
    codes = _constant_codes(SRC / "core" / "errors.py") | _constant_codes(SRC / "core" / "error_hints.py")
    for path in SRC.rglob("*.py"):
        codes |= _literal_codes(_tree(path))
    return codes


def test_every_code_in_src_has_a_hint() -> None:
    """Страж: новый код (константа протокола или литерал в CLI) без строки в таблице — красный тест."""
    codes = _all_codes_in_src()
    assert {
        "USAGE",
        "NOT_RUNNING",
        "TIMEOUT",
        "CONNECTION",
        "NOT_ALLOWED",
        "NOT_FOUND",
        "VERSION",
        "UNSUPPORTED",
    } <= codes
    missing = sorted(codes - set(H.HINTS))
    assert missing == [], f"нет подсказки в core/error_hints.py: {missing}"


def test_job_codes_cover_every_stop_outcome() -> None:
    """`JOB_<исход>` строится в CLI по f-строке: сверяем с исходами, которые она может получить."""
    outcomes = {*cli._STOPPED, "needs_decision"}  # pyright: ignore[reportPrivateUsage]
    for outcome in outcomes:
        assert f"JOB_{outcome.upper()}" in H.HINTS


def test_table_has_no_stale_codes_and_every_row_is_complete() -> None:
    for code, row in H.HINTS.items():
        assert code in _all_codes_in_src() | {f"JOB_{o.upper()}" for o in (*cli._STOPPED, "needs_decision")}, code  # pyright: ignore[reportPrivateUsage]
        assert row.hint.endswith(".") and len(row.hint) > 15, code  # одна фраза с точкой
        assert isinstance(row.retryable, bool)


def test_not_running_points_to_doctor_and_retry_flags() -> None:
    assert "media-transcribe doctor" in H.HINTS["NOT_RUNNING"].hint
    assert H.HINTS["NOT_RUNNING"].retryable is False
    assert H.HINTS["TIMEOUT"].retryable and H.HINTS["CONNECTION"].retryable and H.HINTS[E.NETWORK].retryable
    assert not any(H.HINTS[c].retryable for c in (E.NOT_FOUND, E.NOT_ALLOWED, E.VERSION, E.UNSUPPORTED, "USAGE"))


def test_unknown_code_has_null_hint_and_is_not_retryable() -> None:
    assert H.error_object("SOMETHING_NEW", "м") == {"code": "SOMETHING_NEW", "message": "м", "hint": None,
                                                   "retryable": False}  # fmt: skip
    assert list(H.error_object(E.NETWORK, "м")) == ["code", "message", "hint", "retryable"]


@pytest.mark.parametrize("url", ["https://t.me/chan/1", "HTTPS://Telegram.me/chan/1?single", "https://www.t.me/chan/1"])
def test_messenger_link_gets_download_separately_hint(url: str) -> None:
    got = H.error_object(E.NOT_ALLOWED, "нет в списке", url)
    assert "навыком telegram-read" in str(got["hint"]) and "media-transcribe add <файл>" in str(got["hint"])
    assert got["retryable"] is False


def test_other_links_keep_generic_hint() -> None:
    generic = H.error_object(E.NOT_ALLOWED, "м", "https://example.org/v")
    assert generic["hint"] == H.HINTS[E.NOT_ALLOWED].hint and "telegram" not in str(generic["hint"])
    assert H.error_object(E.NOT_ALLOWED, "м", "https://nott.me.example/chan/1")["hint"] == generic["hint"]


# --- CLI: вид --json ---


def _json(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(capsys.readouterr().out)
    return data


def test_cli_error_has_hint_retryable_schema_and_old_keys(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status", "--json"]) == EXIT_NOT_RUNNING
    data = _json(capsys)
    assert data["ok"] is False and data["schema"] == 1 and list(data) == ["ok", "error", "schema", "contract"]
    err = data["error"]
    assert err["code"] == "NOT_RUNNING"  # прежние ключи на месте
    assert err["message"].startswith("служба media-transcribe не запущена")
    assert err["hint"] == "Проверьте установку и службу: media-transcribe doctor." and err["retryable"] is False
    with pytest.raises(SystemExit) as e:
        main(["add", "--json"])
    assert e.value.code == EXIT_USAGE
    usage = _json(capsys)
    assert usage["error"]["code"] == "USAGE" and usage["error"]["hint"] and usage["schema"] == 1
    assert main(["add", URL, "--timeout", "5", "--json"]) == EXIT_USAGE
    assert _json(capsys)["error"]["retryable"] is False


def test_cli_timeout_and_connection_are_retryable(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        error: BaseException

        def __init__(self, *a: object, **k: object) -> None:
            pass

        def __enter__(self) -> Broken:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def request(self, *a: object, **k: object) -> dict[str, Any]:
            raise self.error

    monkeypatch.setattr(cli, "Client", Broken)
    for error, code in ((TimeoutError("t"), "TIMEOUT"), (BrokenPipeError(32, "p"), "CONNECTION")):
        Broken.error = error
        assert main(["status", "--json"]) == EXIT_ERROR
        err = _json(capsys)["error"]
        assert err["code"] == code and err["retryable"] is True and err["hint"]
    Broken.error = MTError(E.NETWORK, "обрыв")
    assert main(["status", "--json"]) == EXIT_ERROR
    err = _json(capsys)["error"]
    assert (err["code"], err["retryable"]) == ("NETWORK", True) and "media-transcribe show" in err["hint"]


def test_cli_add_messenger_link_is_not_allowed_with_hint(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Ссылка на пост t.me не принимается: NOT_ALLOWED, код выхода 1, hint — скачать вложение отдельно."""
    with Background(home):
        assert main(["add", "https://t.me/somechannel/42", "--json"]) == EXIT_ERROR
        data = _json(capsys)
        err = data["error"]
        assert err["code"] == "NOT_ALLOWED" and err["retryable"] is False and data["schema"] == 1
        assert err["hint"].startswith("Скачайте вложение поста отдельно (например, навыком telegram-read)")
        assert err["hint"].endswith("media-transcribe add <файл>.")
        assert main(["add", "https://t.me/somechannel/42"]) == EXIT_ERROR  # без --json — прежний текст в stderr
        assert "ошибка NOT_ALLOWED" in capsys.readouterr().err
        assert main(["add", "https://example.org/v", "--json"]) == EXIT_ERROR
        assert "telegram" not in _json(capsys)["error"]["hint"]


def test_cli_success_json_has_schema_and_job_errors_have_hints(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fakes = Fakes()
    fakes.fail["probe"] = [MTError(E.UNAVAILABLE, "запись недоступна")]
    with Background(home, fakes, workers=True):
        assert main(["status", "--json"]) == 0
        ok = _json(capsys)
        assert ok["ok"] is True and ok["schema"] == 1 and ok["contract"] == "1.10"
        assert main(["add", URL, "--wait", "--json"]) == EXIT_JOB_FAILED
        err = _json(capsys)["error"]
        assert err["code"] == "JOB_DEAD" and err["retryable"] is False and "media-transcribe retry" in err["hint"]
