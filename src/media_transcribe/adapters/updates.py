"""`media-transcribe doctor --updates` — есть ли новее закреплённых версий расшифровки на Mac (только отчёт).

Что сверяется:
- пакеты окружения расшифровки (`asr_setup.DEPS`, вида `имя==версия`) — с последней версией на PyPI
  (`https://pypi.org/pypi/<имя>/json`, поле `info.version`);
- модели (`core/local_asr.MODEL_REPOS`) — закреплённая ревизия с головой репозитория на Hugging Face
  (`https://huggingface.co/api/models/<репозиторий>`, поле `sha`);
- библиотека TinyASR, с которой собран `tinyasr-cli` (`TINYASR_LIBRARY` — коммит копии в `tinyasr-cli/tinyasr/`), — с
  головой репозитория на GitHub.

Ничего не меняет: новая версия — повод поднять закрепление руками, прогнать тесты и замеры (ADR 0009). Пакеты
самого проекта (`uv.lock`) сверяет dependabot (`.github/dependabot.yml`). Раз в неделю эту же команду гоняет
GitHub Actions (`.github/workflows/updates.yml`) и пишет итог в сводку прогона.

Сеть не ответила или ответ не тот — строка с итогом `unknown` и причиной; остальные сверки идут дальше.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, cast

from ..app.ports import JSON
from ..core import local_asr
from . import asr_setup
from .common import ssl_context

PYPI: Final = "https://pypi.org/pypi/{}/json"
HF_MODEL: Final = "https://huggingface.co/api/models/{}"
GITHUB_HEAD: Final = "https://api.github.com/repos/{}/commits/HEAD"
# Тот же коммит, что в `tinyasr-cli/tinyasr/COMMIT` (сверяет тест).
TINYASR_LIBRARY: Final = ("dkaraush/tinyasr", "39021c5372df3d311c9968583c60331e03ab097b")
TIMEOUT: Final = 20.0
CURRENT: Final = "current"
NEWER: Final = "newer"
UNKNOWN: Final = "unknown"

type Fetch = Callable[[str], JSON]


@dataclass(frozen=True)
class Update:
    kind: str  # package | model | library
    name: str
    pinned: str
    latest: str | None
    status: str  # current | newer | unknown
    reason: str = ""

    def view(self) -> JSON:
        return {"kind": self.kind, "name": self.name, "pinned": self.pinned, "latest": self.latest,
                "status": self.status, "reason": self.reason}  # fmt: skip


def fetch_json(url: str) -> JSON:
    req = urllib.request.Request(url, headers={"User-Agent": "media-transcribe", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=ssl_context()) as r:
        data = json.loads(r.read())
    if not isinstance(data, dict):
        raise ValueError("ответ не объект JSON")
    return cast(JSON, data)


def version_key(version: str) -> tuple[int, ...] | None:
    """Числовая часть версии (`2026.12.12`, `0.8.2`); предварительные (`1.0rc1`, `0.9.dev0`) — `None`."""
    if not re.fullmatch(r"\d+(\.\d+)*", version):
        return None
    return tuple(int(p) for p in version.split("."))


def _package(pin: str, fetch: Fetch) -> Update:
    name, _, pinned = pin.partition("==")
    bare = name.split("[", 1)[0]
    try:
        info = fetch(PYPI.format(urllib.parse.quote(bare)))["info"]
        latest = str(cast(JSON, info)["version"])
    except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError) as exc:
        return Update("package", bare, pinned, None, UNKNOWN, _why(exc))
    old, new = version_key(pinned), version_key(latest)
    newer = latest != pinned if old is None or new is None else new > old  # предварительную сравнить не можем
    return Update("package", bare, pinned, latest, NEWER if newer else CURRENT)


def _model(model: str, repo: str, revision: str, fetch: Fetch) -> Update:
    name = f"{model} ({repo})"
    try:
        head = str(fetch(HF_MODEL.format(repo))["sha"])
    except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError) as exc:
        return Update("model", name, revision, None, UNKNOWN, _why(exc))
    return Update("model", name, revision, head, CURRENT if head == revision else NEWER)


def _library(repo: str, revision: str, fetch: Fetch) -> Update:
    try:
        head = str(fetch(GITHUB_HEAD.format(repo))["sha"])
    except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError) as exc:
        return Update("library", repo, revision, None, UNKNOWN, _why(exc))
    return Update("library", repo, revision, head, CURRENT if head == revision else NEWER)


def _why(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def check(fetch: Fetch = fetch_json) -> list[Update]:
    found = [_package(pin, fetch) for pin in asr_setup.DEPS]
    found += [_model(m, repo, rev, fetch) for m, (repo, rev) in local_asr.MODEL_REPOS.items()]
    found.append(_library(*TINYASR_LIBRARY, fetch))
    return found


def summary(found: list[Update]) -> JSON:
    return {s: sum(u.status == s for u in found) for s in (CURRENT, NEWER, UNKNOWN)}


def format_updates(found: list[Update]) -> str:
    marks = {CURRENT: "актуально", NEWER: "есть новее", UNKNOWN: "не узнать"}
    lines: list[str] = []
    for u in found:
        if u.status == UNKNOWN:
            lines.append(f"{marks[u.status]}\t{u.name} {u.pinned}: {u.reason}")
        elif u.status == NEWER:
            lines.append(f"{marks[u.status]}\t{u.name} {u.pinned} → {u.latest}")
        else:
            lines.append(f"{marks[u.status]}\t{u.name} {u.pinned}")
    s = summary(found)
    lines.append(f"итог: актуально {s[CURRENT]}, есть новее {s[NEWER]}, не узнать {s[UNKNOWN]}")
    return "\n".join(lines)
