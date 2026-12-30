"""`media-transcribe doctor` — проверка установки (docs/install.md, «Если что-то не так»).

Независимые проверки; у каждой итог `ok`, `warn`, `fail` или `off`, причина и точная команда исправления. `off`
(«не подключено») — нет необязательной части: ключа Krisp (тогда и проверки моста krisp и тестовой встречи) или
моста (тогда и вход в YouTube); код выхода он не меняет. Одна проверка
упала исключением или не дождалась программы — её итог `fail` «проверка упала», остальные идут дальше. Doctor —
команда CLI, служба ей не нужна: проверки, которым нужна служба (сокет, вход в YouTube, тестовая встреча Krisp), при
выключенной службе дают `fail` «служба не запущена».

Что проверяется:
- программы Homebrew — по тому же `PATH`, что у службы в plist (нет plist — `launchagent.SERVICE_PATH`): `ffmpeg`,
  `ffprobe`, `deno`;
- текст с кадров — Apple Vision (`ocrmac`) умеет русский (`adapters/ocr.py`);
- LaunchAgent: plist есть, `plutil -lint` чистый, python из `ProgramArguments` существует; служба в launchd в
  состоянии `running`; сокет отвечает на `hello`, версия службы и `caps` — как у этого кода;
- движок расшифровки — настройки `engine` и `local_model` службы (`queue.engine` ответа `status`) и модели на Mac:
  окружение `media-transcribe setup`, отметка модели (`local_asr.MacAsr.ready`) и снимок закреплённой ревизии в
  общем кэше Hugging Face со сверкой sha256 (`MacAsr.verify`; файл, не менявшийся с отметки, заново не читается).
  Строка — какие модели готовы. Ни одной из нужных настройке — `fail`, если расшифровывать нечем (engine local или
  Krisp не подключён), иначе `warn`; готовы не все нужные — `warn` (с перечнем тех, что работают);
- PO-токены YouTube (`setup --pot`, `adapters/pot.py`) — по желанию: не поставлены — `off`;
- ключ Krisp в Связке — только наличие записи: `security find-generic-password` без `-w` и без `-g`, значение не
  читается и на экран не выходит;
- мост — через адаптер `bridge.Bridge` (тот же путь, что у службы): `krisp.list` на одну строку отвечает — модуль
  krisp готов и вход в Krisp есть; вход в YouTube — поле `queue.youtube` ответа `status`;
- тестовая встреча Krisp задана и последняя проба прошла (`queue.krisp`);
- голос `Milena` для `krisp probe --create` (`say -v ?`) — `warn`, не `fail`;
- сертификат «media-transcribe dev» в связке login;
- `~/Applications/Media Transcribe.app`: подпись валидна (`codesign --verify`), требование к подписи
  (`codesign -d -r-`, строка `designated`) — не ad-hoc и совпадает с эталоном `<MT_HOME>/app-requirement.txt`,
  который пишет `app/scripts/bundle.sh` при первой подписанной сборке; `CFBundleVersion` против
  `git rev-list --count HEAD`, если папка проекта — git-репозиторий (иначе сверка пропущена);
- команда `media-transcribe` в `PATH` (`uv tool install -e`) и ссылка навыка `~/.claude/skills/media-transcribe` —
  `warn`.

Каждая внешняя программа идёт через `proc.call` со своим пределом времени. Подмены для тестов — поля `Env`.
"""

import os
import plistlib
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol, cast

from .. import __version__
from ..app.paths import Paths
from ..app.ports import JSON
from ..core import engine, protocol, terms
from ..core import errors as E
from ..core.errors import MTError
from . import launchagent, ocr, proc
from .bridge import Bridge, installed, socket_dir
from .krisp_api import ITEM_NOT_FOUND, KEYCHAIN_SERVICE, KEYCHAIN_SERVICE_OLD
from .local_asr import MacAsr, asr_root
from .pot import Pot
from .socket_client import Client, NotRunning

