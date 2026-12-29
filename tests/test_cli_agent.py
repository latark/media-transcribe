"""CLI для агентов: `add --wait`, `show`, `--json` у всех команд, коды выхода 5 и 6 (README, «Для агентов»).

Служба — настоящая (`Service` и сокет в потоке теста), порты — подделки: ни сети, ни Krisp.
"""

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from fakes import Fakes
from test_cli import MEETING, Background, Ops

from media_transcribe import cli
from media_transcribe.adapters import asr_setup
from media_transcribe.adapters.socket_client import Client
from media_transcribe.app import show_ops
from media_transcribe.cli import (
    EXIT_ALREADY,
    EXIT_ERROR,
    EXIT_JOB_FAILED,
    EXIT_NOT_RUNNING,
    EXIT_USAGE,
    EXIT_WAIT_TIMEOUT,
    main,
)
from media_transcribe.core import errors as E
from media_transcribe.core import jobkey
from media_transcribe.core.errors import MTError

URL = "https://youtu.be/AbCdEfGhI_-"


def run_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    """Команда с `--json`: код выхода и ровно один JSON-объект в stdout."""
    code = main([*argv, "--json"])
    out = capsys.readouterr().out
    data: dict[str, Any] = json.loads(out)  # не JSON или два объекта — тест падает здесь
    assert isinstance(data, dict)
    assert data["ok"] is (code in (0, EXIT_ALREADY))  # 4 — не сбой: запись уже есть
    return code, data


def hold_until_add(monkeypatch: pytest.MonkeyPatch, fakes: Fakes) -> None:
    """Задание не дойдёт до `done`, пока служба не ответила на следующий `add`: иначе под нагрузкой оно успевает
    кончиться раньше, и `add --wait` выходит с кодом 4 «уже расшифровано»."""
    gate = fakes.hold.setdefault("words", threading.Event())
    real = Client.request

    def spy(self: Client, op: str, args: dict[str, Any] | None = None) -> Any:
        res = real(self, op, args)
        if op == "add":
            gate.set()
        return res

    monkeypatch.setattr(Client, "request", spy)


def test_add_wait_done_prints_folder_and_progress(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home, workers=True):
        assert main(["add", URL, "--frames", "none", "--wait", "--timeout", "30"]) == 0
        cap = capsys.readouterr()
        folder = Path(cap.out.strip())  # в stdout только путь
        assert folder.is_dir() and (folder / "transcript.md").is_file()
        assert "в очереди" in cap.err and "[1]" in cap.err  # ход — в stderr
        # Готовое — повтор не ставится: код 4, путь в stdout, как у обычного add.
        assert main(["add", URL, "--frames", "none", "--wait"]) == EXIT_ALREADY
        assert str(folder) in capsys.readouterr().out


