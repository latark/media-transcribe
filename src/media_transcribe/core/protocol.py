"""Версия протокола сокета и необязательные возможности службы (docs/reference/protocol.md, «hello»).

Одно место для службы (`adapters/socket_server.py`) и клиента CLI (`adapters/socket_client.py`); приложение на
Swift сверяется с тем же контрактом по ответу `hello`.

- `VERSION` — старшая версия, которую служба говорит; `MIN_VERSION` — самая старая, которую ещё принимает.
  Клиент с `v` вне `[MIN_VERSION, VERSION]` получает `VERSION` и закрытие соединения.
- `CAPS` — необязательные возможности этой службы. Клиент шлёт аргумент или операцию из списка, только если
  служба его назвала: старая служба неизвестный аргумент молча пропустила бы (`check` — «успех» без сверки).
- `CONTRACT` — версия контракта для сторонних программ (README, «Для программ»): поле `contract` в каждом ответе
  `--json` CLI и в `status` службы. Старшая цифра растёт при несовместимой правке (поле убрали или сменили смысл),
  младшая — когда поля и коды добавились. 1.1 — движок расшифровки (`engine`, `engine_fallback`, ADR 0009);
  1.2 — модель по памяти (`local_model` = `auto`, `model_fallback` задания); 1.3 — термины (`hotwords`: настройка,
  аргумент `add`, поле задания и `meta.json`); 1.4 — исправление терминов (`terms`, `replacements` в `meta.json`)
  и настройка `krisp_vocabulary`; 1.5 — участки без слов (`gaps`);
  1.6 — значения `tinyasr` у `local_model`, `model`, `engine`,
  `model_fallback` (ADR 0010); 1.7 — предупреждения о
  потерянной речи (`warnings` задания и `show`, `refilled`, ADR 0011); 1.8 — `add` с `again` ставит заново и
  `dead`-задание; 1.9 — `kept_audio` задания:
  сохранённый звук задания с предупреждениями и срок хранения; 1.10 — обновление (ADR 0012): `queue.update`,
  операции `update_check` и `update`, настройка `update_check`, причина паузы `update`.
"""

from typing import Final

VERSION: Final = 1
MIN_VERSION: Final = 1
CAPS: Final[tuple[str, ...]] = (
    "check", "decide", "again", "keep_media", "lang", "space_cached", "show", "engine", "hotwords", "update",
)  # fmt: skip
CONTRACT: Final = "1.10"


def accepts(v: object) -> bool:
    """Версия клиента подходит: целое (не `bool` и не дробное — `1.9` не версия 1) в `[MIN_VERSION, VERSION]`."""
    return isinstance(v, int) and not isinstance(v, bool) and MIN_VERSION <= v <= VERSION