OK: Final = "ok"
WARN: Final = "warn"
FAIL: Final = "fail"
OFF: Final = "off"  # «не подключено»: необязательной части нет — не сбой, код выхода не меняет

PROGRAM_TIMEOUT = 15.0  # с: `-version`, `--list-langs`, `security`, `codesign`, `git`
SAY_TIMEOUT = 45.0  # с: `say -v ?` при холодном старте молчит дольше 15 с
SOCKET_TIMEOUT = 10.0  # с: hello и status службы
BRIDGE_TIMEOUT = 60.0  # с: `krisp.list` через мост (Krisp отвечает и 12–28 с)
CERT_NAME = "media-transcribe dev"
APP_NAME = "Media Transcribe.app"
REQUIREMENT_FILE = "app-requirement.txt"  # эталон требования к подписи в корне службы (пишет bundle.sh)
SECURITY = "/usr/bin/security"
CODESIGN = "/usr/bin/codesign"
BRIDGE_CLI = "~/projects/other/browser-bridge/bin/bridge"
NOT_RUNNING = "служба не запущена"
KRISP_OFF = "Krisp не подключён"

type Run = Callable[[list[str], float], subprocess.CompletedProcess[str]]
type BridgeCall = Callable[[str, JSON], object]
type Outcome = tuple[str, str, str | None]  # итог, причина, команда исправления


class Link(Protocol):
    """Соединение со службой: ответ `hello` и запрос-ответ (`socket_client.Client`)."""

    hello: JSON

    def request(self, op: str, args: JSON | None = None) -> JSON: ...

    def close(self) -> None: ...


type Connect = Callable[[Path], Link]


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    title: str
    status: str
    detail: str
    fix: str | None = None

    def view(self) -> JSON:
        return {"name": self.name, "title": self.title, "status": self.status, "detail": self.detail, "fix": self.fix}


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return proc.call(cmd, timeout=timeout)


def _connect(path: Path) -> Link:
    return Client(path, timeout=SOCKET_TIMEOUT)


def _project() -> Path | None:
    """Папка проекта, из которой загружен пакет (`uv run` или `uv tool install -e`); копия пакета — None."""
    root = Path(__file__).resolve().parents[3]
    return root if (root / "pyproject.toml").is_file() else None


def _bridge_call() -> BridgeCall:
    return Bridge(timeout=BRIDGE_TIMEOUT).call


def _path_env() -> str:
    return os.environ.get("PATH", "")


@dataclass(slots=True)
class Env:
    """Всё, что doctor берёт снаружи; тесты подменяют поля."""

    paths: Paths
    user: Path = field(default_factory=Path.home)
    run: Run = _run
    ocr_languages: Callable[[], list[str]] = ocr.languages
    connect: Connect = _connect
    bridge_call: BridgeCall = field(default_factory=_bridge_call)
    bridge_dir: Path = field(default_factory=socket_dir)
    project: Path | None = field(default_factory=_project)
    uid: int = field(default_factory=os.getuid)
    path_env: str = field(default_factory=_path_env)
    asr: MacAsr = field(default_factory=lambda: MacAsr(asr_root()))
    pot: Pot = field(default_factory=lambda: Pot(asr_root()))

    @property
    def app(self) -> Path:
        return self.user / "Applications" / APP_NAME

    @property
    def requirement_file(self) -> Path:
        return self.paths.home / REQUIREMENT_FILE

    def in_project(self, command: str) -> str:
        """Команда, которую запускают из папки проекта."""
        return f"cd {self.project or '<папка проекта>'} && {command}"


