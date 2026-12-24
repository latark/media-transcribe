"""Клиент «Моста» (browser-bridge, `~/projects/other/browser-bridge`): операции `krisp.*`, `youtube.login`/`cookies`.

ADR 0003: браузер — только через мост, без демона CDP. Мост — расширение в обычном Chrome владельца и хост
native messaging; хост слушает unix-сокет `<BRIDGE_DIR>/<браузер>.sock` (по умолчанию
`~/.local/state/browser-bridge/chrome.sock`). Протокол — тот же, что у `client/bridge.py` моста: строка JSON
`{"id", "op", "args", "timeoutMs"}` → строка `{"id", "ok", "result" | "error", "code"?}`. Свой код вместо
импорта `client/bridge.py`: мост — отдельный репозиторий, а пакет ставится зависимостью из git.

Ошибки — `MTError` с кодом протокола (`core.retry.bridge_code`): нет сокета или хоста — `NO_BRIDGE`, нет входа в
Krisp — `NOT_LOGGED_IN`, ответ не той формы — `SHAPE` (все три — системные: служба ставит очередь на паузу и
шлёт уведомление), нет встречи — `UNAVAILABLE`, отказ моста трогать встречу — `NOT_ALLOWED`, сбой HTTP и нет
ответа — `NETWORK`, прочее — `INTERNAL`.

Браузер — `BRIDGE_BROWSER` или `chrome` (основной браузер владельца с 04.12.2026; Comet выведен из работы).
"""

import json
import os
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from ..core import errors as E
from ..core import retry
from ..core.errors import MTError
from .common import net_reason

type JSON = dict[str, Any]
type Transport = Callable[[str, JSON, float], object]

DEFAULT_TIMEOUT = 180.0
READ_LIMIT = 64 << 20  # дерево встречи ~40 КБ на 5 мин записи; 64 МБ — с большим запасом на 10 ч


def socket_dir() -> Path:
    return Path(os.environ.get("BRIDGE_DIR") or Path.home() / ".local" / "state" / "browser-bridge")


def installed(directory: Path) -> bool:
    """Мост на этой машине подключали: его папка сокетов есть (при закрытом Chrome она остаётся)."""
    return directory.is_dir()


def browser() -> str:
    return os.environ.get("BRIDGE_BROWSER") or "chrome"


def _read_line(s: socket.socket, op: str) -> bytearray:
    """Читает ответ моста до перевода строки; обрыв или ответ длиннее `READ_LIMIT` — `MTError`."""
    buf = bytearray()
    while b"\n" not in buf:
        chunk = s.recv(1 << 20)
        if not chunk:
            raise MTError(E.NETWORK, f"мост закрыл соединение без ответа на {op}")
        buf += chunk
        if len(buf) > READ_LIMIT:
            raise MTError(E.SHAPE, f"ответ моста на {op} длиннее {READ_LIMIT} байт")
    return buf


def socket_call(op: str, args: JSON, timeout: float, *, sock_path: Path | None = None) -> object:
    """Один запрос к хосту моста по unix-сокету; ответ `result` или `MTError`."""
    path = sock_path or socket_dir() / f"{browser()}.sock"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout + 5)
    try:
        try:
            s.connect(str(path))
        except OSError as exc:
            raise MTError(
                E.NO_BRIDGE, f"мост не запущен ({path.name}): расширение «Мост» не загружено или Chrome закрыт"
            ) from exc
        req = {"id": 1, "op": op, "args": args, "timeoutMs": int(timeout * 1000)}
        s.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode())
        buf = _read_line(s, op)
    except TimeoutError as exc:
        raise MTError(E.NETWORK, f"мост: нет ответа на {op} за {timeout:.0f} с") from exc
    except MTError:
        raise
    except OSError as exc:
        raise MTError(E.NETWORK, f"мост: обрыв связи на {op} ({net_reason(exc)})") from exc
    finally:
        s.close()
    try:
        res = json.loads(buf[: buf.index(b"\n")])
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MTError(E.SHAPE, f"мост: ответ на {op} — не JSON") from exc
    if not isinstance(res, dict):
        raise MTError(E.SHAPE, f"мост: ответ на {op} — не объект")
    r = cast(JSON, res)
    if r.get("ok") is True:
        return r.get("result")
    code = r.get("code")
    message = str(r.get("error") or "ошибка")[:300]
    raise MTError(retry.bridge_code(code if isinstance(code, str) else None), f"мост {op}: {message}")


class Bridge:
    """Операции Krisp через мост. `transport` подменяют тесты (подделка моста)."""

    def __init__(self, transport: Transport | None = None, timeout: float = DEFAULT_TIMEOUT) -> None:
        self._transport: Transport = transport or socket_call
        self._timeout = timeout

    def call(self, op: str, args: JSON) -> object:
        return self._transport(op, args, self._timeout)

    def krisp_tree(self, meeting_id: str) -> JSON:
        """Ответ `krisp.tree` — объект (форму внутри проверяет `core.krisp_tree`)."""
        res = self.call("krisp.tree", {"id": meeting_id})
        if not isinstance(res, dict):
            raise MTError(E.SHAPE, "мост krisp.tree: ответ — не объект")
        return cast(JSON, res)

    def krisp_trash(self, meeting_id: str, name: str) -> JSON:
        """В корзину Krisp (не навсегда): `{trashed, already, hard_delete_at}` или `{gone: true}`."""
        res = self.call("krisp.trash", {"id": meeting_id, "name": name})
        if not isinstance(res, dict):
            raise MTError(E.SHAPE, "мост krisp.trash: ответ — не объект")
        r = cast(JSON, res)
        if r.get("gone") is True or r.get("trashed") is True:
            return r
        raise MTError(E.SHAPE, "мост krisp.trash: в ответе нет trashed или gone")

    def youtube_login(self) -> JSON:
        """`youtube.login`: `{logged_in: bool, count: int}`. Профиль выбирает сам мост (привязка модуля youtube)."""
        res = self.call("youtube.login", {})
        if not isinstance(res, dict) or not isinstance(cast(JSON, res).get("logged_in"), bool):
            raise MTError(E.SHAPE, "мост youtube.login: в ответе нет logged_in")
        return cast(JSON, res)

    def youtube_cookies(self) -> JSON:
        """`youtube.cookies`: `{logged_in, cookies: [...]}`. Значения cookies в сообщения об ошибках не попадают."""
        res = self.call("youtube.cookies", {})
        if not isinstance(res, dict):
            raise MTError(E.SHAPE, "мост youtube.cookies: ответ — не объект")
        r = cast(JSON, res)
        if not isinstance(r.get("logged_in"), bool) or not isinstance(r.get("cookies"), list):
            raise MTError(E.SHAPE, "мост youtube.cookies: нет logged_in или cookies")
        return r
