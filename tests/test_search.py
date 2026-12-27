"""Поиск по расшифровкам: абзацы и запрос (`core/search.py`), индекс FTS5 (`adapters/search_index.py`), команда
`search` без службы. Только синтетика."""

import json
import os
from collections.abc import Mapping
from pathlib import Path

import pytest

from media_transcribe import cli
from media_transcribe.adapters.search_index import SearchIndex
from media_transcribe.core import search

MD = """**Спикер 1 | 00:00:00**
Сегодня поговорим про агентов и их память.

**Спикер 1 | 00:01:05**
Ёлка стоит в углу, а café закрыто.

**Speaker 2 | 01:02:03**
Harness OR NEAR "quoted"
"""


def folder(root: Path, name: str, md: str | None = MD, words: Mapping[str, object] | None = None) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({"title": f"Запись {name}", "source": {"url": f"https://x/{name}"}}))
    if md is not None:
        (d / "transcript.md").write_text(md, encoding="utf-8")
    if words is not None:
        (d / "words.json").write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
    return d


def test_passages_by_labels() -> None:
    got = search.passages("заголовок без метки\n" + MD + "\n**Спикер 3 | 00:09:00**\n\n")
    assert [(p.start, p.speaker) for p in got] == [(0, "Спикер 1"), (65, "Спикер 1"), (3723, "Speaker 2")]
    assert got[0].text == "Сегодня поговорим про агентов и их память."


def test_fts_query_quotes_every_word() -> None:
    assert search.fts_query('Harness OR NEAR("x") агент*') == '"Harness" "OR" "NEAR" "x" "агент"*'
    assert search.fts_query("  -- ? * ") is None
    assert search.place(125.5) == {"at": 125.5, "time": "00:02:05", "minute": 2}


def test_index_search_case_diacritics_prefix_and_operators(tmp_path: Path) -> None:
    out = tmp_path / "out"
    folder(out, "a")
    with SearchIndex(tmp_path / "s.sqlite3") as ix:
        assert ix.refresh(out) == {"folders": 1, "updated": 1, "removed": 0}
        [hit] = ix.search("ПАМЯТЬ агентов", out)
        assert hit["job"] == "Запись a" and hit["minute"] == 0 and hit["source"] == "https://x/a"
        assert hit["file"] == str(out / "a" / "transcript.md")
        assert "[память]" in str(hit["snippet"])
        assert ix.search("елка cafe", out)[0]["time"] == "00:01:05"  # ё = е, é = e
        assert ix.search("агент", out) == []  # без звёздочки — слово целиком
        assert ix.search("агент*", out)[0]["minute"] == 0
        assert ix.search("harness or near quoted", out)[0]["minute"] == 62  # операторы FTS5 — просто слова
        assert ix.search("память нет-такого", out) == []  # все слова должны быть
        assert ix.search("...", out) == []


