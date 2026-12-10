"""Пароль демона CDP: нет файла или 401 — понятная ошибка, а не трасса HTTPError (themis-0020).

Перенесено из expert-corpus (tests/test_sites_token.py). HOME — во временной папке, urlopen подменён: к
настоящему демону и к настоящему файлу пароля тест не ходит.
"""

import importlib.util
import io
import urllib.error
from collections.abc import Iterator
from email.message import Message
from pathlib import Path
from typing import NoReturn

import pytest

from media_transcribe.adapters import sites
from media_transcribe.lib import MediaError

ROOT = Path(__file__).resolve().parent.parent
SECRET = "s3cret-value"  # noqa: S105 — синтетический пароль, проверяем, что он не попадает в текст ошибки


def _home_with_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str | None) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    if text is not None:
        d = tmp_path / ".config" / "cdp-daemon"
        d.mkdir(parents=True)
        (d / "token").write_text(text)


_errors: list[urllib.error.HTTPError] = []


@pytest.fixture(autouse=True)
def _close_http_errors() -> Iterator[None]:
    """`HTTPError` держит временный файл: закрываем созданные тестом (иначе ResourceWarning)."""
    yield
    while _errors:
        _errors.pop().close()


def _http(code: int) -> urllib.error.HTTPError:
    err = urllib.error.HTTPError("http://127.0.0.1:9333/health", code, "x", Message(), io.BytesIO(b""))
    _errors.append(err)
    return err


def _http_401(*_a: object, **_k: object) -> NoReturn:
    raise _http(401)


def test_no_token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch, None)

    def never(*_a: object, **_k: object) -> NoReturn:
        pytest.fail("без пароля к демону не ходим")

    monkeypatch.setattr(sites.urllib.request, "urlopen", never)
    with pytest.raises(sites.SiteError, match=r"нет пароля демона ~/\.config/cdp-daemon/token"):
        sites._call("/health")  # pyright: ignore[reportPrivateUsage] — проверяем внутренний вызов демона


def test_empty_token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch, "  \n")
    with pytest.raises(sites.SiteError, match="нет пароля демона"):
        sites._call("/health")  # pyright: ignore[reportPrivateUsage] — проверяем внутренний вызов демона


def test_401_is_site_error_without_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch, SECRET + "\n")
    monkeypatch.setattr(sites.urllib.request, "urlopen", _http_401)
    with pytest.raises(sites.SiteError, match="отклонил пароль") as e:
        sites._call("/health")  # pyright: ignore[reportPrivateUsage] — проверяем внутренний вызов демона
    assert SECRET not in str(e.value)


def test_other_http_error_not_swallowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_with_token(tmp_path, monkeypatch, SECRET)

    def boom(*_a: object, **_k: object) -> NoReturn:
        raise _http(500)

    monkeypatch.setattr(sites.urllib.request, "urlopen", boom)
    with pytest.raises(urllib.error.HTTPError):
        sites._call("/health")  # pyright: ignore[reportPrivateUsage] — проверяем внутренний вызов демона


def test_site_error_is_media_error() -> None:
    assert issubclass(sites.SiteError, MediaError)


@pytest.mark.parametrize("name", ["krisp_trash", "krisp_words"])
def test_tools_exit_with_message(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _home_with_token(tmp_path, monkeypatch, None)
    with pytest.raises(SystemExit, match="нет пароля демона"):
        mod.call("/health")
    (tmp_path / ".config" / "cdp-daemon").mkdir(parents=True)
    (tmp_path / ".config" / "cdp-daemon" / "token").write_text(SECRET)
    monkeypatch.setattr(mod.urllib.request, "urlopen", _http_401)
    with pytest.raises(SystemExit, match="отклонил пароль") as e:
        mod.call("/health")
    assert SECRET not in str(e.value)


class _Tab:
    def close_popups(self) -> None:
        return None


def test_wait_file_start_deadline_uses_monotonic_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Предел «загрузка не началась» считается по `time.monotonic()`: перевод системных часов его не сдвигает.
    Часы `time.time()` стоят на месте — по ним предел не наступил бы никогда."""
    now = [1000.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(sites.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(sites.time, "time", lambda: 5.0)
    monkeypatch.setattr(sites.time, "sleep", sleep)
    with pytest.raises(sites.SiteError, match="загрузка не началась за 20 с"):
        sites._wait_file(tmp_path, _Tab(), 0.0, 60, "site", start_sec=20)  # pyright: ignore[reportPrivateUsage,reportArgumentType]
