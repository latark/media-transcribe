"""Подсказки к ошибкам для `--json` (docs/usage.md, «Для агентов»): код → следующий шаг и можно ли повторить.

Таблица `HINTS` — единственное место: CLI кладёт из неё поля `hint` и `retryable` в `error`. Коды двух родов:
CLI (`USAGE`, `NOT_RUNNING`, `TIMEOUT`, `CONNECTION`, `WAIT_TIMEOUT`, `JOB_*`, `DOCTOR_FAIL`, `UPDATE_FAILED`) и службы (`core/errors.py`, протокол).
Страж `tests/test_error_hints.py` сверяет таблицу с кодами, которые есть в `src`: новый код без строки — красный тест.
`retryable` — «та же команда без изменений может сработать»: `True` у сети, срока ожидания и временных сбоев.
Неизвестный код — `hint: null`, `retryable: false`. Ядро без ввода-вывода.
"""

# ruff: noqa: E501 — таблица: одна строка на код, подсказка целиком
import re
from typing import Final, NamedTuple

from . import errors as E

SCHEMA: Final = 1  # версия вида `--json`: поле `schema` в каждом ответе

# Коды, которые выдаёт только CLI (в протоколе службы их нет).
USAGE: Final = "USAGE"
NOT_RUNNING: Final = "NOT_RUNNING"
TIMEOUT: Final = "TIMEOUT"
CONNECTION: Final = "CONNECTION"
WAIT_TIMEOUT: Final = "WAIT_TIMEOUT"
JOB_FAILED: Final = "JOB_FAILED"
JOB_DEAD: Final = "JOB_DEAD"
JOB_CANCELLED: Final = "JOB_CANCELLED"
JOB_NEEDS_DECISION: Final = "JOB_NEEDS_DECISION"
DOCTOR_FAIL: Final = "DOCTOR_FAIL"
UPDATE_FAILED: Final = "UPDATE_FAILED"


class Hint(NamedTuple):
    hint: str
    retryable: bool


HINTS: Final[dict[str, Hint]] = {
    # --- CLI ---
    USAGE: Hint("Сверьтесь со справкой команды: media-transcribe <команда> --help.", False),
    NOT_RUNNING: Hint("Проверьте установку и службу: media-transcribe doctor.", False),
    TIMEOUT: Hint("Посмотрите, что со службой и очередью: media-transcribe status; тот же запрос позже может пройти.", True),
    CONNECTION: Hint("Повторите команду; не помогло — media-transcribe doctor.", True),
    WAIT_TIMEOUT: Hint("Задание идёт дальше: позже media-transcribe show <номер> или тот же add --wait.", True),
    JOB_FAILED: Hint("Временная ошибка, служба повторит сама: ждите тем же add --wait или смотрите media-transcribe show <номер>.", True),
    JOB_DEAD: Hint("Причина постоянная: media-transcribe show <номер>, устраните её и media-transcribe retry <номер>.", False),
    JOB_CANCELLED: Hint("Задание отменено; поставить заново: media-transcribe add <ссылка|файл> --again.", False),
    DOCTOR_FAIL: Hint("Покажите владельцу проверки с итогом fail и их команды fix; сами их не выполняйте.", False),
    UPDATE_FAILED: Hint("Причина — в message; подробности выше или в ~/Library/Logs/media-transcribe/update.log. "
                        "Вернуть прежнюю версию: media-transcribe update --rollback.", False),
    JOB_NEEDS_DECISION: Hint("Похожая запись уже есть: media-transcribe decide <номер> continue|cancel.", False),
    # --- служба (core/errors.py, docs/reference/protocol.md) ---
    E.VERSION: Hint("Служба и клиент разных версий: выполните media-transcribe update (или update --local).", False),
    E.BAD_REQUEST: Hint("Проверьте аргументы и ссылку: media-transcribe <команда> --help.", False),
    E.NOT_FOUND: Hint("Проверьте номер задания, ссылку или путь к файлу: media-transcribe status.", False),
    E.DUPLICATE: Hint("Такая запись уже есть: media-transcribe show <ссылка|файл>; заново — add --again.", False),
    E.NOT_ALLOWED: Hint("Площадки нет в белом списке: скачайте запись сами и добавьте файл: media-transcribe add <файл>.", False),
    E.UNSUPPORTED: Hint("Служба не умеет этого или без нужного адаптера: обновите её (media-transcribe install) и повторите.", False),
    E.SHAPE: Hint("Krisp ответил в неожиданном виде, очередь на паузе: media-transcribe doctor, затем resume после разбора.", False),
    E.NOT_LOGGED_IN: Hint("Войдите в Krisp (или YouTube) в Chrome владельца и выполните media-transcribe resume.", False),
    E.KRISP_NO_SPACE: Hint("Освободите место в Krisp (media-transcribe krisp space) и выполните media-transcribe resume.", False),
    E.KRISP_NOT_CONFIGURED: Hint("Krisp не подключён: расшифруйте на Mac (media-transcribe settings engine auto, затем retry <номер>) или добавьте ключ Krisp (docs/install.md, «Krisp»).", False),
    E.LOCAL_NOT_READY: Hint("Модель для расшифровки на Mac не поставлена: media-transcribe setup, затем media-transcribe retry <номер>.", False),
    E.DISK_FULL: Hint("Освободите место на диске Mac и выполните media-transcribe resume.", False),
    E.NO_BRIDGE: Hint("Мост браузера не отвечает: media-transcribe doctor, затем media-transcribe resume.", False),
    E.AMBIGUOUS_PROFILE: Hint("Мост стоит в нескольких профилях Chrome: привяжите один (media-transcribe doctor), затем resume.", False),
    E.PROFILE_NOT_RUNNING: Hint("Запустите нужный профиль Chrome и выполните media-transcribe resume.", False),
    E.WRONG_PROFILE: Hint("Открыт не тот профиль Chrome: откройте нужный и выполните media-transcribe resume.", False),
    E.NETWORK: Hint("Сеть или площадка отвечают с ошибкой: служба повторит сама, смотрите media-transcribe show <номер>.", True),
    E.UNAVAILABLE: Hint("Запись недоступна: проверьте ссылку в браузере или возьмите другой источник.", False),
    E.QUALITY: Hint("Расшифровка не прошла проверку качества: media-transcribe show <номер> покажет причину.", False),
    E.INTERNAL: Hint("Сбой службы: повторите один раз; не помогло — журнал ~/Library/Logs/media-transcribe/service.log.", True),
}  # fmt: skip

_MESSENGER_LINK = re.compile(r"^https?://(?:[^/?#@]*\.)?(?:t\.me|telegram\.me)(?:[:/?#]|$)", re.IGNORECASE)
_MESSENGER_HINT = Hint(
    "Скачайте вложение поста отдельно (например, навыком telegram-read) и добавьте файл: media-transcribe add <файл>.",
    False,
)


def describe(code: str, target: str | None = None) -> Hint | None:
    """Подсказка к коду; `target` — ссылка или путь команды (уточняет `NOT_ALLOWED` для ссылок на посты Telegram)."""
    if code == E.NOT_ALLOWED and target is not None and _MESSENGER_LINK.match(target.strip()):
        return _MESSENGER_HINT
    return HINTS.get(code)


def error_object(code: str, message: str, target: str | None = None) -> dict[str, object]:
    """Объект `error` в `--json`: `code`, `message`, `hint` (строка или `null`), `retryable`."""
    found = describe(code, target)
    return {
        "code": code,
        "message": message,
        "hint": found.hint if found else None,
        "retryable": found.retryable if found else False,
    }