def test_add_wait_uses_events_not_polling(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops: list[str] = []
    real = Client.request

    def spy(self: Client, op: str, args: dict[str, Any] | None = None) -> Any:
        ops.append(op)
        return real(self, op, args)

    monkeypatch.setattr(Client, "request", spy)
    with Background(home, Fakes(sleep=0.05), workers=True):
        assert main(["add", URL, "--frames", "none", "--wait"]) == 0
    # hello, subscribe (до add), add, один снимок status — и дальше только чтение событий
    assert ops == ["hello", "subscribe", "add", "status"]


def test_add_wait_json_done_and_already(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home, workers=True):
        code, data = run_json(["add", URL, "--frames", "none", "--wait"], capsys)
        assert code == 0 and data["status"] == "done"
        assert data["job"]["state"] == "done" and Path(data["out_dir"]).is_dir()
        code, again = run_json(["add", URL, "--frames", "none", "--wait"], capsys)
        assert code == EXIT_ALREADY
        assert again["status"] == "already" and again["out_dir"] == data["out_dir"]
        assert again["already"]["key"] == "youtube:AbCdEfGhI_-"


def test_add_wait_dead_job_exit_5(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fakes = Fakes()
    fakes.fail["probe"] = [MTError(E.UNAVAILABLE, "запись недоступна")]
    with Background(home, fakes, workers=True):
        assert main(["add", URL, "--wait"]) == EXIT_JOB_FAILED
        err = capsys.readouterr().err
        assert "dead" in err and "UNAVAILABLE" in err
        fakes.fail["probe"] = [MTError(E.UNAVAILABLE, "ещё раз")]
        code = main(["add", "https://youtu.be/BbCdEfGhI_-", "--wait", "--json"])
        data = json.loads(capsys.readouterr().out)
        assert code == EXIT_JOB_FAILED
        assert data["ok"] is False and data["status"] == "dead"
        assert data["error"]["code"] == "JOB_DEAD" and data["job"]["error"]["code"] == "UNAVAILABLE"


def test_add_wait_timeout_exit_6_keeps_job_running(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes = Fakes(sleep=0.15)
    fakes.hold["words"] = threading.Event()
    with Background(home, fakes, workers=True):
        assert main(["add", URL, "--frames", "none", "--wait", "--timeout", "0.2"]) == EXIT_WAIT_TIMEOUT
        err = capsys.readouterr().err
        assert "продолжает идти" in err and "media-transcribe show 1" in err
        # Задание не отменено: оно в работе, а повторное ожидание подхватывает то же задание и дожидается готового.
        assert main(["status", "--json"]) == 0
        job = json.loads(capsys.readouterr().out)["jobs"][0]
        assert job["state"] != "cancelled"
        hold_until_add(monkeypatch, fakes)
        code, data = run_json(["add", URL, "--frames", "none", "--wait"], capsys)
        assert code == 0 and data["job"]["id"] == job["id"] and data["job"]["state"] == "done"


def test_add_wait_timeout_json(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home, Fakes(sleep=0.15), workers=True):
        code = main(["add", URL, "--frames", "none", "--wait", "--timeout", "0.2", "--json"])
        data = json.loads(capsys.readouterr().out)
    assert code == EXIT_WAIT_TIMEOUT
    assert data["ok"] is False and data["status"] == "timeout" and data["error"]["code"] == "WAIT_TIMEOUT"
    assert data["job"]["id"] == 1


def test_timeout_without_wait_is_usage_error(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["add", URL, "--timeout", "5"]) == EXIT_USAGE
    assert "--wait" in capsys.readouterr().err
    assert main(["add", URL, "--timeout", "5", "--json"]) == EXIT_USAGE
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False and data["error"]["code"] == "USAGE"


def test_outcome_and_removed_event() -> None:
    assert cli._outcome({"state": "done"}) == "done"  # pyright: ignore[reportPrivateUsage]
    for state in ("failed", "dead", "cancelled"):
        assert cli._outcome({"state": state}) == state  # pyright: ignore[reportPrivateUsage]
    assert cli._outcome({"state": "paused", "pause_reason": "duplicate"}) == "needs_decision"  # pyright: ignore[reportPrivateUsage]
    for job in ({"state": "paused", "pause_reason": "user"}, {"state": "uploading"}, {"state": "queued"}):
        assert cli._outcome(job) is None  # pyright: ignore[reportPrivateUsage]

    class Events:
        def __init__(self, msgs: list[dict[str, Any]]) -> None:
            self.msgs = msgs

        def settimeout(self, seconds: float | None) -> None:
            self.last = seconds

        def read(self) -> dict[str, Any]:
            return self.msgs.pop(0)

    last = {"id": 7, "state": "uploading", "step_label": "x"}
    events = Events(
        [
            {"event": "queue.updated", "data": {"paused": False}},
            {"event": "job.updated", "data": {"id": 8, "state": "done"}},  # чужое задание
            {"event": "job.removed", "data": {"id": 7}},
        ]
    )
    got = cli._next_update(events, 7, None, last)  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    assert got["state"] == "cancelled" and got["id"] == 7 and events.last is None
    with pytest.raises(TimeoutError):  # срок вышел до чтения
        cli._next_update(events, 7, 0.0, last)  # pyright: ignore[reportPrivateUsage, reportArgumentType]


def test_wait_needs_decision_exit_5(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Похожая запись в реестре (то же название и длительность, другая ссылка): задание ждёт `decide`, ждать нечего."""
    with Background(home, workers=True):
        assert main(["add", URL, "--frames", "none", "--wait"]) == 0
        capsys.readouterr()
        code = main(["add", "https://youtu.be/BbCdEfGhI_-", "--frames", "none", "--wait", "--json"])
        data = json.loads(capsys.readouterr().out)
        assert code == EXIT_JOB_FAILED
        assert data["status"] == "needs_decision" and data["error"]["code"] == "JOB_NEEDS_DECISION"
        assert "decide 2 continue|cancel" in data["error"]["message"]


def test_show_by_id_url_and_file(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    media = home / "rec.mp3"
    media.write_bytes(b"synthetic")
    fakes = Fakes()
    with Background(home, fakes, workers=True):
        assert main(["add", URL, "--frames", "none", "--wait"]) == 0
        folder = capsys.readouterr().out.strip()
        fakes.title = "Другая запись"  # то же название — служба спросила бы про дубль
        assert main(["add", str(media), "--frames", "none", "--wait"]) == 0
        file_folder = capsys.readouterr().out.strip()
        assert main(["show", "1"]) == 0
        text = capsys.readouterr().out
        assert "задание: 1, done" in text and f"папка: {folder}" in text
        assert f"transcript.md: {folder}/transcript.md" in text
        assert "slides/: —" in text and "язык: ru" in text and "длительность: 0:03" in text
        assert "спикеры: 1=Спикер 1" in text
        code, by_url = run_json(["show", "https://www.youtube.com/watch?v=AbCdEfGhI_-"], capsys)
        assert code == 0 and by_url["job"]["id"] == 1 and by_url["result"]["out_dir"] == folder
        assert by_url["result"]["words"] == f"{folder}/words.json" and by_url["registry"]["out_dir"] == folder
        code, by_file = run_json(["show", str(media)], capsys)
        assert code == 0 and by_file["job"]["id"] == 2 and by_file["result"]["out_dir"] == file_folder
        assert by_file["key"].startswith("file:")


def test_show_registry_only_after_forget_and_not_found(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home, workers=True):
        assert main(["add", URL, "--frames", "none", "--wait"]) == 0
        folder = capsys.readouterr().out.strip()
        assert main(["forget", "1"]) == 0
        capsys.readouterr()
        code, data = run_json(["show", URL], capsys)  # задания нет, запись реестра и папка остались
        assert code == 0 and data["job"] is None and data["registry"]["out_dir"] == folder
        assert data["result"]["transcript"] == f"{folder}/transcript.md"
        assert main(["show", "1"]) == EXIT_ERROR  # номера больше нет
        assert "NOT_FOUND" in capsys.readouterr().err
        code, err = run_json(["show", "https://youtu.be/ZzCdEfGhI_-"], capsys)
        assert code == EXIT_ERROR and err["error"]["code"] == "NOT_FOUND"
        code, err = run_json(["show", str(home / "нет.mp3")], capsys)
        assert code == EXIT_ERROR and err["error"]["code"] == "NOT_FOUND"
        code, err = run_json(["show", "https://example.org/v"], capsys)
        assert code == EXIT_ERROR and err["error"]["code"] == "NOT_ALLOWED"


def test_show_queued_job_has_no_result(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home):  # без исполнителей: задание стоит в очереди
        assert main(["add", URL]) == 0
        capsys.readouterr()
        code, data = run_json(["show", "1"], capsys)
        assert code == 0 and data["job"]["state"] == "queued" and data["result"] is None and data["registry"] is None
        assert main(["show", "1"]) == 0
        assert "папка результата: нет" in capsys.readouterr().out


def test_show_op_rejects_bad_arguments(home: Path) -> None:
    with Background(home) as bg, Client(bg.paths.socket) as client:
        for args in ({}, {"job": 1, "target": URL}, {"target": ""}):
            with pytest.raises(MTError) as e:
                client.request("show", args)
            assert e.value.code == E.BAD_REQUEST


def test_json_for_every_command(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ops = Ops()
    fakes = Fakes(krisp=ops)
    with Background(home, fakes, workers=True):
        code, data = run_json(["add", URL, "--frames", "none"], capsys)
        assert code == 0 and data["status"] == "queued" and data["job"]["id"] == 1 and data["existing"] is False
        # дожидаемся готового; служба могла успеть раньше второго `add` — тогда «уже готово»
        assert main(["add", URL, "--frames", "none", "--wait"]) in (0, EXIT_ALREADY)
        capsys.readouterr()
        code, data = run_json(["status"], capsys)
        assert code == 0 and {"queue", "jobs"} <= set(data)
        code, data = run_json(["pause"], capsys)
        assert (code, data["job"], data["action"]) == (0, None, "pause")
        code, data = run_json(["resume"], capsys)
        assert (code, data["action"]) == (0, "resume")
        code, data = run_json(["pause", "1"], capsys)  # готовое задание не ставится на паузу — ошибка тоже JSON
        assert code == EXIT_ERROR and data["error"]["code"] == "BAD_REQUEST"
        code, data = run_json(["speakers", "1"], capsys)
        assert code == 0 and data["job"] == 1 and data["speakers"] == {"1": "Спикер 1"}
        code, data = run_json(["speakers", "1", "1=Анна"], capsys)
        assert code == 0 and data["speakers"] == {"1": "Анна"}
        code, data = run_json(["speakers", "1", "нет-равно"], capsys)
        assert code == EXIT_USAGE and data["error"]["code"] == "USAGE"
        code, data = run_json(["retry", "1"], capsys)
        assert code == EXIT_ERROR and data["error"]["code"] == "BAD_REQUEST"
        code, data = run_json(["decide", "1", "continue"], capsys)
        assert code == EXIT_ERROR and data["error"]["code"] == "BAD_REQUEST"
        code, data = run_json(["settings"], capsys)
        assert code == 0 and "krisp_limit_bytes" in data["settings"]
        assert [s["site"] for s in data["settings"]["known_sites"]] == list(jobkey.SITES)
        code, data = run_json(["settings", "extra_hosts", "example.org"], capsys)
        assert code == 0 and data["settings"]["extra_hosts"] == ["example.org"]
        code, data = run_json(["krisp", "space"], capsys)
        assert code == 0 and data["space"]["meetings"] == 4
        code, data = run_json(["krisp", "probe"], capsys)  # тестовой встречи нет — проба не идёт: код 1
        assert code == EXIT_ERROR and data["probe"]["last_probe"] is None
        code, data = run_json(["krisp", "probe", "--set", MEETING], capsys)
        assert code == 0 and data["probe"]["ok"] is True
        assert main(["pause"]) == 0  # второе задание остаётся в очереди — его и отменяем
        capsys.readouterr()
        run_json(["add", "https://youtu.be/CbCdEfGhI_-", "--frames", "none"], capsys)
        code, data = run_json(["cancel", "2", "--delete-files"], capsys)
        assert (code, data["job"], data["action"]) == (0, 2, "cancel")
        code, data = run_json(["forget", "2"], capsys)
        assert (code, data["job"], data["action"]) == (0, 2, "forget")
        code, data = run_json(["forget", "2"], capsys)  # уже нет
        assert code == EXIT_ERROR and data["error"]["code"] == "NOT_FOUND"


def test_json_decide_and_retry_success(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes = Fakes()
    fakes.fail["probe"] = [MTError(E.UNAVAILABLE, "запись недоступна")]
    with Background(home, fakes, workers=True):
        assert main(["add", URL, "--frames", "none", "--wait"]) == EXIT_JOB_FAILED
        capsys.readouterr()
        code, data = run_json(["retry", "1"], capsys)
        assert (code, data["job"], data["action"]) == (0, 1, "retry")
        hold_until_add(monkeypatch, fakes)
        assert main(["add", URL, "--frames", "none", "--wait"]) == 0  # то же задание дошло до готового
        capsys.readouterr()
        assert main(["add", "https://youtu.be/BbCdEfGhI_-", "--frames", "none", "--wait"]) == EXIT_JOB_FAILED
        capsys.readouterr()
        code, data = run_json(["decide", "2", "continue"], capsys)
        assert (code, data["decision"]) == (0, "continue")


def test_json_errors_without_service_and_bad_usage(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status", "--json"]) == EXIT_NOT_RUNNING
    out = capsys.readouterr()
    data = json.loads(out.out)
    assert data["ok"] is False and data["error"]["code"] == "NOT_RUNNING" and out.err == ""
    with pytest.raises(SystemExit) as e:
        main(["add", "--json"])  # нет цели
    assert e.value.code == EXIT_USAGE
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "USAGE"
    with pytest.raises(SystemExit):
        main(["add"])  # без --json — прежний текст argparse в stderr, stdout пуст
    cap = capsys.readouterr()
    assert cap.out == "" and "usage" in cap.err


def test_json_timeout_and_connection_errors(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        def __init__(self, *a: object, **k: object) -> None:
            pass

        def __enter__(self) -> Broken:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def request(self, *a: object, **k: object) -> dict[str, Any]:
            raise self.error  # type: ignore[attr-defined]

    monkeypatch.setattr(cli, "Client", Broken)
    Broken.error = TimeoutError("t")  # type: ignore[attr-defined]
    assert main(["status", "--json"]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "TIMEOUT"
    Broken.error = BrokenPipeError(32, "Broken pipe")  # type: ignore[attr-defined]
    assert main(["status", "--json"]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONNECTION"


def test_probe_create_json_sends_progress_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    ctx = cli._PrintCtx(to_stderr=True)  # pyright: ignore[reportPrivateUsage]
    ctx.progress(None, "Загружаю")
    ctx.progress(0.5, "Загружаю")  # та же подпись — без повтора
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err == "Загружаю\n"


def test_result_view(tmp_path: Path) -> None:
    assert show_ops.result_view(tmp_path / "нет") is None
    d = tmp_path / "res"
    d.mkdir()
    bare = show_ops.result_view(d)
    assert bare is not None and bare["transcript"] is None and bare["slides"] is None and bare["speakers"] == {}
    (d / "meta.json").write_text('{"title": "Т", "duration": 61.5, "language": "en", "upload_date": "2026-01-02",'
                                 ' "source": {"url": "https://x"}}', encoding="utf-8")  # fmt: skip
    (d / "words.json").write_text("не json", encoding="utf-8")  # битый файл не роняет show
    (d / "transcript.md").write_text("текст", encoding="utf-8")
    (d / "slides").mkdir()
    (d / "slides" / "01.jpg").write_bytes(b"x")
    (d / "slides" / "02.jpg").write_bytes(b"x")
    got = show_ops.result_view(d)
    assert got is not None
    assert got["title"] == "Т" and got["duration"] == 61.5 and got["language"] == "en"
    assert got["upload_date"] == "2026-01-02" and got["source_url"] == "https://x" and got["channel"] is None
    assert got["slides"] == str(d / "slides") and got["slides_count"] == 2
    assert got["transcript"] == str(d / "transcript.md") and got["speakers"] == {}


def test_add_engine_local_and_show_engine(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`add --engine local`: задание расшифровано на Mac; `show` и `--json` называют движок и версию контракта."""
    fakes = Fakes(local=True)
    with Background(home, fakes, workers=True):
        code, data = run_json(
            ["add", URL, "--frames", "none", "--engine", "local", "--hotword", "Kubernetes", "--hotword", " MCP ",
             "--wait", "--timeout", "30"], capsys,
        )  # fmt: skip
        assert code == 0 and data["contract"] == "1.10" and data["schema"] == 1
        assert data["job"]["hotwords"] == ["Kubernetes", "MCP"] and fakes.local_hotwords == [["Kubernetes", "MCP"]]
        assert (data["job"]["engine"], data["job"]["model"], data["job"]["engine_fallback"]) == (
            "local", "parakeet", None)  # fmt: skip
        assert fakes.calls["upload"] == 0 and fakes.calls["local"] == 1
        assert main(["show", "1"]) == 0
        text = capsys.readouterr().out
        assert "движок: parakeet" in text and "вместо Krisp" not in text
        code, shown = run_json(["show", "1"], capsys)
        assert code == 0 and shown["result"]["engine"] == "parakeet" and shown["result"]["engine_fallback"] is None
        code, status = run_json(["status"], capsys)
        assert status["contract"] == "1.10" and status["queue"]["engine"]["mode"] == "auto"
        assert main(["status"]) == 0
        assert "движок: auto, при отказе Krisp — local, модель auto" in capsys.readouterr().out


def test_add_wait_reports_fallback(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fakes = Fakes(local=True)
    fakes.fail["upload"] = [MTError(E.NOT_LOGGED_IN, "нет входа в Krisp")]
    with Background(home, fakes, workers=True):
        assert main(["add", URL, "--frames", "none", "--wait", "--timeout", "30"]) == 0
        cap = capsys.readouterr()
        assert "Krisp не ответил (NOT_LOGGED_IN): расшифровано на Mac" in cap.err
        assert main(["show", "1"]) == 0
        assert "расшифровано на Mac вместо Krisp: NOT_LOGGED_IN: нет входа в Krisp" in capsys.readouterr().out
        assert main(["status"]) == 0
        assert "Krisp недоступен до" in capsys.readouterr().out


def test_add_engine_bad_choice_is_usage(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as e:  # argparse сам отказывает в неизвестном выборе
        main(["add", URL, "--engine", "whisper", "--json"])
    assert e.value.code == EXIT_USAGE
    data = json.loads(capsys.readouterr().out)
    assert data["error"]["code"] == "USAGE" and data["contract"] == "1.10"


def test_setup_command(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[list[str]] = []
    pots: list[object] = []

    def fake(asr: object, models: list[str], say: object, *, build: bool) -> dict[str, object]:
        seen.append(list(models))
        if models == ["gigaam"]:
            raise MTError(E.DISK_FULL, "нужно 4 ГБ на диске")
        return {"models": [{"model": m} for m in models or ["parakeet", "gigaam"]], "root": "/x", "cache": "/c",
                "installed": True}  # fmt: skip

    def fake_pot(pot: object, say: object) -> dict[str, object]:
        pots.append(pot)
        return {"version": "2.0.2"}

    monkeypatch.setattr(asr_setup, "setup", fake)
    monkeypatch.setattr(cli, "setup_pot", fake_pot)
    code, data = run_json(["setup"], capsys)
    assert (code, data["models"], data["contract"]) == (0, [{"model": "parakeet"}, {"model": "gigaam"}], "1.10")
    assert "pot" not in data and pots == []
    assert main(["setup", "--model", "gigaam"]) == EXIT_ERROR
    assert "setup: нужно 4 ГБ на диске" in capsys.readouterr().err
    assert main(["setup", "--model", "parakeet", "--pot"]) == 0
    assert "модели готовы (parakeet): веса в /c" in capsys.readouterr().out
    assert len(pots) == 1
    assert seen == [[], ["gigaam"], ["parakeet"]]