def test_index_is_incremental(tmp_path: Path) -> None:
    out = tmp_path / "out"
    a = folder(out, "a")
    folder(out, "b", md="**Спикер 1 | 00:00:10**\nкит\n")
    db = tmp_path / "s.sqlite3"
    with SearchIndex(db) as ix:
        assert ix.refresh(out)["updated"] == 2
        assert ix.refresh(out) == {"folders": 2, "updated": 0, "removed": 0}  # ничего не менялось — не читает
        md = a / "transcript.md"
        md.write_text("**Спикер 1 | 00:03:00**\nкит и слон\n", encoding="utf-8")
        st = md.stat()
        os.utime(md, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        assert ix.refresh(out) == {"folders": 2, "updated": 1, "removed": 0}
        assert ix.search("память", out) == []  # старые абзацы папки убраны
        assert sorted(int(str(h["minute"])) for h in ix.search("кит", out)) == [0, 3]
        (out / "b" / "transcript.md").unlink()
        (out / "b" / "meta.json").unlink()
        (out / "b").rmdir()
        assert ix.refresh(out) == {"folders": 1, "updated": 0, "removed": 1}
        assert [h["job"] for h in ix.search("кит", out)] == ["Запись a"]
    with SearchIndex(db) as ix:  # открыт заново: индекс на месте
        assert ix.refresh(out)["updated"] == 0


def test_index_words_json_without_transcript_and_broken(tmp_path: Path) -> None:
    out = tmp_path / "out"
    word = {"w": "hello", "s": 70.0, "e": 70.4, "sp": "1"}
    words = {"language": "en", "speakers": {"1": "Speaker 1"}, "words": [word]}
    folder(out, "w", md=None, words=words)
    folder(out, "bad", md=None, words={"words": [{"oops": 1}]})
    (out / "empty").mkdir()  # без файлов расшифровки — не в индексе
    (out / "file.txt").write_text("x")
    with SearchIndex(tmp_path / "s.sqlite3") as ix:
        assert ix.refresh(out)["folders"] == 2
        [hit] = ix.search("hello", out)
        assert hit["time"] == "00:01:10" and hit["file"] == str(out / "w" / "words.json")


def test_index_schema_change_rebuilds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out"
    folder(out, "a")
    db = tmp_path / "s.sqlite3"
    with SearchIndex(db) as ix:
        ix.refresh(out)
    monkeypatch.setattr(search, "SCHEMA", search.SCHEMA + 1)
    with SearchIndex(db) as ix:
        assert ix.refresh(out)["updated"] == 1  # новая схема — индекс заново
    assert not (tmp_path / "missing").exists()
    with SearchIndex(tmp_path / "s2.sqlite3") as ix:
        assert ix.refresh(tmp_path / "missing") == {"folders": 0, "updated": 0, "removed": 0}


def test_cli_search_without_service(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder(home / "out", "a")
    assert cli.main(["search", "память", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True and data["query"] == "память"
    assert [r["minute"] for r in data["results"]] == [0]
    assert data["index"]["folders"] == 1
    assert (home / "home" / "search.sqlite3").is_file()
    assert cli.main(["search", "Ёлка", "в", "углу"]) == 0
    text = capsys.readouterr().out
    assert "Запись a — 00:01:05" in text and "transcript.md" in text
    assert cli.main(["search", "нет-такого"]) == 0
    assert "ничего не нашлось" in capsys.readouterr().out
    assert cli.main(["search", "?!", "--json"]) == cli.EXIT_USAGE
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "USAGE"
    assert cli.main(["search", "кит", "--limit", "0"]) == cli.EXIT_USAGE
    capsys.readouterr()


def test_cli_search_limit_and_index_error(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(3):
        folder(home / "out", f"r{n}")
    assert cli.main(["search", "память", "--limit", "2", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["results"]) == 2
    (home / "home" / "search.sqlite3").write_bytes(b"not a database" * 100)
    for f in (home / "home").glob("search.sqlite3-*"):
        f.unlink()
    assert cli.main(["search", "память", "--json"]) == cli.EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INTERNAL"


def test_index_file_private(tmp_path: Path) -> None:
    db = tmp_path / "home" / "s.sqlite3"
    out = tmp_path / "out"
    folder(out, "a")
    with SearchIndex(db) as ix:
        ix.refresh(out)
    assert db.stat().st_mode & 0o777 == 0o600
    db.chmod(0o644)  # файл от старой версии с широкими правами — сужается при открытии
    with SearchIndex(db):
        pass
    assert db.stat().st_mode & 0o777 == 0o600


def test_cli_search_home_private(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder(home / "out", "a")
    (home / "home").mkdir(mode=0o755)  # служебная папка с широкими правами — поиск сужает её до 0700
    (home / "home").chmod(0o755)
    assert cli.main(["search", "память"]) == 0
    capsys.readouterr()
    assert (home / "home").stat().st_mode & 0o777 == 0o700
    assert (home / "home" / "search.sqlite3").stat().st_mode & 0o777 == 0o600


def test_printable_strips_control_chars() -> None:
    assert search.printable("a\x1b]0;x\x07b\x7fc\x9bd\ne\tf") == "a]0;xbcd\nef"
    assert search.printable(None) == "None"


def test_cli_search_no_terminal_escapes(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    d = folder(home / "out", "esc", md="**Спикер 1 | 00:00:05**\nслово \x1b[31mкрасное\x1b[0m и \x9b2J\n")
    (d / "meta.json").write_text(json.dumps({"title": "Плохое\x1b]0;title\x07 имя"}))
    assert cli.main(["search", "слово"]) == 0
    text = capsys.readouterr().out
    assert "слово" in text and "Плохое]0;title имя — 00:00:05" in text
    assert not any(ch in text for ch in "\x1b\x07\x9b\x7f")
