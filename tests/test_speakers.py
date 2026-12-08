"""Спикеры (core/transcript.py, docs/architecture.md, «Спикеры»): подписи на языке задания, старый формат с нуля,
переименование по ключу подписи; служба и CLI `speakers`. Только синтетика."""

import json
from pathlib import Path
from typing import Any

import pytest
from fakes import Fakes
from test_cli import Background
from test_service import Env

from media_transcribe.cli import EXIT_ERROR, EXIT_USAGE, main, parse_names
from media_transcribe.core import errors as E
from media_transcribe.core import transcript as tr
from media_transcribe.core.errors import MTError


def words(*items: tuple[str, float, str], speakers: dict[str, str] | None = None, lang: str = "ru") -> dict[str, Any]:
    return {
        "engine": "krisp",
        "language": lang,
        "speakers": speakers if speakers is not None else {},
        "words": [{"w": w, "s": s, "e": s + 0.5, "sp": sp} for w, s, sp in items],
    }


# --- подписи на языке задания ---


@pytest.mark.parametrize(
    ("lang", "want"),
    [("ru", "Спикер"), ("ru-RU", "Спикер"), ("en", "Speaker"), ("de", "Speaker"), ("", "Speaker"), (None, "Speaker")],
)
def test_label_word(lang: str | None, want: str) -> None:
    assert tr.label_word(lang) == want


def test_label_follows_job_language() -> None:
    w = words(("one", 0.0, "1"), ("two", 2.0, "2"), speakers={"1": "Спикер 1", "2": "Анна"})
    # подпись по умолчанию, записанная по-русски, у английской записи — по-английски; настоящее имя — как есть
    assert tr.markdown(w, "en") == "**Speaker 1 | 00:00:00**\none\n\n**Анна | 00:00:02**\ntwo\n"
    assert tr.markdown(w, "ru") == "**Спикер 1 | 00:00:00**\none\n\n**Анна | 00:00:02**\ntwo\n"
    # язык задания auto или неизвестен — язык words.json
    assert tr.markdown({**w, "language": "en"}, "auto").startswith("**Speaker 1 |")
    assert tr.markdown({**w, "language": "ru"}, None).startswith("**Спикер 1 |")
    assert tr.markdown({**w, "language": "de"}, None).startswith("**Speaker 1 |")


def test_chunk_labels_by_language() -> None:
    w = words(("a", 0.0, "1:2"), ("b", 1.0, "2:1"))
    assert tr.speaker_labels(w, "en") == {"1:2": "Speaker 1:2", "2:1": "Speaker 2:1"}
    assert tr.speaker_labels(w, "ru") == {"1:2": "Спикер 1:2", "2:1": "Спикер 2:1"}


# --- старый формат: спикеры с нуля ---


def test_zero_based_file_read_as_one_based() -> None:
    old = words(("раз", 0.0, "0"), ("два", 2.0, "1"), ("три", 4.0, "0"), speakers={"0": "Спикер 1"})
    assert tr.zero_based(old)
    assert tr.speaker_keys(old) == ["1", "2"]
    assert (
        tr.markdown(old)
        == "**Спикер 1 | 00:00:00**\nраз\n\n**Спикер 2 | 00:00:02**\nдва\n\n**Спикер 1 | 00:00:04**\nтри\n"
    )
    assert tr.speaker_labels(old, "en") == {"1": "Speaker 1", "2": "Speaker 2"}
    # сам файл не тронут
    assert [x["sp"] for x in old["words"]] == ["0", "1", "0"] and old["speakers"] == {"0": "Спикер 1"}
    new = words(("раз", 0.0, "1"), ("два", 2.0, "2"))
    assert not tr.zero_based(new) and tr.speaker_keys(new) == ["1", "2"]


def test_zero_based_int_speaker_and_names() -> None:
    old: dict[str, Any] = {"speakers": {"0": "Лектор"}, "words": [{"w": "а", "s": 0, "e": 1, "sp": 0}]}
    assert tr.markdown(old) == "**Лектор | 00:00:00**\nа\n"


def test_rename_old_file_keeps_its_numbering() -> None:
    old = words(("раз", 0.0, "0"), ("два", 2.0, "1"))
    renamed = tr.rename(old, {"2": "Гость", "1": "Лектор"})
    # ключ пользователя — как в подписи (с единицы), в файл — в его нумерации (с нуля); слова те же
    assert renamed["speakers"] == {"1": "Гость", "0": "Лектор"}
    assert renamed["words"] == old["words"]
    assert tr.markdown(renamed) == "**Лектор | 00:00:00**\nраз\n\n**Гость | 00:00:02**\nдва\n"


# --- переименование ---


def test_rename_and_reset() -> None:
    w = words(("раз", 0.0, "1"), ("два", 2.0, "2"), speakers={"1": "Спикер 1", "2": "Спикер 2"})
    named = tr.rename(w, {" 2 ": " Анна "})
    assert named["speakers"] == {"1": "Спикер 1", "2": "Анна"}
    assert tr.rename(named, {"2": ""}, "en")["speakers"]["2"] == "Speaker 2"  # пустое имя — снова по умолчанию
    assert w["speakers"]["2"] == "Спикер 2"  # исходный словарь не меняется