def run_checks(env: Env) -> list[Check]:
    """Все проверки по порядку; каждая — независимо от остальных."""
    path = _service_path(env)
    checks = [
        _guard("ffmpeg", "ffmpeg", lambda: _program(env, path, "ffmpeg", ["-version"], "brew install ffmpeg")),
        _guard("ffprobe", "ffprobe", lambda: _program(env, path, "ffprobe", ["-version"], "brew install ffmpeg")),
        _guard("ocr", "текст с кадров (Apple Vision, русский)", lambda: _ocr(env)),
        _guard("deno", "deno", lambda: _program(env, path, "deno", ["--version"], "brew install deno")),
        _guard("pot", "PO-токены YouTube (по желанию)", lambda: _pot(env)),
        _guard("plist", "LaunchAgent службы", lambda: _plist(env)),
        _guard("launchd", "служба в launchd", lambda: _launchd(env)),
    ]
    link, link_error = _open_link(env)
    try:
        status, status_error = _status(link, link_error)
        key = _guard("krisp_key", "ключ Krisp в Связке", lambda: _krisp_key(env))
        off = key.status == OFF  # Krisp не подключён: мост krisp и тестовая встреча не нужны
        checks += [
            _guard("socket", "сокет службы", lambda: _socket(env, link, link_error)),
            key,
            _guard("bridge_krisp", "мост: модуль krisp", lambda: _bridge_krisp(env, off)),
            _guard("youtube", "мост: вход в YouTube", lambda: _youtube(env, status, status_error)),
            _guard("krisp_probe", "тестовая встреча Krisp", lambda: _krisp_probe(env, status, status_error, off)),
            _guard("engine", "расшифровка на Mac", lambda: _with_glossary(env, _engine(env, status, off))),
        ]
    finally:
        if link is not None:
            link.close()
    checks += [
        _guard("milena", "голос Milena для пробы", lambda: _milena(env)),
        _guard("certificate", f"сертификат «{CERT_NAME}»", lambda: _certificate(env)),
        _guard("app_signature", "подпись приложения", lambda: _app_signature(env)),
        _guard("app_build", "сборка приложения", lambda: _app_build(env)),
        _guard("command", "команда в PATH", lambda: _command(env)),
        _guard("skill", "навык для Claude Code", lambda: _skill(env)),
    ]
    return checks


def _guard(name: str, title: str, fn: Callable[[], Outcome]) -> Check:
    """Проверка не роняет остальные: исключение — `fail` «проверка упала» с причиной."""
    try:
        status, detail, fix = fn()
    except Exception as exc:
        return Check(name, title, FAIL, f"проверка упала: {_why(exc)}")
    return Check(name, title, status, detail, fix)


def _why(exc: BaseException) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        raw: object = exc.cmd
        items: list[object] = cast(list[object], raw) if isinstance(raw, list) else [raw]
        return f"{Path(str(items[0] if items else '?')).name} не ответил за {exc.timeout:g} с"
    if isinstance(exc, TimeoutError):
        return f"нет ответа за {SOCKET_TIMEOUT:g} с"
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _output(done: subprocess.CompletedProcess[str]) -> str:
    return f"{done.stdout or ''}\n{done.stderr or ''}".strip()


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else ""


# --- программы Homebrew ---


def _service_path(env: Env) -> str:
    """`PATH` службы из её plist; plist нет или он не читается — тот, что `install` записал бы."""
    try:
        data = plistlib.loads(launchagent.plist_path(env.user).read_bytes())
        value = cast(JSON, cast(JSON, data)["EnvironmentVariables"])["PATH"]
    except OSError, plistlib.InvalidFileException, KeyError, TypeError, ValueError:
        return launchagent.SERVICE_PATH
    return value if isinstance(value, str) and value else launchagent.SERVICE_PATH


def _program(env: Env, path: str, name: str, version_args: list[str], fix: str) -> Outcome:
    found = shutil.which(name, path=path)
    if found is None:
        return FAIL, f"{name} не найден в PATH службы ({path})", fix
    done = env.run([found, *version_args], PROGRAM_TIMEOUT)
    if done.returncode != 0:
        return FAIL, f"{found} не запускается: код {done.returncode}: {_first_line(_output(done))[:200]}", fix
    return OK, f"{found}: {_first_line(_output(done))[:120]}", None


