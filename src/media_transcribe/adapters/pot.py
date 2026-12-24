"""PO-токены YouTube по желанию: bgutil-ytdlp-pot-provider на Deno (`media-transcribe setup --pot`, docs/usage.md).

Зачем: YouTube иногда просит гостя «подтвердить, что вы не бот». PO-токен — подпись, которую делает настоящий плеер
YouTube; генератор bgutil вычисляет её сам (BotGuard), без входа в аккаунт. Автор плагина прямо пишет, что токен
проверку не обходит наверняка, а только делает её реже («Providing a PO token does not guarantee bypassing … bot
checks», README 2.0.2). Поэтому это одна ступень лестницы гостя (`subtitles.guest_ladder`), а не замена входа.

Что ставит `setup_pot` (в `<MT_ASR>/pot`, повтор безопасен):
- `plugins/<колесо>` — плагин yt-dlp из PyPI, версия и sha256 закреплены (`WHEEL_*`). yt-dlp грузит колесо прямо из
  папки `--plugin-dirs`; в окружение проекта плагин не ставится: `uv sync` его бы убрал, а без флага плагин не
  участвует в обычных заходах гостя.
- `bgutil/` — репозиторий плагина (тег `VERSION`, коммит сверяется с `SERVER_COMMIT`); генератор — его папка
  `bgutil/server` с пакетами npm (`deno install --allow-scripts=npm:canvas --frozen` в ней, как в README «Native
  (Deno)»). Её и получает плагин как `server_home`. Режим — скрипт
  (`generate_once.ts` на каждый токен, `youtubepot-bgutilscript:server_home=<папка>`): своего сервера и порта нет,
  гасить нечего. Нужен Deno ≥ 2.4.3 — он уже в Brewfile для плеера YouTube.
- `ready.json` — отметка: версия и пути.

`args` — флаги yt-dlp для ступени «PO-токен»: пусто, если генератор не поставлен. Сбой генератора — не ошибка
задания: yt-dlp пишет предупреждение и идёт без токена, дальше — следующая ступень (cookies или отказ).
"""

import hashlib
import json
import os
import shutil
import ssl
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from ..core import errors as E
from ..core.errors import MTError
from . import proc
from .common import ssl_context

VERSION: Final = "2.0.2"  # последний выпуск на 25.12.2026 (PyPI, GitHub 2026-10-07)
WHEEL_NAME: Final = f"bgutil_ytdlp_pot_provider-{VERSION}-py3-none-any.whl"
WHEEL_URL: Final = (
    "https://files.pythonhosted.org/packages/fa/ac/9da2e48eb58bbeb2c56739eed37c0e4c17b3c20c4c53a49c5a62c47a1148/"
    + WHEEL_NAME
)
WHEEL_SHA256: Final = "4f488008d25a715837df79472aad06ea052d20e14ad3a02609bbb0fbd746b8be"  # digests PyPI
SERVER_REPO: Final = "https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git"
SERVER_COMMIT: Final = "26475e9d3665b972c4aeb83b4dbaafcf64b88438"  # git ls-remote refs/tags/2.0.2
SCRIPT: Final = Path("src") / "generate_once.ts"
TIMEOUT: Final = 900.0
CHECK_TIMEOUT: Final = 60.0

type Say = Callable[[str], None]


