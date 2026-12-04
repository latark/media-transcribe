"""Кадры, чистая часть: режимы, фильтр ffmpeg, dHash, отбор дублей, имена."""

import pytest

from media_transcribe.core import frames as fr
from media_transcribe.core.errors import BAD_REQUEST, MTError


def test_dhash_distance_basics() -> None:
    assert fr.dhash([5] * 72) == 0
    assert fr.hamming(0b1011, 0b0001) == 2
    with pytest.raises(ValueError, match="72"):
        fr.dhash([1, 2, 3])


def test_dhash_orientation() -> None:
    inc = [c for _ in range(8) for c in range(9)]
    dec = [8 - c for _ in range(8) for c in range(9)]
    assert fr.hamming(fr.dhash(inc), fr.dhash(dec)) == 64


def test_duplicate_threshold_is_six() -> None:
    assert fr.is_duplicate(0, 0b111111)  # расстояние 6 — дубль
    assert not fr.is_duplicate(0, 0b1111111)  # расстояние 7 — другой кадр


def test_distinct_compares_with_last_kept() -> None:
    hashes = [0, 0b11, 0b1111111, 0b1111111, 0]
    assert fr.distinct(hashes, lambda h: h) == [0, 0b1111111, 0]


def test_plan_modes() -> None:
    assert fr.plan("slides") == fr.Plan(scene=0.3, keyframes_only=True, dedupe=True)
    describe = fr.plan("describe")
    assert describe is not None
    assert describe.ocr
    assert describe.scene == 0.3
    assert fr.plan("screen") == fr.Plan(scene=0.1, max_gap=30, dedupe=True)
    assert fr.plan("interval", 7) == fr.Plan(every=7)
    assert fr.plan("interval") == fr.Plan(every=fr.DEFAULT_EVERY)
    assert fr.plan("none") is None


@pytest.mark.parametrize(("mode", "every"), [("слайды", None), ("interval", 0), ("interval", -5)])
def test_plan_rejects_bad_input(mode: str, every: int | None) -> None:
    with pytest.raises(MTError) as e:
        fr.plan(mode, every)
    assert e.value.code == BAD_REQUEST


def test_video_filter() -> None:
    slides = fr.plan("slides")
    screen = fr.plan("screen")
    interval = fr.plan("interval", 10)
    assert slides is not None
    assert screen is not None
    assert interval is not None
    assert "gt(scene,0.3)" in fr.video_filter(slides)
    assert "gte(" not in fr.video_filter(slides)
    assert "gt(scene,0.1)" in fr.video_filter(screen)
    assert "gte(t-prev_selected_t,30)" in fr.video_filter(screen)
    assert fr.video_filter(interval).startswith("fps=1/10,")
    assert fr.video_filter(slides).endswith("showinfo")


def test_frame_names() -> None:
    assert fr.frame_name(0) == "slide_000000.jpg"
    assert fr.frame_name(3725.9) == "slide_010205.jpg"
    taken = {"slide_000010.jpg"}
    assert fr.unique_name(10.4, taken) == "slide_000011.jpg"
    assert fr.unique_name(12, taken) == "slide_000012.jpg"
