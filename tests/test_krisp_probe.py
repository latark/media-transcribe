"""Тестовая встреча пробы (`krisp probe --create`, adapters/krisp_probe.py): синтез речи, загрузка тем же путём,
что кусок задания, отметка в журнале, `--set` и отказ при живой встрече. Ни `say`, ни Krisp тесты не зовут:
программы, официальный API и служба — подделки, встречи вымышленные."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fakes import Fakes, QuietCtx
from test_cli import Background
from test_krisp_steps import Kit, tree

from media_transcribe.adapters import krisp_probe as kp
from media_transcribe.app.ports import JSON
from media_transcribe.cli import EXIT_ERROR, EXIT_USAGE, main, probe_create
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError

MID = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
OLD = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


class Programs:
    """`say` и `ffmpeg`: пишут файл, который просили; код выхода — по таблице."""

    def __init__(self, codes: dict[str, int] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.codes = codes or {}

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        code = self.codes.get(cmd[0], 0)
        if code == 0:
            out = cmd[cmd.index("-o") + 1] if cmd[0] == "say" else cmd[-1]
            Path(out).write_bytes(b"synthetic " + cmd[0].encode())
        return subprocess.CompletedProcess(cmd, code, "", f"{cmd[0]}: сбой" if code else "")


def check_25(path: Path) -> dict[str, Any]:
    return {"duration": 25.0, "video": False}


class ProbeService:
    """Операция службы `krisp_probe`: настройка и проба по списку живых встреч."""

    def __init__(self, setting: str | None = None, *, alive: set[str] | None = None, code: str = E.UNAVAILABLE):
        self.setting = setting
        self.alive: set[str] = alive if alive is not None else set()
        self.code = code
        self.calls: list[str | None] = []

    def __call__(self, meeting: str | None) -> JSON:
        self.calls.append(meeting)
        if meeting is not None:
            self.setting = meeting or None
        if not self.setting:
            return {"ok": True, "last_probe": None, "skipped": "нет адаптера или тестовой встречи"}
        if self.setting in self.alive:
            return {"ok": True, "last_probe": "2026-12-08T10:00:00", "meeting": self.setting}
        err = {"code": self.code, "message": "встречи нет"}
        return {"ok": False, "last_probe": "2026-12-08T10:00:00", "meeting": self.setting, "error": err}


def ready_upload(kit: Kit) -> None:
    kit.api.statuses = [{"status": "ready", "meeting_id": MID}]
    kit.api.transcripts = [{"transcript": {"segments": [{"speaker": 0, "start": 0, "text": "раз"}]}}]


def make(kit: Kit, svc: ProbeService, tmp: Path, run: Programs | None = None) -> JSON:
    svc.alive.add(MID)  # новая встреча после загрузки жива
    return kp.create(kit.tr, kit.journal, tmp, svc, QuietCtx(), run=run or Programs(), check=check_25)


# --- синтез ---


def test_synthesize_say_then_ffmpeg(tmp_path: Path) -> None:
    run = Programs()
    got = kp.synthesize(tmp_path, run, check_25)
    assert got == tmp_path / "probe.mp3" and got.is_file()
    assert [c[0] for c in run.calls] == ["say", "ffmpeg"]
    assert run.calls[0][:3] == ["say", "-v", "Milena"] and run.calls[0][-1] == kp.TEXT
    assert str(tmp_path / "probe.aiff") in run.calls[1]


@pytest.mark.parametrize("program", ["say", "ffmpeg"])
def test_synthesize_failure_named(tmp_path: Path, program: str) -> None:
    with pytest.raises(MTError) as e:
        kp.synthesize(tmp_path, Programs({program: 1}), check_25)
    assert e.value.message.startswith(f"{program} (код 1)") and "сбой" in e.value.message


def test_synthesize_no_program_or_short_speech(tmp_path: Path) -> None:
    def missing(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(cmd[0])

    with pytest.raises(MTError, match="say: не запустился"):
        kp.synthesize(tmp_path, missing, check_25)
    with pytest.raises(MTError, match="короче"):
        kp.synthesize(tmp_path, Programs(), lambda p: {"duration": 3.0})


# --- создание ---


def test_create_uploads_marks_and_sets(tmp_path: Path) -> None:
    kit = Kit(tmp_path)
    ready_upload(kit)
    svc = ProbeService()
    state = make(kit, svc, tmp_path)
    assert state["ok"] and state["meeting"] == MID and svc.setting == MID
    assert svc.calls == [None, MID]
    # тот же путь, что кусок задания: журнал intent → import → ready, затем отметка probe; язык ru, имя пробы
    assert kit.events() == ["intent", "import", "ready", "probe"]
    intent = next(kit.journal.entries())
    assert intent["name"] == kp.NAME and intent["language"] == "ru"
    assert kit.api.calls[0][2] == {"title": kp.NAME, "language": "ru", "size": len(b"synthetic ffmpeg")}
    assert kit.journal.probes() == {MID} and MID in kit.journal.own()
    assert not any(op == "krisp.trash" for op, _ in kit.fb.calls)  # в корзину не уходит


def test_create_refused_when_probe_meeting_alive(tmp_path: Path) -> None:
    kit = Kit(tmp_path)
    svc = ProbeService(OLD, alive={OLD})
    with pytest.raises(MTError) as e:
        kp.create(kit.tr, kit.journal, tmp_path, svc, QuietCtx(), run=Programs(), check=check_25)
    assert e.value.code == E.DUPLICATE and OLD in e.value.message and "--set ''" in e.value.message
    assert kit.api.calls == [] and svc.setting == OLD


def test_create_refused_when_probe_fails_otherwise(tmp_path: Path) -> None:
    """Проба упала не из-за пропавшей встречи (моста нет): жива ли встреча — не узнать, новая не грузится."""
    kit = Kit(tmp_path)
    svc = ProbeService(OLD, code=E.NO_BRIDGE)
    with pytest.raises(MTError) as e:
        kp.create(kit.tr, kit.journal, tmp_path, svc, QuietCtx(), run=Programs(), check=check_25)
    assert e.value.code == E.NO_BRIDGE and kit.api.calls == []


def test_create_after_probe_meeting_gone(tmp_path: Path) -> None:
    """Прошлая тестовая встреча удалена: журнал отмечает её брошенной, иначе upload вернул бы её старый id."""
    kit = Kit(tmp_path)
    kit.journal.append({"event": "intent", "name": kp.NAME})
    kit.journal.append({"event": "ready", "name": kp.NAME, "meeting_id": OLD})
    kit.journal.append({"event": "probe", "name": kp.NAME, "meeting_id": OLD})
    ready_upload(kit)
    svc = ProbeService(OLD)
    state = make(kit, svc, tmp_path)
    assert state["meeting"] == MID and svc.calls == [None, MID]
    assert kit.events()[3:] == ["abandoned", "intent", "import", "ready", "probe"]


def test_create_reuses_own_alive_meeting(tmp_path: Path) -> None:
    """Настройку убрали (`--set ''`), а прошлая встреча жива — берётся она, без новой загрузки."""
    kit = Kit(tmp_path)
    kit.journal.append({"event": "intent", "name": kp.NAME})
    kit.journal.append({"event": "ready", "name": kp.NAME, "meeting_id": OLD})
    run = Programs()
    svc = ProbeService(alive={OLD})
    state = kp.create(kit.tr, kit.journal, tmp_path, svc, QuietCtx(), run=run, check=check_25)
    assert state["meeting"] == OLD and svc.setting == OLD
    assert kit.api.calls == [] and run.calls == []


def test_cleaner_never_trashes_probe_meeting(tmp_path: Path) -> None:
    kit = Kit(tmp_path)
    kit.journal.append({"event": "intent", "name": kp.NAME})
    kit.journal.append({"event": "ready", "name": kp.NAME, "meeting_id": MID})
    kit.journal.append({"event": "probe", "name": kp.NAME, "meeting_id": MID})
    kit.fb.answers["krisp.tree"] = tree(MID, name=kp.NAME, duration=25.0)
    with pytest.raises(MTError) as e:
        kit.cleaner.trash(MID, 25.0, QuietCtx())
    assert e.value.code == E.NOT_ALLOWED and "проб" in e.value.message
    assert kit.fb.calls == []


# --- CLI ---


class Uploader:
    """Загрузка без Krisp: журнал — как у настоящей (intent → ready)."""

    def __init__(self, journal_path: Path) -> None:
        self.journal_path = journal_path
        self.uploaded: list[tuple[str, str]] = []

    def upload(self, audio: Path, name: str, language: str, ctx: object) -> str:
        self.uploaded.append((name, language))
        with self.journal_path.open("a", encoding="utf-8") as f:
            for ev in ({"event": "intent", "name": name}, {"event": "ready", "name": name, "meeting_id": MID}):
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        return MID

    def wait(self, meeting_id: str, ctx: object) -> None:
        assert meeting_id == MID


class Ops:
    def probe(self, meeting_id: str) -> JSON:
        return {"ok": True, "words": 40}

    def space(self, limit_bytes: int | None) -> JSON:
        return {"used_bytes": 1, "meetings": 1, "limit_bytes": limit_bytes}


def test_cli_probe_create_then_refuse(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home, Fakes(krisp=Ops())) as bg:
        up = Uploader(bg.paths.home / "krisp-imports.jsonl")
        assert probe_create(bg.paths, up, Programs(), check_25) == 0
        out = capsys.readouterr().out
        assert "Синтезирую речь" in out and "в порядке" in out
        assert up.uploaded == [(kp.NAME, "ru")]
        assert main(["status", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["queue"]["krisp"]["meeting"] == MID
        # повторный --create при живой встрече: отказ до синтеза и загрузки (настоящий Krisp не нужен)
        assert main(["krisp", "probe", "--create"]) == EXIT_ERROR
        err = capsys.readouterr().err
        assert err.startswith("ошибка DUPLICATE:") and MID in err and "--set ''" in err
        assert up.uploaded == [(kp.NAME, "ru")]
    with pytest.raises(SystemExit) as ex:
        main(["krisp", "probe", "--create", "--set", MID])
    assert ex.value.code == EXIT_USAGE
