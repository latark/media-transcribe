import pytest

from media_transcribe.core import jobkey
from media_transcribe.core.errors import BAD_REQUEST, NOT_ALLOWED, MTError

YT = "AbCdEfGhI_-"


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.youtube.com/watch?v={YT}",
        f"https://youtube.com/watch?feature=share&v={YT}&t=42",
        f"https://m.youtube.com/watch?v={YT}",
        f"https://youtu.be/{YT}?si=tracking",
        f"https://www.youtube.com/shorts/{YT}",
        f"https://www.youtube.com/live/{YT}?feature=shared",
        f"https://www.youtube.com/embed/{YT}",
        f"https://www.youtube-nocookie.com/embed/{YT}",
        f"HTTPS://WWW.YOUTUBE.COM/watch?v={YT}#t=1",
    ],
)
def test_youtube_forms_share_key(url: str) -> None:
    link = jobkey.parse(url)
    assert link.site == "youtube"
    assert link.key == f"youtube:{YT}"
    assert link.url == f"https://www.youtube.com/watch?v={YT}"


def test_youtube_without_id() -> None:
    with pytest.raises(MTError) as e:
        jobkey.parse("https://www.youtube.com/@channel")
    assert e.value.code == BAD_REQUEST


def test_rutube() -> None:
    rid = "0123456789abcdef0123456789abcdef"
    for url in (f"https://rutube.ru/video/{rid}/", f"https://rutube.ru/play/embed/{rid}?p=1"):
        assert jobkey.parse(url).key == f"rutube:{rid}"


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("https://t.me/Some_Channel/123", "telegram:some_channel/123"),
        ("https://t.me/s/some_channel/123?single", "telegram:some_channel/123"),
        ("https://telegram.me/some_channel/123", "telegram:some_channel/123"),
        ("https://t.me/c/1234567/89", "telegram:c/1234567/89"),
    ],
)
def test_telegram(url: str, key: str) -> None:
    assert jobkey.parse(url).key == key


def test_telegram_without_post() -> None:
    with pytest.raises(MTError):
        jobkey.parse("https://t.me/some_channel")


@pytest.mark.parametrize(
    "url",
    [
        "https://vk.com/video-123_456",
        "https://vkvideo.ru/video-123_456?list=x",
        "https://vk.com/videos-1?z=video-123_456%2Fpl",
        "https://vk.ru/clip-123_456",
    ],
)
def test_vk(url: str) -> None:
    assert jobkey.parse(url).key == "vk:-123_456"


def test_getcourse_normalized() -> None:
    a = jobkey.parse("https://www.School.getcourse.ru/pl/teach/lesson/?id=7&utm_source=x#top")
    b = jobkey.parse("https://school.getcourse.ru/pl/teach/lesson?id=7")
    assert a.site == "getcourse"
    assert a.key == b.key == "url:https://school.getcourse.ru/pl/teach/lesson?id=7"


def test_not_allowed_and_extra_hosts() -> None:
    with pytest.raises(MTError) as e:
        jobkey.parse("https://example.org/video/1")
    assert e.value.code == NOT_ALLOWED
    # Похожий, но чужой домен — не поддомен разрешённого.
    with pytest.raises(MTError):
        jobkey.parse(f"https://notyoutube.com/watch?v={YT}")
    link = jobkey.parse("https://cdn.example.org/video/1?b=2&a=1", extra_hosts=["example.org"])
    assert link.key == "url:https://cdn.example.org/video/1?a=1&b=2"


def test_not_url() -> None:
    assert not jobkey.is_url("/Users/x/file.mp4")
    assert jobkey.is_url("https://youtu.be/x")
    with pytest.raises(MTError):
        jobkey.parse("ftp://youtube.com/x")


def test_file_key() -> None:
    sha = "A" * 64
    assert jobkey.file_key(sha) == "file:" + "a" * 64
    with pytest.raises(MTError):
        jobkey.file_key("abc")


def test_result_folder_name() -> None:
    assert jobkey.result_folder_name("2026-12-04", "Лекция: 1/2 ") == "2026-12-04_Лекция 1 2"
    assert jobkey.result_folder_name("2026-12-04", "///") == "2026-12-04_без названия"