def _ocr(env: Env) -> Outcome:
    fix = env.in_project("uv sync")
    try:
        langs = env.ocr_languages()
    except MTError:
        return FAIL, "ocrmac не установлен (текст с кадров в --frames describe не распознается)", fix
    if "ru-RU" not in langs:
        return FAIL, f"Apple Vision не знает ru-RU на этом Mac: {', '.join(langs[:8])}", "обновить macOS"
    return OK, "Apple Vision: ru-RU и en-US есть", None


# --- служба ---


def _install(env: Env) -> str:
    return env.in_project("uv run media-transcribe install")


def _plist(env: Env) -> Outcome:
    plist = launchagent.plist_path(env.user)
    if not plist.is_file():
        return FAIL, f"нет {plist}: служба не поставлена", _install(env)
    lint = env.run(["/usr/bin/plutil", "-lint", str(plist)], PROGRAM_TIMEOUT)
    if lint.returncode != 0:
        return FAIL, f"plutil -lint: {_first_line(_output(lint))[:200]}", _install(env)
    data = plistlib.loads(plist.read_bytes())
    args = cast(JSON, data).get("ProgramArguments") if isinstance(data, dict) else None
    python = cast(list[object], args)[0] if isinstance(args, list) and args else None
    if not isinstance(python, str):
        return FAIL, "в plist нет ProgramArguments", _install(env)
    if not os.access(python, os.X_OK):
        why = f"python службы не найден: {python} (проект перенесли или .venv удалён)"
        return FAIL, why, env.in_project("uv sync && uv run media-transcribe install")
    return OK, f"{plist.name}: python {python}", None


def _launchd(env: Env) -> Outcome:
    target = f"gui/{env.uid}/{launchagent.LABEL}"
    done = env.run(["/bin/launchctl", "print", target], PROGRAM_TIMEOUT)
    if done.returncode != 0:
        return FAIL, f"launchd не знает службу {target}", _install(env)
    m = re.search(r"^\s*state = (\S+)", done.stdout or "", re.MULTILINE)
    state = m.group(1) if m else "?"
    if state != "running":
        return FAIL, f"state = {state}; журнал: {env.paths.log}", f"tail -n 30 {env.paths.log}; затем {_install(env)}"
    return OK, "state = running", None


def _open_link(env: Env) -> tuple[Link | None, str]:
    """Соединение со службой или причина, почему его нет."""
    try:
        return env.connect(env.paths.socket), ""
    except NotRunning:
        return None, f"{NOT_RUNNING} (сокет {env.paths.socket} не отвечает)"
    except Exception as exc:  # служба зависла, сокет оборвался, ответ не JSON
        return None, f"служба не ответила на hello: {_why(exc)}"


def _socket(env: Env, link: Link | None, link_error: str) -> Outcome:
    if link is None:
        if _launchd(env)[0] == OK:  # launchd держит процесс, а сокет молчит: служба зависла или слушает другой MT_HOME
            target = f"gui/{env.uid}/{launchagent.LABEL}"
            fix = f"tail -n 30 {env.paths.log}; затем launchctl kickstart -k {target}"
            return (
                FAIL,
                f"{link_error}; при этом launchd: state = running — служба зависла или слушает другой сокет",
                fix,
            )
        return FAIL, link_error, _install(env)
    hello = link.hello
    server, v = hello.get("server"), hello.get("v")
    caps = {str(c) for c in cast(list[object], hello.get("caps") or [])}
    missing = sorted(set(protocol.CAPS) - caps)
    if server != __version__ or v != protocol.VERSION or missing:
        why = f"служба {server}, протокол {v}; у этого кода {__version__}, протокол {protocol.VERSION}"
        tail = f"; нет возможностей: {', '.join(missing)}" if missing else ""
        return WARN, f"служба на другом коде: {why}{tail}", f"{_install(env)}   # перезапуск службы на этом коде"
    return OK, f"служба {server}, протокол {v}, caps: {', '.join(sorted(caps))}", None


