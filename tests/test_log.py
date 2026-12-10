"""`adapters.common.log` — тонкая обёртка над `logging`: строка `[ЧЧ:ММ:СС] текст` в stdout."""

import logging
import re

import pytest

from media_transcribe.adapters import common


def test_log_line_format_and_flush(capsys: pytest.CaptureFixture[str]) -> None:
    common.log("привет")
    out = capsys.readouterr().out
    assert re.fullmatch(r"\[\d\d:\d\d:\d\d\] привет\n", out)


def test_log_percent_in_message_is_not_a_format(capsys: pytest.CaptureFixture[str]) -> None:
    common.log("скачано 50% из %s")
    assert capsys.readouterr().out.endswith("скачано 50% из %s\n")


def test_log_levels(capsys: pytest.CaptureFixture[str]) -> None:
    logger = logging.getLogger(common.__name__)
    logger.setLevel(logging.ERROR)
    try:
        common.log("инфо")  # INFO ниже порога — не пишется
        assert capsys.readouterr().out == ""
        common.log("сбой", logging.ERROR)  # уровень передаётся в logging, а не теряется
        assert "сбой" in capsys.readouterr().out
    finally:
        logger.setLevel(logging.INFO)
