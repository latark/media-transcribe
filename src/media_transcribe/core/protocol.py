"""Версия протокола сокета и необязательные возможности службы (docs/reference/protocol.md, «hello»).

Одно место для службы (`adapters/socket_server.py`) и клиента CLI (`adapters/socket_client.py`); приложение на
Swift сверяется с тем же контрактом по ответу `hello`.

- `VERSION` — старшая версия, которую служба говорит; `MIN_VERSION` — самая старая, которую ещё принимает.
  Клиент с `v` вне `[MIN_VERSION, VERSION]` получает `VERSION` и закрытие соединения.
- `CAPS` — необязательные возможности этой службы. Клиент шлёт аргумент или операцию из списка, только если
  служба его назвала: старая служба неизвестный аргумент молча пропустила бы (`check` — «успех» без сверки).
"""

from typing import Final

VERSION: Final = 1
MIN_VERSION: Final = 1
CAPS: Final[tuple[str, ...]] = ("check", "decide", "again", "keep_media", "lang", "space_cached", "show")


def accepts(v: object) -> bool:
    """Версия клиента подходит: целое (не `bool` и не дробное — `1.9` не версия 1) в `[MIN_VERSION, VERSION]`."""
    return isinstance(v, int) and not isinstance(v, bool) and MIN_VERSION <= v <= VERSION