def _status(link: Link | None, link_error: str) -> tuple[JSON | None, str]:
    """Ответ `status` для проверок, которым нужна служба; не вышло — причина."""
    if link is None:
        return None, link_error
    try:
        return link.request("status"), ""
    except Exception as exc:
        return None, f"служба не ответила на status: {_why(exc)}"


# --- Krisp, мост, YouTube ---


def key_command(service: str = KEYCHAIN_SERVICE) -> list[str]:
    """Проверка ключа Krisp: только наличие записи. Без `-w` и `-g` security значение не читает и не печатает."""
    return [SECURITY, "find-generic-password", "-s", service, "-a", "token"]


def _krisp_key(env: Env) -> Outcome:
    service = KEYCHAIN_SERVICE
    done = env.run(key_command(service), PROGRAM_TIMEOUT)  # вывод (атрибуты записи) не показываем
    if done.returncode == ITEM_NOT_FOUND:
        service = KEYCHAIN_SERVICE_OLD
        done = env.run(key_command(service), PROGRAM_TIMEOUT)
    if done.returncode == 0:
        return OK, f"запись {service}/token есть (значение не читалось)", None
    if done.returncode == ITEM_NOT_FOUND:
        add = f"security add-generic-password -U -s {KEYCHAIN_SERVICE} -a token -w   # ключ спросит скрыто"
        return OFF, f"{KRISP_OFF}: в Связке нет записи {KEYCHAIN_SERVICE}/token", add
    return FAIL, f"security: код {done.returncode} (Связка заперта?)", "откройте «Связку ключей» и разблокируйте login"


_BRIDGE_FIX: Final[dict[str, str]] = {
    E.NO_BRIDGE: f"откройте Chrome с расширением «Мост»; проверка: {BRIDGE_CLI} status",
    E.NOT_LOGGED_IN: "войдите в app.krisp.ai в профиле Chrome, где стоит мост",
    E.PROFILE_NOT_RUNNING: f"откройте Chrome в профиле с Krisp; проверка: {BRIDGE_CLI} status",
    E.AMBIGUOUS_PROFILE: f"{BRIDGE_CLI} default <почта профиля с Krisp>",
    E.WRONG_PROFILE: f"{BRIDGE_CLI} bind krisp <почта профиля с Krisp>",
    E.SHAPE: f"обновите мост (git pull, «Обновить» в chrome://extensions); {BRIDGE_CLI} status",
}


def _bridge_off(env: Env) -> Outcome | None:
    """Моста на этой машине нет вовсе (а не «Chrome закрыт») — `off`."""
    if installed(env.bridge_dir):
        return None
    fix = "поставить расширение «Мост» (docs/install.md, шаг 5)"
    return OFF, f"мост не подключён: нет папки {env.bridge_dir}", fix


def _bridge_krisp(env: Env, krisp_off: bool) -> Outcome:
    if krisp_off:
        return OFF, KRISP_OFF, None
    off = _bridge_off(env)
    if off is not None:
        return off[0], f"{off[1]}; без него Krisp не работает, расшифровка идёт на Mac", off[2]
    try:
        res = _krisp_list(env)
    except MTError as err:
        return FAIL, f"{err.code}: {err.message}", _BRIDGE_FIX.get(err.code, f"{BRIDGE_CLI} status")
    if not isinstance(res, dict) or "rows" not in res:
        return FAIL, "мост krisp.list: ответ не той формы", _BRIDGE_FIX[E.SHAPE]
    return OK, "мост отвечает, вход в Krisp есть", None


def _krisp_list(env: Env) -> object:
    """Один повтор на временный сбой: запрос к Krisp расширение само обрывает через 20 с (приходит `INTERNAL`),
    а следующий обычно проходит."""
    args: JSON = {"page": 1, "limit": 1}
    try:
        return env.bridge_call("krisp.list", args)
    except MTError as err:
        if err.code not in {E.NETWORK, E.INTERNAL}:
            raise
    return env.bridge_call("krisp.list", args)