def test_rename_unknown_key_lists_keys() -> None:
    w = words(("раз", 0.0, "1"), ("два", 2.0, "2"))
    with pytest.raises(MTError) as e:
        tr.rename(w, {"3": "Кто-то"})
    assert e.value.code == E.BAD_REQUEST and "есть: 1, 2" in e.value.message


def test_rename_chunk_needs_chunk_key() -> None:
    w = words(("раз", 0.0, "1:1"), ("два", 2.0, "2:1"))
    with pytest.raises(MTError) as e:
        tr.rename(w, {"1": "Лектор"})
    assert "1:1, 2:1" in e.value.message and "<кусок>:<номер>" in e.value.message
    same = tr.rename(w, {"1:1": "Лектор", "2:1": "Лектор"})
    assert tr.markdown(same) == "**Лектор | 00:00:00**\nраз\n\n**Лектор | 00:00:02**\nдва\n"  # одно имя на два ключа
    with pytest.raises(MTError, match="нет спикеров"):
        tr.rename(words(), {"1": "x"})


def test_parse_names() -> None:
    assert parse_names(["1=Анна", "1:2=Борис Петров", "3="]) == {"1": "Анна", "1:2": "Борис Петров", "3": ""}
    assert parse_names(["1"]) is None
    assert parse_names(["=Анна"]) is None
    assert parse_names([]) == {}


# --- служба ---


def test_service_speakers_lists_renames_and_rejects(tmp_path: Path) -> None:
    env = Env(tmp_path)
    job = env.add()
    env.drain()
    assert env.service.speakers(job.id, {}) == {"speakers": {"1": "Спикер 1"}}
    with pytest.raises(MTError) as e:
        env.service.speakers(job.id, {"7": "Никто"})
    assert e.value.code == E.BAD_REQUEST
    assert env.service.speakers(job.id, {"1": "Лектор"}) == {"speakers": {"1": "Лектор"}}
    done = env.job(job.id)
    assert done.result_dir
    for folder in (Path(done.result_dir), env.paths.job_dir(job.id)):
        assert json.loads((folder / "words.json").read_text(encoding="utf-8"))["speakers"] == {"1": "Лектор"}
        assert (folder / "transcript.md").read_text(encoding="utf-8").startswith("**Лектор |")


def test_service_labels_in_job_language(tmp_path: Path) -> None:
    env = Env(tmp_path, Fakes(language="en"))
    job = env.add()
    env.drain()
    done = env.job(job.id)
    assert done.lang == "en" and done.result_dir
    out = Path(done.result_dir)
    assert (out / "transcript.md").read_text(encoding="utf-8").startswith("**Speaker 1 | 00:00:00**")
    assert env.service.speakers(job.id, {"1": ""}) == {"speakers": {"1": "Speaker 1"}}


def test_service_old_zero_based_file(tmp_path: Path) -> None:
    """Задание с words.json старого формата (sp с нуля): подпись и ключ — с единицы, слова на диске те же."""
    env = Env(tmp_path)
    job = env.add()
    env.drain()
    done = env.job(job.id)
    assert done.result_dir
    out = Path(done.result_dir) / "words.json"
    old = words(("раз", 0.0, "0"), ("два", 2.0, "1"))
    for p in (out, env.paths.job_dir(job.id) / "words.json"):
        p.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    assert env.service.speakers(job.id, {}) == {"speakers": {"1": "Спикер 1", "2": "Спикер 2"}}
    env.service.speakers(job.id, {"2": "Гость"})
    data = json.loads(out.read_text(encoding="utf-8"))
    assert [x["sp"] for x in data["words"]] == ["0", "1"] and data["speakers"] == {"1": "Гость"}
    assert "**Гость | 00:00:02**" in (out.parent / "transcript.md").read_text(encoding="utf-8")


# --- CLI ---


def test_cli_speakers(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Background(home) as bg:
        media = home / "rec.mp3"
        media.write_bytes(b"synthetic")
        assert main(["add", str(media)]) == 0
        job_id = int(capsys.readouterr().out.split("\t")[0])
        assert main(["speakers", str(job_id)]) == EXIT_ERROR  # слов ещё нет — служба отвечает NOT_FOUND
        assert "NOT_FOUND" in capsys.readouterr().err
        d = bg.paths.job_dir(job_id)
        d.mkdir(parents=True, exist_ok=True)
        (d / "words.json").write_text(json.dumps(words(("a", 0.0, "1:1"), ("b", 9.0, "2:2"))), encoding="utf-8")
        (d / "transcript.md").write_text("старое", encoding="utf-8")
        assert main(["speakers", str(job_id)]) == 0
        assert capsys.readouterr().out == "1:1\tСпикер 1:1\n2:2\tСпикер 2:2\n"
        assert main(["speakers", str(job_id), "Анна"]) == EXIT_USAGE
        assert "КЛЮЧ=ИМЯ" in capsys.readouterr().err
        assert main(["speakers", str(job_id), "2=Анна"]) == EXIT_ERROR
        assert "<кусок>:<номер>" in capsys.readouterr().err
        assert main(["speakers", str(job_id), "1:1=Анна", "2:2=Анна"]) == 0
        assert capsys.readouterr().out == "1:1\tАнна\n2:2\tАнна\n"
        assert (d / "transcript.md").read_text(encoding="utf-8").startswith("**Анна | 00:00:00**")
