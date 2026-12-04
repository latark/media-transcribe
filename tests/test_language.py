"""Язык расшифровки (core/language.py): что уходит в Krisp."""

import pytest

from media_transcribe.core import errors as E
from media_transcribe.core import language
from media_transcribe.core.errors import MTError


@pytest.mark.parametrize(
    ("raw", "want"),
    [("en", "en"), ("en-US", "en"), ("EN_gb", "en"), ("pt.BR", "pt"), ("ru", "ru"), (" de ", "de"),
     (None, None), ("", None), ("eng", None), ("e", None), ("1x", None), (5, None), ("zh-Hans-CN", "zh")],
)  # fmt: skip
def test_normalize(raw: object, want: str | None) -> None:
    assert language.normalize(raw) == want


@pytest.mark.parametrize(
    ("explicit", "probed", "want"),
    [("de", "en", "de"), (None, "en-US", "en"), (None, None, "ru"), (None, "und", "ru"), ("auto", "en", "auto")],
)
def test_choose_explicit_then_platform_then_ru(explicit: str | None, probed: object, want: str) -> None:
    assert language.choose(explicit, probed) == want


def test_default_is_ru() -> None:
    assert language.DEFAULT == "ru" and language.choose(None, None) == "ru"


@pytest.mark.parametrize(("raw", "want"), [("en", "en"), ("EN-us", "en"), ("auto", "auto"), ("AUTO", "auto")])
def test_check_accepts(raw: str, want: str) -> None:
    assert language.check(raw) == want


@pytest.mark.parametrize("raw", ["", "english", "x", "12", "ru,en"])
def test_check_refuses(raw: str) -> None:
    with pytest.raises(MTError) as e:
        language.check(raw)
    assert e.value.code == E.BAD_REQUEST