def _queue(env: Env, status: JSON | None, status_error: str, key: str) -> JSON | Outcome:
    """`queue.<key>` из ответа `status`; службы нет — готовый итог `fail` «служба не запущена»."""
    if status is None:
        return FAIL, status_error, "сначала исправьте проверку «сокет службы»: без неё эта не пройдёт"
    raw_queue = status.get("queue")
    queue = cast(JSON, raw_queue) if isinstance(raw_queue, dict) else {}
    raw = queue.get(key)
    return cast(JSON, raw) if isinstance(raw, dict) else {}


def _youtube(env: Env, status: JSON | None, status_error: str) -> Outcome:
    off = _bridge_off(env)
    if off is not None:
        return off
    yt = _queue(env, status, status_error, "youtube")
    if isinstance(yt, tuple):
        return yt
    logged = yt.get("logged_in")
    if logged is True:
        return OK, f"вход есть (проверено {yt.get('checked') or '?'})", None
    fix = f"{BRIDGE_CLI} bind youtube <почта профиля>; войти в YouTube в этом профиле Chrome"
    if logged is False:
        return WARN, f"нет входа: {yt.get('reason') or 'причина не указана'}", fix
    return WARN, "служба ещё не проверяла вход (раз в 2 часа и при отказе гостю)", fix


def _engine(env: Env, status: JSON | None, krisp_off: bool) -> Outcome:
    """Движок и модель на Mac. Службы нет — настройки по умолчанию (модель проверяется и без службы)."""
    raw_queue = (status or {}).get("queue")
    queue = cast(JSON, raw_queue) if isinstance(raw_queue, dict) else {}
    raw = queue.get("engine")
    conf = cast(JSON, raw) if isinstance(raw, dict) else {}
    mode = str(conf.get("mode") or engine.DEFAULTS[engine.ENGINE_SETTING])
    model = str(conf.get("model") or engine.DEFAULTS[engine.MODEL_SETTING])
    head = f"engine {mode}, local_model {model}"
    if mode == engine.KRISP:
        return OK, f"{head}: только Krisp, модель на Mac не нужна", None
    need = engine.candidates(model)
    states = {m: _model_state(env.asr, m) for m in need}
    usable = [m for m in need if states[m] is None]
    line = "; ".join(f"{m} готова" if why is None else f"{m}: {why}" for m, why in states.items())
    cache = env.asr.model_cache(usable[0]) if usable else env.asr.cache
    if len(usable) == len(need):
        return OK, f"{head}: {line} (веса в {cache})", None
    missing = [m for m in need if states[m] is not None]
    fix = "media-transcribe setup" + ("" if model == engine.MODEL_AUTO else "".join(f" --model {m}" for m in missing))
    if usable:
        rest = f"работает только {usable[0]}" if len(usable) == 1 else f"работают только {', '.join(usable)}"
        return WARN, f"{head}: {line}; {rest}", fix
    if mode == engine.LOCAL or krisp_off:
        return FAIL, f"{head}: {line}; расшифровывать нечем", fix
    return WARN, f"{head}: {line}; при отказе Krisp расшифровать будет нечем", fix


def _with_glossary(env: Env, got: Outcome) -> Outcome:
    """К строке движка — сколько терминов в файле `<MT_HOME>/glossary.yaml`, если он есть."""
    path = env.paths.home / "glossary.yaml"
    if not path.is_file():
        return got
    count = len(terms.parse_glossary(path.read_text(encoding="utf-8", errors="replace")))
    return got[0], f"{got[1]}; терминов в glossary.yaml: {count}", got[2]


