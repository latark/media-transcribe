"""Причина сетевой ошибки в сообщении (adapters/common.py, `net_reason`): коротко и без ссылки загрузки S3."""

import socket
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from media_transcribe.adapters import bridge as bridge_mod
from media_transcribe.adapters import krisp_steps
from media_transcribe.adapters.common import REASON_MAX, net_reason
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError

SIGNED = "https://bucket.s3.example/upload/x.mp3?X-Amz-Credential=KEYID&X-Amz-Signature=SECRET123"


@pytest.mark.parametrize(
    ("exc", "want"),
    [
        (urllib.error.URLError(socket.gaierror(8, "nodename nor servname provided")),
         "gaierror: [Errno 8] nodename nor servname provided"),
        (urllib.error.URLError("timed out"), "URLError: timed out"),
        (TimeoutError("The read operation timed out"), "TimeoutError: The read operation timed out"),
        (ConnectionResetError(), "ConnectionResetError"),
        (BrokenPipeError(32, "Broken pipe"), "BrokenPipeError: [Errno 32] Broken pipe"),
    ],
)  # fmt: skip
def test_reason(exc: BaseException, want: str) -> None:
    assert net_reason(exc) == want


def test_reason_hides_links_and_is_short() -> None:
    got = net_reason(urllib.error.URLError(f"unknown url {SIGNED}"))
    assert "SECRET123" not in got and "KEYID" not in got and "<ссылка>" in got
    long = net_reason(ConnectionError("x" * 1000))
    assert len(long) == REASON_MAX and long.endswith("…")


def test_put_file_network_error_has_reason_not_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(req: urllib.request.Request, **kw: Any) -> object:
        raise urllib.error.URLError(ssl.SSLError(1, "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF in violation"))

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"synthetic")
    with pytest.raises(MTError) as e:
        krisp_steps.put_file(SIGNED, audio, 9, lambda n: None)
    assert e.value.code == E.NETWORK
    assert e.value.message.startswith("PUT файла в Krisp: сеть — SSLError:")
    assert "UNEXPECTED_EOF_WHILE_READING" in e.value.message
    assert "SECRET123" not in str(e.value) and "s3.example" not in str(e.value)


def test_bridge_broken_connection_has_reason(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Sock:
        def __init__(self, *a: object) -> None: ...
        def settimeout(self, t: float) -> None: ...
        def connect(self, path: str) -> None: ...
        def close(self) -> None: ...

        def sendall(self, data: bytes) -> None:
            raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(bridge_mod.socket, "socket", Sock)
    with pytest.raises(MTError) as e:
        bridge_mod.socket_call("krisp.tree", {}, 5, sock_path=tmp_path / "b.sock")
    assert e.value.code == E.NETWORK
    assert e.value.message == "мост: обрыв связи на krisp.tree (BrokenPipeError: [Errno 32] Broken pipe)"
