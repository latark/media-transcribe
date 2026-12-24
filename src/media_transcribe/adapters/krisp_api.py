# Ответы Krisp — JSON без схемы, поэтому строгий pyright не требует здесь типов у их полей (остальное — strict).
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Запросы к официальному Krisp Meeting API (https://meeting-api-docs.krisp.ai, docs/krisp-api.md).

Ключ создаёт пользователь: Krisp → Settings → Integrations → Developer Tools → API → Create (право
Write). Лежит в Связке ключей, служба `KEYCHAIN_SERVICE` (`media-transcribe-krisp`), учётная запись `token`;
нет записи — читается прежнее имя `KEYCHAIN_SERVICE_OLD`. Нет ни одной — Krisp не подключён (`NotConfigured`).
На экран и в логи ключ не выводится.

Ключ видит все встречи аккаунта, включая личные; какие из них трогать, решает `adapters/krisp_steps.py`
(журнал загрузок службы). Любой неожиданный ответ — ошибка с кодом и началом тела, без молчаливых пропусков.
"""

import json
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any

from .. import __version__
from ..core.errors import MediaError
from . import proc
from .common import ssl_context

API = "https://meeting-api.krisp.ai/v1"
KEYCHAIN_SERVICE = "media-transcribe-krisp"  # служба Связки ключей с ключом Krisp (учётная запись token)
KEYCHAIN_SERVICE_OLD = "expert-corpus-krisp"  # прежнее имя: читается, если записи с новым нет
ITEM_NOT_FOUND = 44  # код `security`, когда записи в Связке нет
CTX = ssl_context()  # python.org-сборка не видит системные сертификаты
# Cloudflare перед API отвечает «error code: 1010» на подпись клиента Python-urllib по умолчанию
USER_AGENT = f"media-transcribe/{__version__}"


class KrispError(MediaError):
    """Ошибка API Krisp. `status` — код HTTP ответа (None — ответа не было или ошибка не HTTP), `network` —
    сеть или лимит запросов не дали ответа за все попытки. По ним служба выбирает код протокола
    (`core.retry.http_code`)."""

    def __init__(self, message: str, *, status: int | None = None, network: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.network = network


class NotConfigured(KrispError):
    """Ключа нет ни под одним именем: Krisp не подключён (код `KRISP_NOT_CONFIGURED`)."""


class Processing(KrispError):
    """409: встреча ещё обрабатывается."""


KEY_TIMEOUT = 30  # `security` ждёт разблокировки Связки ключей без предела: без него шаг повис бы навсегда


def _find(service: str) -> subprocess.CompletedProcess[str]:
    try:
        return proc.call(["security", "find-generic-password", "-s", service, "-a", "token", "-w"], timeout=KEY_TIMEOUT)
    except subprocess.TimeoutExpired:
        # Связка заперта или ждёт ответа на окно доступа: нужен владелец (код NOT_LOGGED_IN — пауза очереди).
        raise KrispError(
            f"Связка ключей не отдала ключ Krisp за {KEY_TIMEOUT} с — откройте Связку ключей и разрешите доступ"
        ) from None


def _key() -> str:
    service = KEYCHAIN_SERVICE
    r = _find(service)
    if r.returncode == ITEM_NOT_FOUND:  # запертая Связка и прочие сбои прежнее имя не открывают
        service = KEYCHAIN_SERVICE_OLD
        r = _find(service)
    if r.returncode == ITEM_NOT_FOUND:
        raise NotConfigured(
            f"Krisp не подключён: в Связке ключей нет ключа (служба {KEYCHAIN_SERVICE}), см. docs/krisp-api.md. "
            "Без Krisp задания расшифровываются на Mac (настройка engine)"
        )
    key = r.stdout.strip()
    if r.returncode != 0 or not key:
        raise KrispError(f"не удалось прочитать ключ Krisp из Связки ключей (служба {service}) — см. docs/krisp-api.md")
    if not key.startswith("krsp_"):  # частая ошибка: в буфере обмена при сохранении был не ключ
        raise KrispError("в Связке ключей лежит не ключ Krisp (ключ начинается на krsp_) — сохраните заново")
    return key


def configured() -> bool:
    """Ключ Krisp есть в Связке под одним из имён. Значение не читается (`security` без `-w`): окна доступа к
    Связке нет, ключ не попадает в память службы. Для выбора движка (`core/engine.py`, режим `auto`)."""
    for service in (KEYCHAIN_SERVICE, KEYCHAIN_SERVICE_OLD):
        try:
            r = proc.call(["security", "find-generic-password", "-s", service, "-a", "token"], timeout=KEY_TIMEOUT)
        except subprocess.TimeoutExpired:
            return False
        if r.returncode == 0:
            return True
    return False


def call(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Запрос к API: ключ из Связки, повторы на 429 и сети; ошибки — `KrispError` со `status`/`network`."""
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(6):
        req = urllib.request.Request(
            API + path,
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {_key()}", "Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(req, context=CTX, timeout=120) as r:
                text = r.read().decode()
                return json.loads(text) if text else {}
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode(errors="replace")
            e.close()  # иначе соединение ответа живёт до сборки мусора
            # 429 — лимит 5 запросов/с на аккаунт; ACTION_IN_PROCESS — другой импорт ещё стартует
            if e.code == 429 or (e.code == 400 and "ACTION_IN_PROCESS" in detail):
                time.sleep(2**attempt)
                continue
            if e.code == 409:
                raise Processing(f"{method} {path}: 409 {detail}", status=409) from None
            raise KrispError(f"{method} {path}: {e.code} {detail}", status=e.code) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            # обрыв сети или TLS (13.10.2026: «UNEXPECTED_EOF_WHILE_READING» посреди долгого ожидания)
            if attempt == 5:
                raise KrispError(f"{method} {path}: сеть — {e}", network=True) from None
            time.sleep(2**attempt)
    raise KrispError(f"{method} {path}: не ответил после 6 попыток (лимит запросов или сеть)", network=True)