class Pot:
    """Генератор PO-токенов в `<MT_ASR>/pot`."""

    def __init__(self, root: Path) -> None:
        self.home = root / "pot"

    @property
    def plugins(self) -> Path:
        return self.home / "plugins"

    @property
    def repo(self) -> Path:
        return self.home / "bgutil"

    @property
    def server(self) -> Path:
        return self.repo / "server"  # генератор — папка `server` репозитория (README 2.0.2, «server_home»)

    @property
    def marker(self) -> Path:
        return self.home / "ready.json"

    def ready(self) -> bool:
        return (
            self.marker.is_file()
            and (self.plugins / WHEEL_NAME).is_file()
            and (self.server / SCRIPT).is_file()
            and (self.server / "node_modules").is_dir()
        )

    def args(self) -> list[str]:
        """Флаги yt-dlp для ступени «PO-токен»; генератор не поставлен — пусто (ступень пропускается)."""
        if not self.ready():
            return []
        return [
            "--plugin-dirs", str(self.plugins),
            "--extractor-args", f"youtubepot-bgutilscript:server_home={self.server}",
        ]  # fmt: skip

    def version(self) -> str | None:
        try:
            data = json.loads(self.marker.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return None
        got = data.get("version") if isinstance(data, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        return got if isinstance(got, str) else None


def cache_dir() -> Path:
    """Кэш токенов генератора — как его считают и плагин, и `generate_once.ts` (2.0.2): `$XDG_CACHE_HOME` или
    `~/.cache`, папка `bgutil-ytdlp-pot-provider`. Доступ на запись у генератора — только сюда."""
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg is not None else Path(os.environ.get("HOME") or Path.home()) / ".cache"
    return (base / "bgutil-ytdlp-pot-provider").absolute()


def _run(cmd: list[str], what: str, timeout: float = TIMEOUT) -> str:
    """Программа с выводом в терминал (stderr); не 0 — `MTError`. Вернёт stdout."""
    try:
        r = proc.call(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise MTError(E.INTERNAL, f"{what}: не кончилось за {timeout / 60:.0f} мин") from None
    except OSError as exc:
        raise MTError(E.UNAVAILABLE, f"{what}: {exc}") from None
    if r.stderr:
        print(r.stderr, end="", file=sys.stderr)
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()
        raise MTError(E.INTERNAL, f"{what}: код {r.returncode}" + (f" ({tail[-1][:200]})" if tail else ""))
    return r.stdout or ""


def _need(program: str, hint: str) -> str:
    found = shutil.which(program)
    if found is None:
        raise MTError(E.UNAVAILABLE, f"нужен {program}: {hint}, затем setup --pot ещё раз")
    return found


def _wheel(dest: Path, fetch: Callable[[str], bytes]) -> None:
    if dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == WHEEL_SHA256:
        return
    data = fetch(WHEEL_URL)
    digest = hashlib.sha256(data).hexdigest()
    if digest != WHEEL_SHA256:
        raise MTError(E.INTERNAL, f"плагин bgutil: sha256 {digest[:12]}… не совпал с закреплённым")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(data)
    part.replace(dest)


def _download(url: str) -> bytes:
    ctx: ssl.SSLContext = ssl_context()
    with urllib.request.urlopen(url, timeout=120, context=ctx) as r:
        return r.read()


def setup_pot(pot: Pot, say: Say, fetch: Callable[[str], bytes] = _download) -> dict[str, object]:
    """Поставить плагин и генератор (git, Deno); готово — проверить и вернуть сводку для `--json`."""
    deno = _need("deno", "brew install deno")
    git = _need("git", "xcode-select --install")
    say(f"Ставлю плагин PO-токенов bgutil {VERSION} в {pot.plugins}")
    _wheel(pot.plugins / WHEEL_NAME, fetch)
    head = ""
    if (pot.repo / ".git").is_dir():
        head = _run([git, "-C", str(pot.repo), "rev-parse", "HEAD"], "git rev-parse").strip()
    if head != SERVER_COMMIT:
        if pot.repo.exists():
            shutil.rmtree(pot.repo)  # своя папка генератора другой версии — поставить заново
        say(f"Скачиваю генератор bgutil {VERSION} в {pot.repo}")
        _run([git, "-c", "advice.detachedHead=false", "clone", "--quiet", "--depth", "1", "--branch", VERSION,
              SERVER_REPO, str(pot.repo)], "git clone")  # fmt: skip
        head = _run([git, "-C", str(pot.repo), "rev-parse", "HEAD"], "git rev-parse").strip()
        if head != SERVER_COMMIT:
            raise MTError(E.INTERNAL, f"генератор bgutil: коммит {head[:12]} вместо закреплённого {SERVER_COMMIT[:12]}")
    say("Ставлю пакеты генератора (deno install)")
    # у `deno install` нет флага папки: переход в неё — в `sh`, путь — аргументом, а не текстом команды
    _run(["/bin/sh", "-c", 'cd "$1" && exec "$2" install --allow-scripts=npm:canvas --frozen', "sh",
          str(pot.server), deno], "deno install")  # fmt: skip
    # те же права, что даёт генератору плагин (`getpot_bgutil_script.py`, BgUtilScriptDenoPTP._jsrt_args)
    mods, cache = pot.server / "node_modules", cache_dir()
    got = _run([deno, "run", "--allow-env", "--allow-net", f"--allow-ffi={mods}", f"--allow-write={cache}",
                f"--allow-read={cache},{mods}", str(pot.server / SCRIPT), "--version"],
               "проверка генератора", CHECK_TIMEOUT).strip()  # fmt: skip
    deno_version = _run([deno, "--version"], "deno --version", CHECK_TIMEOUT).splitlines()[0].strip()
    at = datetime.now(UTC).isoformat(timespec="seconds")
    mark = {"version": VERSION, "commit": SERVER_COMMIT, "script": got, "deno": deno_version, "at": at}
    pot.marker.write_text(json.dumps(mark) + "\n", encoding="utf-8")
    say(f"Готово: PO-токены YouTube через bgutil {VERSION} ({deno_version}). Без них всё работает, как раньше")
    return {"pot": str(pot.home), "version": VERSION, "deno": deno_version}