def _model_state(asr: MacAsr, model: str) -> str | None:
    """Модель готова: отметка и размеры (`ready`), затем sha256 весов в кэше (`verify`). None — да."""
    missing = asr.ready(model)
    if missing is not None:
        return missing
    why = asr.verify(model, asr.model_cache(model), asr.known(model))
    return None if why is None else f"веса не сошлись с закреплёнными ({why}), запустите media-transcribe setup"


def _pot(env: Env) -> Outcome:
    if not env.pot.ready():
        return OFF, "не поставлены — YouTube чаще просит «подтвердите, что вы не бот»", "media-transcribe setup --pot"
    return OK, f"bgutil {env.pot.version() or '?'} ({env.pot.home})", None


def _krisp_probe(env: Env, status: JSON | None, status_error: str, krisp_off: bool) -> Outcome:
    if krisp_off:
        return OFF, KRISP_OFF, None
    krisp = _queue(env, status, status_error, "krisp")
    if isinstance(krisp, tuple):
        return krisp
    if krisp.get("last_probe") is None:
        return WARN, "тестовая встреча не задана: ежедневной пробы нет", "media-transcribe krisp probe --create"
    if krisp.get("ok"):
        return OK, f"проба в порядке ({krisp['last_probe']})", None
    raw_err = krisp.get("error")
    e = cast(JSON, raw_err) if isinstance(raw_err, dict) else {}
    why = f"последняя проба не прошла ({krisp['last_probe']}): {e.get('code')}: {e.get('message')}"
    return FAIL, why, "media-transcribe krisp probe"


# --- приложение и прочее ---


def _milena(env: Env) -> Outcome:
    done = env.run(["/usr/bin/say", "-v", "?"], SAY_TIMEOUT)
    if any(line.split(" ", 1)[0] == "Milena" for line in (done.stdout or "").splitlines()):
        return OK, "голос Milena установлен", None
    fix = "Системные настройки → Универсальный доступ → Устный контент → Системный голос → Управление голосами → Milena"
    return WARN, "голоса Milena нет: krisp probe --create не синтезирует речь", fix


def _certificate(env: Env) -> Outcome:
    keychain = env.user / "Library/Keychains/login.keychain-db"
    done = env.run([SECURITY, "find-identity", "-p", "codesigning", str(keychain)], PROGRAM_TIMEOUT)
    if f'"{CERT_NAME}"' in (done.stdout or ""):
        return OK, "есть в связке login", None
    why = "нет в связке login: приложение подпишется ad-hoc, разрешения сбросятся при пересборке"
    return WARN, why, env.in_project("tools/make-signing-identity.sh")


def designated(text: str) -> str | None:
    """Строка `designated => …` из вывода `codesign -d -r-`."""
    return next((line.strip() for line in text.splitlines() if line.strip().startswith("designated =>")), None)


def _rebuild(env: Env) -> str:
    return env.in_project(
        f"app/scripts/bundle.sh && ditto {shlex.quote('app/build/' + APP_NAME)} {shlex.quote(str(env.app))}"
    )


def _app_signature(env: Env) -> Outcome:  # noqa: PLR0911 — по выходу на ступень проверки подписи
    app = env.app
    if not app.is_dir():
        return WARN, f"нет {app}: приложения в строке меню нет (всё работает из консоли)", _rebuild(env)
    verify = env.run([CODESIGN, "--verify", "--deep", "--strict", str(app)], PROGRAM_TIMEOUT)
    if verify.returncode != 0:
        return FAIL, f"подпись не валидна: {_first_line(_output(verify))[:200]}", _rebuild(env)
    req = designated(_output(env.run([CODESIGN, "-d", "-r-", str(app)], PROGRAM_TIMEOUT)))
    if req is None:
        return FAIL, "codesign -d -r- не показал требование к подписи", _rebuild(env)
    if "cdhash" in req:
        why = "подпись ad-hoc: разрешение на уведомления и автозапуск сбросится при каждой пересборке"
        return FAIL, why, f"{env.in_project('tools/make-signing-identity.sh')}; затем {_rebuild(env)}"
    ref_file = env.requirement_file
    if not ref_file.is_file():
        return WARN, f"эталона нет ({ref_file}); сейчас: {req}", f"{_rebuild(env)}   # bundle.sh запишет эталон"
    ref = ref_file.read_text(encoding="utf-8").strip()
    if req != ref:
        why = f"требование к подписи изменилось — разрешения могли сброситься. Эталон: {ref}; приложение: {req}"
        return FAIL, why, f"проверьте сертификат «{CERT_NAME}» и пересоберите: {_rebuild(env)}"
    return OK, f"валидна, совпадает с эталоном: {req}", None


