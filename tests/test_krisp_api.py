"""Запросы к Krisp (adapters/krisp_api.py): ключ из Связки, ошибки, повторы; чистка сбоев распознавания.

API Krisp и Связка подменены: в сеть тест не ходит, настоящий ключ не читает.
"""

import io
import subprocess
import urllib.error
from email.message import Message

import pytest

from media_transcribe import __version__
from media_transcribe.adapters import krisp_api as krisp
from media_transcribe.core.errors import MediaError
from media_transcribe.core.transcript import clean_text

KEY = "krsp_u_synthetic"


def _keychain(monkeypatch: pytest.MonkeyPatch, answers: dict[str, tuple[int, str]]) -> list[str]:
    """Подделка `security`: ответ по имени службы; возвращает список спрошенных служб."""
    asked: list[str] = []

    def call(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        service = cmd[cmd.index("-s") + 1]
        asked.append(service)
        code, out = answers.get(service, (krisp.ITEM_NOT_FOUND, ""))
        return subprocess.CompletedProcess(cmd, code, out, "")

    monkeypatch.setattr(krisp.proc, "call", call)
    return asked


def test_key_new_name_first(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _keychain(monkeypatch, {"media-transcribe-krisp": (0, KEY + "\n"), "expert-corpus-krisp": (0, "krsp_old")})
    assert krisp._key() == KEY  # pyright: ignore[reportPrivateUsage]
    assert asked == ["media-transcribe-krisp"]


def test_key_falls_back_to_old_name(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _keychain(monkeypatch, {"expert-corpus-krisp": (0, KEY)})
    assert krisp._key() == KEY  # pyright: ignore[reportPrivateUsage]
    assert asked == ["media-transcribe-krisp", "expert-corpus-krisp"]


def test_key_absent_is_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    _keychain(monkeypatch, {})
    with pytest.raises(
        krisp.NotConfigured, match=r"Krisp не подключён.*media-transcribe-krisp.*расшифровываются на Mac"
    ):
        krisp._key()  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    ("answer", "text"),
    [((51, ""), "не удалось прочитать"), ((0, " \n"), "не удалось прочитать"), ((0, "мусор из буфера"), "не ключ")],
)
def test_broken_key_is_not_not_configured(monkeypatch: pytest.MonkeyPatch, answer: tuple[int, str], text: str) -> None:
    """Связка заперта или в ней мусор: Krisp настроен, но не работает — прежнее имя не читается."""
    asked = _keychain(monkeypatch, {"media-transcribe-krisp": answer, "expert-corpus-krisp": (0, KEY)})
    with pytest.raises(krisp.KrispError, match=text) as e:
        krisp._key()  # pyright: ignore[reportPrivateUsage]
    assert not isinstance(e.value, krisp.NotConfigured)
    assert asked == ["media-transcribe-krisp"]


class _Answer(io.BytesIO):
    pass


def _api(monkeypatch: pytest.MonkeyPatch, answers: list[bytes | Exception]) -> list[dict[str, str]]:
    """Подделка сети: ответы по очереди; возвращает заголовки запросов."""
    headers: list[dict[str, str]] = []

    def urlopen(req: krisp.urllib.request.Request, **_kw: object) -> _Answer:
        headers.append(dict(req.header_items()))
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return _Answer(a)

    def no_sleep(_seconds: float) -> None:
        return None

    _keychain(monkeypatch, {"media-transcribe-krisp": (0, KEY)})
    monkeypatch.setattr(krisp.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(krisp.time, "sleep", no_sleep)
    return headers


def _http(code: int, body: str = "") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api.test", code, "x", Message(), io.BytesIO(body.encode()))


def test_call_answers_and_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    headers = _api(monkeypatch, [b'{"a": 1}', b""])
    assert krisp.call("GET", "/me") == {"a": 1}
    assert krisp.call("POST", "/x", {"b": 2}) == {}
    assert headers[0]["User-agent"] == f"media-transcribe/{__version__}"
    assert headers[0]["Authorization"] == f"Bearer {KEY}"


def test_call_retries_limit_and_network(monkeypatch: pytest.MonkeyPatch) -> None:
    _api(monkeypatch, [_http(429), _http(400, "ACTION_IN_PROCESS"), urllib.error.URLError("обрыв"), b"{}"])
    assert krisp.call("GET", "/me") == {}


def _failure(monkeypatch: pytest.MonkeyPatch, answers: list[bytes | Exception]) -> krisp.KrispError:
    _api(monkeypatch, answers)
    with pytest.raises(krisp.KrispError) as e:
        krisp.call("GET", "/me")
    return e.value


def test_call_processing_and_http_status(monkeypatch: pytest.MonkeyPatch) -> None:
    busy = _failure(monkeypatch, [_http(409)])
    assert isinstance(busy, krisp.Processing) and busy.status == 409
    denied = _failure(monkeypatch, [_http(401)])
    assert denied.status == 401 and not denied.network


@pytest.mark.parametrize("attempt", ["network", "limit"])
def test_call_gives_up_as_network_error(monkeypatch: pytest.MonkeyPatch, attempt: str) -> None:
    answers: list[bytes | Exception] = [
        urllib.error.URLError("обрыв") if attempt == "network" else _http(429) for _ in range(6)
    ]
    assert _failure(monkeypatch, answers).network


def test_clean_text_drops_asr_filler_keeps_punctuation() -> None:
    """Сбой распознавания «Продолжение следует…» убирается, точки и вопросы настоящей речи — на месте."""
    assert clean_text("Продолжение следует... Суд выселит. Продолжение следует. А дети?") == "Суд выселит. А дети?"
    assert clean_text("Продолжение следует... Продолжение следует...") == ""


def test_krisp_errors_are_media_errors() -> None:
    """Вызывающий ловит все ошибки пакета одним `except MediaError`."""
    assert issubclass(krisp.KrispError, MediaError)
    assert issubclass(krisp.NotConfigured, krisp.KrispError)
    assert issubclass(krisp.Processing, krisp.KrispError)