def _app_build(env: Env) -> Outcome:
    info = env.app / "Contents" / "Info.plist"
    if not info.is_file():
        return WARN, f"нет {info}", _rebuild(env)
    data = plistlib.loads(info.read_bytes())
    build = str(cast(JSON, data).get("CFBundleVersion")) if isinstance(data, dict) else "?"
    if env.project is None or not (env.project / ".git").exists():
        return OK, f"сборка {build}; сверка с git пропущена: папка проекта — не git-репозиторий", None
    done = env.run(["git", "-C", str(env.project), "rev-list", "--count", "HEAD"], PROGRAM_TIMEOUT)
    head = (done.stdout or "").strip() if done.returncode == 0 else ""
    if not head:
        return OK, f"сборка {build}; сверка с git пропущена: git ответил кодом {done.returncode}", None
    if build != head:
        return WARN, f"приложение собрано из другой версии кода: сборка {build}, коммитов {head}", _rebuild(env)
    return OK, f"сборка {build} = число коммитов в репозитории", None


def _command(env: Env) -> Outcome:
    fix = f"uv tool install -e {env.project or '<папка проекта>'} && uv tool update-shell"
    # `uv run` кладёт .venv проекта в начало PATH: агенту в другой папке эта копия не видна, поэтому ищем дальше
    # по PATH копию вне venv (uv tool) — она и есть та, что найдут агенты
    found = [
        hit for d in (env.path_env or "").split(os.pathsep) if d and (hit := shutil.which("media-transcribe", path=d))
    ]
    outside = [hit for hit in found if "/.venv/" not in str(Path(hit).resolve())]
    if outside:
        return OK, outside[0], None
    if found:
        return WARN, f"найдена только {found[0]} (venv проекта под uv run), а не копия uv tool", fix
    return WARN, "команды media-transcribe нет в PATH: агенты её не найдут", fix


def _skill(env: Env) -> Outcome:
    link = env.user / ".claude/skills/media-transcribe"
    if (link / "SKILL.md").is_file():
        target = f" → {link.readlink()}" if link.is_symlink() else ""
        return OK, f"{link}{target}", None
    fix = f'mkdir -p ~/.claude/skills && ln -sfn "{env.project or "<папка проекта>"}/skills/media-transcribe" {link}'
    return WARN, f"нет {link}/SKILL.md: агенты Claude Code не знают о команде", fix


# --- итог ---


def summary(checks: list[Check]) -> dict[str, int]:
    return {s: sum(1 for c in checks if c.status == s) for s in (OK, WARN, FAIL, OFF)}


_MARK: Final = {OK: "ok  ", WARN: "warn", FAIL: "FAIL", OFF: "off "}


def format_checks(checks: list[Check]) -> str:
    """Для человека: строка на проверку, под ней — что сделать; в конце — итог."""
    lines: list[str] = []
    for c in checks:
        lines.append(f"{_MARK[c.status]}  {c.title}: {c.detail}")
        if c.fix and c.status != OK:
            lines.append(f"      {'подключить' if c.status == OFF else 'исправить'}: {c.fix}")
    n = summary(checks)
    off = f", не подключено {n[OFF]}" if n[OFF] else ""
    lines.append(f"итог: ok {n[OK]}, warn {n[WARN]}, fail {n[FAIL]}{off}")
    return "\n".join(lines)
