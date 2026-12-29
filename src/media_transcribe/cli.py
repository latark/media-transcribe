"""Команда `media-transcribe` (docs/architecture.md, «CLI»).

Всё, кроме `serve`, `install`, `uninstall` (с `--dry-run`, `--purge` — adapters/purge.py), `doctor`, `setup`
(окружение и модель для расшифровки на Mac — adapters/asr_setup.py) и `search` (поиск по готовым расшифровкам,
свой индекс — adapters/search_index.py), идёт в службу через сокет (ADR 0004: пишет только служба).
Коды выхода: 0 — готово, 1 — служба ответила ошибкой, 2 — неверные аргументы, 3 — служба не запущена,
4 — `add`: запись уже расшифрована (реестр), задание не поставлено; заново — `add --again`,
5 — `add --wait`: задание не дошло до готовности (failed, dead, cancelled или ждёт решения `decide`),
6 — `add --wait --timeout`: срок ожидания вышел, задание продолжает идти,
7 — `doctor`: хотя бы одна проверка установки с итогом `fail` (adapters/doctor.py; службы `doctor` не нужна).

`--json` (у всех команд, что печатают): в stdout один JSON-объект с ключами `ok`, `schema` (1) и `contract` (версия
контракта для программ, `core/protocol.py`); сбой — `{"ok": false, "error": {"code", "message", "hint",
"retryable"}, "schema": 1, "contract": "1.2"}` (`core/error_hints.py`), код выхода тот же, что без `--json`. Ход
`add --wait` — в stderr и при `--json`.
"""

import argparse
import asyncio
import json
import signal
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn, cast

from . import __version__
from .adapters import asr_setup, doctor, fetchers, krisp_probe, krisp_steps, launchagent, purge, selfupdate, updates
from .adapters.audio import FfmpegAudio
from .adapters.bridge import Bridge
from .adapters.chrome_profile import ChromeProfileLauncher
from .adapters.frames import FfmpegFrames
from .adapters.krisp_vocabulary import JOURNAL as VOCABULARY_JOURNAL
from .adapters.krisp_vocabulary import KrispVocabulary
from .adapters.local_asr import MacAsr, asr_root
from .adapters.pot import Pot, setup_pot
from .adapters.search_index import SearchIndex
from .adapters.socket_client import Client, NotRunning
from .adapters.socket_server import AlreadyRunning, serve
from .adapters.speech import SileroSpeech
from .adapters.store import SQLiteStore
from .adapters.youtube_cookies import YoutubeCookies
from .app.paths import Paths
from .app.ports import JSON, Ports
from .app.profile_wake import ProfileWake
from .app.service import Service, ServiceBroken
from .core import engine, jobkey, protocol, search
from .core import error_hints as H
from .core import errors as E
from .core.errors import MTError

EXIT_ERROR, EXIT_USAGE, EXIT_NOT_RUNNING, EXIT_ALREADY, EXIT_JOB_FAILED, EXIT_WAIT_TIMEOUT = 1, 2, 3, 4, 5, 6
EXIT_DOCTOR_FAIL = 7  # `doctor`: есть проверка с итогом fail
# Состояния, в которых `add --wait` перестаёт ждать с кодом 5 (`failed` — временная ошибка: служба повторит сама).
_STOPPED = frozenset({"failed", "dead", "cancelled"})
# Версии вида `--json` в каждом ответе: `schema` (прежнее поле) и `contract` (README, «Для программ»).
VERSIONS: dict[str, object] = {"schema": H.SCHEMA, "contract": protocol.CONTRACT}
PROGRESS_STEP = 0.1  # `add --wait` пишет ход шага в stderr, когда доля ушла вперёд хотя бы на столько

TIMED_OUT = (
    "служба не ответила за 60 секунд. Если это место в Krisp, мост мог не открыть окно в Chrome; "
    "посмотрите: media-transcribe status"
)
NOT_RUNNING = (
    "служба media-transcribe не запущена.\n"
    "Что не так с установкой и как исправить: media-transcribe doctor\n"
    "Поставить её в автозапуск (делает владелец, в папке проекта): uv run media-transcribe install"
)


class _Formatter(argparse.HelpFormatter):
    """Как обычный, но перевод строки в description и epilog сохраняется: примеры идут строкой на вызов."""

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        return "\n".join(
            super(_Formatter, self)._fill_text(line, width, indent) if line else "" for line in text.splitlines()
        )


class _Parser(argparse.ArgumentParser):
    """Ошибка аргументов с `--json` в командной строке — JSON в stdout (код выхода 2 тот же)."""

    as_json = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", _Formatter)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        if not self.as_json:
            super().error(message)
        print(_dump({"ok": False, "error": H.error_object(H.USAGE, message), **VERSIONS}))
        raise SystemExit(EXIT_USAGE)


def _dump(data: JSON) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1)


def _json_flag(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    p.add_argument("--json", action="store_true", help="машиночитаемый ответ: один JSON-объект в stdout")
    return p


def build_parser() -> argparse.ArgumentParser:  # noqa: PLR0915 — по строке на аргумент команды
    p = _Parser(
        prog="media-transcribe",
        description="Ссылка или файл → расшифровка и кадры",
        epilog="примеры:\n"
        "  # поставить и дождаться; в JSON — путь к результату\n"
        "  media-transcribe add https://youtu.be/<id> --wait --json\n"
        "  # уже расшифровано? где текст\n"
        "  media-transcribe show https://youtu.be/<id> --json\n"
        "  # очередь; что не так с установкой и как исправить\n"
        "  media-transcribe status\n"
        "  media-transcribe doctor\n"
        "\n"
        "коды выхода: 0 ок, 1 ошибка, 2 аргументы, 3 служба не запущена, 4 уже расшифровано, 5 задание не вышло, "
        "6 срок --wait, 7 doctor нашёл fail",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    add = sub.add_parser(
        "add",
        help="поставить ссылку или файл в очередь",
        epilog="примеры:\n"
        "  # в очередь, номер задания сразу\n"
        "  media-transcribe add https://youtu.be/<id>\n"
        "  # ждать конца, итог одним JSON\n"
        "  media-transcribe add https://youtu.be/<id> --wait --json\n"
        "  # файл без кадров, речь на английском\n"
        "  media-transcribe add ~/Movies/zoom.mp4 --frames none --lang en\n"
        "  # расшифровать заново (без --again — код 4)\n"
        "  media-transcribe add https://youtu.be/<id> --again",
    )
    add.add_argument("target", help="ссылка или путь к файлу")
    add.add_argument("--frames", choices=["slides", "screen", "interval", "describe", "none"], default="slides")
    add.add_argument("--every", type=int, help="секунд между кадрами (для --frames interval)")
    add.add_argument("--subs", choices=["manual", "auto", "off"], default="manual")
    add.add_argument("--title")
    add.add_argument("--out", help="папка для готового результата")
    add.add_argument("--now", action="store_true", help="срочно: первым в очереди")
    add.add_argument("--lang", help="язык речи для Krisp: ru, en, de… или auto; без него — язык ролика по площадке, "
                     "у файла — ru")  # fmt: skip
    add.add_argument("--keep-media", action="store_true", help="оставить исходный файл записи в папке результата")
    add.add_argument("--engine", choices=list(engine.ENGINES),
                     help="чем расшифровать это задание: auto — Krisp, если подключён, иначе на Mac; local — на Mac; "
                          "krisp — только Krisp; без флага — по настройке engine")  # fmt: skip
    add.add_argument("--hotword", action="append", metavar="ТЕРМИН",
                     help="термин этого задания (имя, название, англ. слово); флаг повторяется, к ним добавятся "
                          "общие из настройки hotwords. Parakeet и TinyASR учитывают их при расшифровке; после "
                          "любого движка похожие по звучанию слова исправляются")  # fmt: skip
    add.add_argument("--again", action="store_true", help="готовое или dead задание с той же ссылкой — сделать заново")
    add.add_argument("--wait", action="store_true",
                     help="ждать конца задания (события службы): ход — в stderr, в конце путь к папке результата "
                          "в stdout; код 0 готово (и с предупреждением о пропуске речи: поле warnings), 4 уже было, "
                          "5 не вышло, 6 срок ожидания")  # fmt: skip
    add.add_argument("--timeout", type=float, metavar="СЕК",
                     help="с --wait: сколько секунд ждать; по сроку код 6, задание НЕ отменяется")  # fmt: skip
    _json_flag(add)

    st = sub.add_parser("status", help="очередь и последние задания")
    _json_flag(st)

    show = sub.add_parser(
        "show",
        help="задание или готовая запись: состояние, папка результата, файлы, язык, спикеры, пропуски речи",
        description="Цель — номер задания, ссылка или путь к файлу записи. Ничего не ставит и не меняет. Строка "
        "«проверьте: пропуск …» (в --json — result.warnings) — там слышна речь без слов; «дорасшифровано на Mac» — "
        "такой участок заполнен локальной моделью.",
        epilog="примеры:\n"
        "  media-transcribe show 42\n"
        "  # job и result.dir — папка с transcript.md\n"
        "  media-transcribe show https://youtu.be/<id> --json",
    )
    show.add_argument("target", help="номер задания, ссылка или путь к файлу")
    _json_flag(show)

    pause = sub.add_parser("pause", help="пауза задания или всей очереди")
    pause.add_argument("id", nargs="?", type=int)
    _json_flag(pause)
    resume = sub.add_parser("resume", help="снять паузу задания или очереди")
    resume.add_argument("id", nargs="?", type=int)
    _json_flag(resume)
    cancel = sub.add_parser("cancel", help="отменить задание")
    cancel.add_argument("id", type=int)
    cancel.add_argument("--delete-files", action="store_true", help="удалить и папку задания")
    _json_flag(cancel)
    forget = sub.add_parser("forget", help="убрать готовое, отменённое или неудавшееся задание из списка")
    forget.add_argument("id", type=int)
    _json_flag(forget)
    dec = sub.add_parser("decide", help="задание ждёт решения: похоже, запись уже расшифрована")
    dec.add_argument("id", type=int)
    dec.add_argument(
        "action", choices=["continue", "cancel"], help="continue — всё равно расшифровать, cancel — отменить"
    )
    _json_flag(dec)
    rt = sub.add_parser("retry", help="повторить failed/dead с того же шага")
    rt.add_argument("id", type=int)
    _json_flag(rt)

    spk = sub.add_parser(
        "speakers",
        help="имена спикеров задания: ключ=имя; без имён — список",
        description="Ключ — как в подписи transcript.md: 1, 2… У записи из кусков — <кусок>:<номер> (1:2 — второй "
        "спикер первого куска): Krisp нумерует спикеров каждого куска заново. Одно имя на несколько ключей — "
        "один человек. Пустое имя (2=) — снова «Спикер 2».",
    )
    spk.add_argument("id", type=int)
    spk.add_argument("names", nargs="*", metavar="КЛЮЧ=ИМЯ")
    _json_flag(spk)

    krisp = sub.add_parser("krisp", help="Krisp вне заданий: место, проба")
    ksub = krisp.add_subparsers(dest="krisp_cmd", required=True)
    _json_flag(ksub.add_parser("space", help="занятое место в хранилище Krisp"))
    probe = ksub.add_parser("probe", help="проба моста на тестовой встрече (раз в сутки служба делает её сама)")
    which = probe.add_mutually_exclusive_group()
    which.add_argument("--set", metavar="ID", dest="meeting",
                       help="id тестовой встречи (32 hex) — запомнить и проверить; пустая строка — убрать")  # fmt: skip
    which.add_argument("--create", action="store_true",
                       help=f"создать тестовую встречу «{krisp_probe.NAME}»: синтетическая речь (say), загрузка "
                            "в Krisp, затем --set на неё и проба")  # fmt: skip
    _json_flag(probe)

    st_cmd = sub.add_parser(
        "settings",
        help="настройки службы: без аргументов — показать; ключ значение — изменить",
        description="Ключи: extra_hosts (домены через запятую, например example.org,example.com; пусто — убрать), "
        "krisp_limit_bytes (байт; 0 или пусто — вернуть умолчание), "
        "engine (auto — Krisp, если подключён, иначе на Mac; local — всегда на Mac; krisp — только Krisp), "
        "krisp_failure (что делать, когда Krisp отказал, при engine auto: local — расшифровать на Mac с пометкой; "
        "pause — пауза очереди), local_model (auto — по свободной памяти и языку задания в начале расшифровки; "
        "parakeet — точнее на английском, до ~3 ГБ памяти; tinyasr — TinyASR, до 0,3 ГБ памяти; gigaam — GigaAM v4 "
        "для русского и английского, до 2 ГБ, GigaAM Multilingual для остальных языков, до ~5 ГБ; auto берёт "
        "parakeet, при нехватке памяти — tinyasr, а если она не готова или упала — gigaam), "
        "hotwords (общие термины через запятую, например Kubernetes,Claude Code: имена, названия, английские "
        "слова; Parakeet и TinyASR учитывают их при расшифровке, после любого движка похожие по звучанию слова "
        "исправляются), krisp_vocabulary (on — слова терминов уходят в словарь Krisp; off — по умолчанию: в пробе "
        "29.12.2026 словарь на загруженные файлы не подействовал). "
        "update_check (on — по умолчанию: служба раз в сутки спрашивает GitHub о новой версии; off — нет). "
        "Пусто — вернуть умолчание.",
    )
    st_cmd.add_argument(
        "key",
        nargs="?",
        help="extra_hosts | krisp_limit_bytes | engine | krisp_failure | local_model | hotwords | krisp_vocabulary "
        "| update_check",
    )
    st_cmd.add_argument("value", nargs="?", help="новое значение; пустая строка — вернуть умолчание")
    _json_flag(st_cmd)

    doc = sub.add_parser(
        "doctor",
        help="проверить установку: программы, службу, Krisp, мост, приложение; у каждой проверки — как исправить",
        description="Независимые проверки с итогом ok, warn, fail или off (не подключено: Krisp, мост — не сбой); "
        f"служба не нужна. Код выхода 0 — fail нет, {EXIT_DOCTOR_FAIL} — есть. "
        "Ничего не меняет; ключ Krisp — только наличие записи в Связке. С --updates — только сверка закреплённых "
        "версий расшифровки на Mac с PyPI, Hugging Face и GitHub (нужна сеть, код выхода 0 при любом итоге).",
    )
    doc.add_argument("--updates", action="store_true",
                     help="есть ли новее пакеты окружения расшифровки (parakeet-mlx, onnx-asr, onnxruntime), "
                          "ревизии моделей и библиотека TinyASR; только отчёт, ничего не ставит")  # fmt: skip
    _json_flag(doc)

    su = sub.add_parser(
        "setup",
        help="поставить расшифровку на Mac: окружение Python и модели (один раз, нужна сеть)",
        description="Ставит окружение в ~/.local/share/media-transcribe (MT_ASR меняет папку), веса моделей — в общий "
        "кэш Hugging Face (HF_HUB_CACHE, HF_HOME/hub, иначе ~/.cache/huggingface/hub): модель, которая там уже есть "
        "той же ревизии, не качается заново. Проверяет место на диске и sha256 весов. Повтор безопасен: готовое "
        "пропускается. Служба не нужна.",
    )
    su.add_argument("--model", choices=list(engine.MODELS), action="append",
                    help="только эта модель (можно несколько раз); без флага — parakeet (~6 мин на час звука, "
                         "до ~3 ГБ памяти, 25 европейских языков), tinyasr (до 0,3 ГБ, пакеты русского и английского "
                         "по ~33 МБ, остальные языки докачиваются по заданию) и gigaam (запас TinyASR: GigaAM v4, "
                         "русский и английский, до 2 ГБ); по желанию "
                         "gigaam-multi (GigaAM Multilingual v2, ещё 19 языков, до ~5 ГБ памяти, 3,1 ГБ "
                         "весов); модель задания выбирают настройка local_model и язык задания")  # fmt: skip
    su.add_argument("--build-tinyasr", action="store_true",
                    help="собрать бинарь tinyasr-cli из исходников (нужен Rust), а не скачивать из релиза")  # fmt: skip
    su.add_argument("--pot", action="store_true",
                    help="ещё генератор PO-токенов YouTube (bgutil на Deno): реже проверка «вы не бот»; "
                         "по желанию")  # fmt: skip
    _json_flag(su)

    se = sub.add_parser(
        "search",
        help="поиск по готовым расшифровкам: запись, файл, минута и текст вокруг",
        description="Ищет в папке результатов (MT_OUT, по умолчанию ~/Documents/media-transcribe) абзацы "
        "transcript.md, где есть все слова запроса; регистр и диакритика не важны (ё = е), слово* — по началу "
        "слова. Служба не нужна: свой индекс SQLite FTS5 в MT_HOME догоняет папку перед каждым поиском. "
        "Ничего не найдено — код 0 и пустой список.",
        epilog="примеры:\n"
        "  media-transcribe search harness\n"
        "  # по началу слова: агент, агенты, агентов\n"
        "  media-transcribe search 'агент* память' --json",
    )
    se.add_argument("query", nargs="+", help="слова запроса")
    se.add_argument(
        "--limit", type=int, default=search.LIMIT, help=f"сколько мест вернуть (по умолчанию {search.LIMIT})"
    )
    _json_flag(se)

    up = sub.add_parser(
        "update",
        help="обновить программу до последней версии",
        description="Ставит последний релиз в папку клона и приводит в соответствие всё остальное: зависимости, "
        "службу, приложение в строке меню, команду uv tool, модели на Mac. Идущий шаг расшифровки служба сначала "
        "доделывает, очередь после обновления продолжается. Перед сменой схемы базы очереди снимается её копия.",
    )
    how = up.add_mutually_exclusive_group()
    how.add_argument("--check", action="store_true", help="только узнать, есть ли новая версия; ничего не менять")
    how.add_argument("--rollback", action="store_true", help="вернуть версию, стоявшую до последнего обновления")
    how.add_argument("--local", action="store_true",
                     help="ничего не скачивать: переприменить стоящий код (после своего git pull)")  # fmt: skip
    how.add_argument("--finish", action="store_true", help=argparse.SUPPRESS)  # вторая половина, новым кодом
    up.add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)  # замок первой половины
    up.add_argument(
        "--now", action="store_true", help="не ждать конца идущего шага: после перезапуска службы он начнётся заново"
    )
    wait_help = "сколько ждать конца идущего шага (по умолчанию %(default).0f); дольше — код выхода 6"
    up.add_argument("--wait", type=float, default=selfupdate.WAIT / 60, metavar="МИНУТ", help=wait_help)
    up.add_argument(
        "--yes",
        action="store_true",
        help="с --rollback: согласие вернуть и прежнюю базу очереди, если новая версия её сменила",
    )
    _json_flag(up)
    sub.add_parser("serve", help="служба (её запускает launchd)")
    sub.add_parser("install", help="поставить LaunchAgent")
    un = sub.add_parser(
        "uninstall",
        help="убрать LaunchAgent; с --purge — и всё остальное, с --dry-run — показать, что уберёт",
        description="Без флагов убирает только службу (LaunchAgent). --purge убирает ещё приложение в ~/Applications, "
        "корень службы (MT_HOME), журнал, команду uv tool и ссылку навыка. Никогда не трогает папку результатов "
        "(MT_OUT), сертификат подписи и ключ Krisp: как убрать их вручную, команда печатает.",
    )
    un.add_argument("--dry-run", action="store_true", help="напечатать, что убрал бы --purge, и что из этого есть; "
                    "ничего не трогать")  # fmt: skip
    un.add_argument("--purge", action="store_true", help="убрать службу, приложение, корень службы, журнал, uv tool "
                    "и ссылку навыка; без терминала нужен --yes")  # fmt: skip
    un.add_argument(
        "--yes", action="store_true", help="с --purge: не спрашивать подтверждения (обязателен без терминала)"
    )
    return p


def main(argv: list[str] | None = None) -> int:  # noqa: PLR0911, PLR0912 — по выходу на команду
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--version"]:
        print(__version__)
        return 0
    _Parser.as_json = "--json" in argv
    args = build_parser().parse_args(argv)
    paths = Paths.from_env()
    cmd: str = args.cmd
    if cmd == "serve":
        return run_serve(paths, real_ports(paths))
    if cmd == "uninstall" and (args.dry_run or args.purge):
        return purge.run_purge(paths, dry_run=args.dry_run, yes=args.yes)
    if cmd in ("install", "uninstall"):
        return _launch(cmd, paths)
    if cmd == "doctor":
        return run_updates(args) if args.updates else run_doctor(args, doctor.Env(paths))
    if cmd == "setup":
        return run_setup(args)
    if cmd == "update":
        return run_update(args, selfupdate.Env(paths, doctor=lambda: _doctor_problems(paths)))
    if cmd == "search":
        return run_search(args, paths)
    if cmd == "add" and args.timeout is not None and not args.wait:
        return _fail(args, H.USAGE, "--timeout нужен вместе с --wait", EXIT_USAGE)
    try:
        if cmd == "krisp" and args.krisp_cmd == "probe" and args.create:
            return probe_create(paths, as_json=args.json)
        with Client(paths.socket) as client:
            return _remote(client, cmd, args)
    except NotRunning:
        return _fail(args, H.NOT_RUNNING, NOT_RUNNING, EXIT_NOT_RUNNING)
    except MTError as err:
        text = f"ошибка {err.code}: {err.message}"
        return _fail(args, err.code, err.message, EXIT_ERROR, text)
    except TimeoutError:
        return _fail(args, H.TIMEOUT, TIMED_OUT, EXIT_ERROR)
    except (OSError, ValueError) as exc:  # сокет оборвался, служба прислала не JSON
        text = f"связь со службой оборвалась ({exc}). Посмотрите: media-transcribe status"
        return _fail(args, H.CONNECTION, text, EXIT_ERROR)


def _fail(args: argparse.Namespace, code: str, message: str, exit_code: int, text: str | None = None) -> int:
    """Сбой команды: без `--json` — `text` (по умолчанию message) в stderr, с ним — JSON в stdout (`hint` и
    `retryable` — из `core/error_hints.py`; ссылка команды `args.target` уточняет подсказку)."""
    if getattr(args, "json", False):
        print(_dump({"ok": False, "error": H.error_object(code, message, getattr(args, "target", None)), **VERSIONS}))
    else:
        print(text or message, file=sys.stderr)
    return exit_code


def _emit(args: argparse.Namespace, data: JSON, text: str, *, ok: bool = True) -> None:
    """Результат команды: с `--json` — объект с `ok` и данными, иначе — `text`."""
    print(_dump({"ok": ok, **data, **VERSIONS}) if args.json else text)


def run_doctor(args: argparse.Namespace, env: doctor.Env) -> int:
    """`doctor`: все проверки, итог для человека или JSON; есть `fail` — код `EXIT_DOCTOR_FAIL`."""
    checks = doctor.run_checks(env)
    failed = [c.name for c in checks if c.status == doctor.FAIL]
    data: JSON = {"checks": [c.view() for c in checks], "summary": doctor.summary(checks)}
    if failed:
        data["error"] = H.error_object(H.DOCTOR_FAIL, f"проверки с итогом fail: {', '.join(failed)}")
    _emit(args, data, doctor.format_checks(checks), ok=not failed)
    return EXIT_DOCTOR_FAIL if failed else 0


def _doctor_problems(paths: Paths) -> list[str]:
    """`doctor` в конце обновления: только то, что требует внимания."""
    checks = doctor.run_checks(doctor.Env(paths))
    bad = [c for c in checks if c.status in (doctor.WARN, doctor.FAIL)]
    return doctor.format_checks(bad).splitlines()[:-1] if bad else ["doctor: всё в порядке"]


def run_update(args: argparse.Namespace, env: selfupdate.Env) -> int:
    """`update` (ADR 0012): узнать версию, обновить, вернуть прежнюю; `--finish` — вторая половина новым кодом."""
    try:
        if args.check:
            found = selfupdate.check(env)
            _emit(args, {"update": found}, format_check(found))
            return 0
        wait = args.wait * 60
        if args.finish:
            state = selfupdate.finish(env, args.lock_fd)
        elif args.rollback:
            state = selfupdate.rollback(env, yes=args.yes, now=args.now, wait=wait)
        else:
            state = selfupdate.apply(env, local=args.local, now=args.now, wait=wait)
    except selfupdate.StillRunning as err:
        return _fail(args, H.TIMEOUT, err.message, EXIT_WAIT_TIMEOUT)
    except MTError as err:
        return _fail(args, err.code, err.message, EXIT_ERROR, f"ошибка: {err.message}")
    if state.get("status") == "failed":
        message = str(state.get("message"))
        return _fail(args, H.UPDATE_FAILED, message, EXIT_ERROR, f"обновление не доведено: {message}")
    if not args.finish:  # вторая половина пишет только ход: итог печатает первая
        _emit(args, {"update": state}, format_update(state))
    return 0


def format_check(found: JSON) -> str:
    if found["latest"] is None:
        return f"стоит {found['current']}; опубликованных версий пока нет"
    if not found["available"]:
        return f"стоит {found['current']} — это последняя версия"
    return (
        f"вышла версия {found['latest']} (стоит {found['current']}): {found['url']}\nобновить: media-transcribe update"
    )


def format_update(state: JSON) -> str:
    to = cast(JSON, state.get("to") or {}).get("version")
    if state.get("status") == "current":
        return "обновлять нечего"
    if state.get("status") == "rolled_back":
        return f"вернул версию {to}"
    return f"готово: стоит версия {to}" if to else "готово"


def run_updates(args: argparse.Namespace, fetch: updates.Fetch = updates.fetch_json) -> int:
    """`doctor --updates`: только отчёт о новых версиях — код 0 при любом итоге (сеть не ответила — `unknown`)."""
    found = updates.check(fetch)
    data: JSON = {"updates": [u.view() for u in found], "summary": updates.summary(found)}
    _emit(args, data, updates.format_updates(found))
    return 0


def run_search(args: argparse.Namespace, paths: Paths) -> int:
    """`search`: индекс догоняет папку результатов, затем поиск; служба не нужна."""
    query = " ".join(args.query)
    if search.fts_query(query) is None:
        return _fail(args, H.USAGE, "в запросе нет слов", EXIT_USAGE)
    if args.limit < 1:
        return _fail(args, H.USAGE, "--limit — число от 1", EXIT_USAGE)
    try:
        paths.ensure_home()  # служебная папка 0700, как у службы: индекс хранит тексты расшифровок
        with SearchIndex(paths.home / "search.sqlite3") as index:
            stats = index.refresh(paths.out_root)
            found = index.search(query, paths.out_root, args.limit)
    except (sqlite3.Error, OSError) as exc:
        return _fail(args, E.INTERNAL, f"индекс поиска: {exc}", EXIT_ERROR)
    _emit(args, {"query": query, "results": found, "index": stats}, format_search(found, stats))
    return 0


def format_search(found: list[dict[str, object]], stats: dict[str, int]) -> str:
    if not found:
        return f"ничего не нашлось (расшифровок в индексе: {stats['folders']})"
    lines: list[str] = []
    for r in found:
        job, file, snippet = (search.printable(r[k]) for k in ("job", "file", "snippet"))
        lines += [f"{job} — {r['time']}", f"  {file}", f"  {snippet}", ""]
    return "\n".join(lines).rstrip()


def run_setup(args: argparse.Namespace) -> int:
    """`setup`: окружение и модель для расшифровки на Mac; ход — в stderr, итог — строкой или JSON."""

    def say(line: str) -> None:
        print(line, file=sys.stderr, flush=True)

    try:
        res = asr_setup.setup(MacAsr(asr_root()), args.model or [], say, build=args.build_tinyasr)
        if args.pot:
            res["pot"] = setup_pot(Pot(asr_root()), say)
    except MTError as err:
        return _fail(args, err.code, err.message, EXIT_ERROR, f"setup: {err.message}")
    names = ", ".join(str(cast(JSON, m)["model"]) for m in cast(list[object], res["models"]))
    _emit(args, res, f"модели готовы ({names}): веса в {res['cache']}")
    return 0


def _launch(cmd: str, paths: Paths) -> int:
    try:
        if cmd == "install":
            print(f"служба поставлена: {launchagent.install(paths)}")
        else:
            print(f"служба убрана: {launchagent.uninstall()}")
    except launchagent.LaunchError as exc:
        print(f"{cmd}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    return 0


def _remote(client: Client, cmd: str, args: argparse.Namespace) -> int:  # noqa: PLR0911 — по выходу на команду
    if cmd == "add":
        return _add(client, args)
    if cmd == "status":
        res = client.request("status")
        _emit(args, res, format_status(res))
        return 0
    if cmd == "show":
        res = client.request("show", _show_request(args.target))
        _emit(args, res, format_show(res))
        return 0
    if cmd in ("pause", "resume"):
        client.request(cmd, {} if args.id is None else {"job": args.id})
        what = "очередь" if args.id is None else f"задание {args.id}"
        word = "пауза" if cmd == "pause" else "продолжает"
        _emit(args, {"job": args.id, "action": cmd}, f"{what}: {word}")
        return 0
    if cmd == "cancel":
        client.request("cancel", {"job": args.id, "delete_files": args.delete_files})
        _emit(args, {"job": args.id, "action": "cancel"}, f"задание {args.id} отменено")
        return 0
    if cmd == "forget":
        client.request("forget", {"job": args.id})
        _emit(args, {"job": args.id, "action": "forget"}, f"задание {args.id} убрано из списка")
        return 0
    if cmd == "decide":
        client.request("decide", {"job": args.id, "action": args.action})
        word = "продолжает" if args.action == "continue" else "отменено"
        _emit(args, {"job": args.id, "action": "decide", "decision": args.action}, f"задание {args.id}: {word}")
        return 0
    if cmd == "retry":
        client.request("retry", {"job": args.id})
        _emit(args, {"job": args.id, "action": "retry"}, f"задание {args.id}: повтор")
        return 0
    if cmd == "speakers":
        return _speakers(client, args)
    if cmd == "krisp":
        return _krisp(client, args)
    if cmd == "settings":
        return _settings(client, args)
    raise AssertionError(cmd)


def _show_request(raw: str) -> JSON:
    """Цель `show`: целое — номер задания, ссылка — как есть, остальное — полный путь к файлу записи."""
    if raw.isdigit():
        return {"job": int(raw)}
    if jobkey.is_url(raw):
        return {"target": raw}
    return {"target": str(Path(raw).expanduser().resolve())}


def _add(client: Client, args: argparse.Namespace) -> int:
    target: str = args.target
    if not jobkey.is_url(target):
        # Служба живёт в другой папке: путь к файлу — полный.
        target = str(Path(target).expanduser().resolve())
    req: JSON = {"target": target, "frames": args.frames, "subs": args.subs, "now": args.now, "again": args.again,
           "keep_media": args.keep_media, "check": True}  # fmt: skip
    for name in ("every", "title", "out", "lang", "engine"):
        value = getattr(args, name)
        if value is not None:
            req[name] = str(Path(value).expanduser().resolve()) if name == "out" else value
    if args.hotword:
        req["hotwords"] = engine.hotwords_value(args.hotword)
    if args.wait:
        client.request("subscribe")  # до постановки: события задания не пропадут (снимок после — перекроет раннее)
    res = client.request("add", req)
    if "already" in res:
        already = cast(JSON, res["already"])
        _emit(args, {"status": "already", "already": already, "out_dir": already.get("out_dir")},
              format_already(already))  # fmt: skip
        return EXIT_ALREADY
    job: JSON = res["job"]
    word = "уже в очереди" if res.get("existing") else "в очереди"
    line = f"{job['id']}\t{word}\t{job['key']}\t{job['title']}"
    if args.wait:
        print(line, file=sys.stderr, flush=True)
        return _wait(client, args, job)
    _emit(args, {"status": "queued", "existing": bool(res.get("existing")), "job": job}, line)
    return 0


class _Progress:
    """Ход задания строками в stderr: смена шага или подписи, и дальше каждые `PROGRESS_STEP` доли шага."""

    def __init__(self) -> None:
        self._label: str | None = None
        self._shown = -1.0

    def show(self, job: JSON) -> None:
        label = f"{job.get('state')}: {job.get('step_label')}"
        raw = job.get("step_progress")
        frac = float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else None
        if label != self._label or (frac is not None and frac - self._shown >= PROGRESS_STEP):
            self._label = label
            self._shown = frac if frac is not None else -1.0
            pct = f" {round(frac * 100)}%" if frac is not None else ""
            print(f"[{job.get('id')}] {job.get('step_label')}{pct}", file=sys.stderr, flush=True)


def _outcome(job: JSON) -> str | None:
    """Чем кончилось ожидание: `done`, `failed`/`dead`/`cancelled`, `needs_decision` (ждёт `decide`); идёт — None."""
    state = str(job.get("state"))
    if state == "done":
        return "done"
    if state in _STOPPED:
        return state
    if state == "paused" and job.get("pause_reason") == "duplicate":
        return "needs_decision"
    return None


def _next_update(client: Client, job_id: int, deadline: float | None, last: JSON) -> JSON:
    """Следующее событие про это задание; срок вышел — TimeoutError. `job.removed` — задание убрано (`cancelled`)."""
    while True:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            client.settimeout(left)
        else:
            client.settimeout(None)
        msg = client.read()
        data = msg.get("data")
        if not isinstance(data, dict) or cast(JSON, data).get("id") != job_id:
            continue
        if msg.get("event") == "job.updated":
            return cast(JSON, data)
        if msg.get("event") == "job.removed":
            return {**last, "state": "cancelled", "step_label": "убрано из списка"}


def _wait(client: Client, args: argparse.Namespace, job: JSON) -> int:
    """`add --wait`: ждёт конца задания по событиям сокета (подписка сделана до `add`), без опроса."""
    job_id = int(job["id"])
    deadline = None if args.timeout is None else time.monotonic() + float(args.timeout)
    snapshot = next(
        (j for j in cast(list[JSON], client.request("status").get("jobs") or []) if j.get("id") == job_id), job
    )
    progress = _Progress()
    current = snapshot
    while True:
        progress.show(current)
        outcome = _outcome(current)
        if outcome is not None:
            break
        try:
            current = _next_update(client, job_id, deadline, current)
        except TimeoutError:
            text = (f"срок ожидания вышел ({args.timeout:g} с); задание {job_id} продолжает идти: "
                    f"media-transcribe show {job_id}")  # fmt: skip
            if args.json:
                print(_dump({"ok": False, "status": "timeout", "job": current,
                             "error": H.error_object(H.WAIT_TIMEOUT, text), **VERSIONS}))  # fmt: skip
            else:
                print(text, file=sys.stderr)
            return EXIT_WAIT_TIMEOUT
    if outcome == "done":
        fallback = current.get("engine_fallback")
        if isinstance(fallback, dict) and not args.json:
            f = cast(JSON, fallback)
            print(f"Krisp не ответил ({f.get('reason')}): расшифровано на Mac", file=sys.stderr)
        if not args.json and (check := _check_text(current)):
            print(f"Готово, но {check}", file=sys.stderr)
        _emit(args, {"status": "done", "job": current, "out_dir": current.get("out_dir")}, str(current.get("out_dir")))
        return 0
    return _wait_failed(args, current, outcome)


def _wait_failed(args: argparse.Namespace, job: JSON, outcome: str) -> int:
    err = job.get("error")
    e = cast(JSON, err) if isinstance(err, dict) else {}
    why = f"{e.get('code')}: {e.get('message')}" if e else str(job.get("step_label"))
    if outcome == "needs_decision":
        text = (f"задание {job['id']} ждёт решения (похожая запись уже есть): "
                f"media-transcribe decide {job['id']} continue|cancel")  # fmt: skip
    elif outcome == "failed":
        text = (f"задание {job['id']}: временная ошибка ({why}); служба повторит сама. Ждать дальше: "
                f"add --wait с той же ссылкой (то же задание) или media-transcribe show {job['id']}")  # fmt: skip
    else:
        text = f"задание {job['id']}: {outcome} — {why}"
    if args.json:
        print(_dump({"ok": False, "status": outcome, "job": job,
                     "error": H.error_object(f"JOB_{outcome.upper()}", text), **VERSIONS}))  # fmt: skip
    else:
        print(text, file=sys.stderr)
    return EXIT_JOB_FAILED


def _settings(client: Client, args: argparse.Namespace) -> int:
    if args.key is None:
        res = client.request("settings_get")
        _emit(args, {"settings": res}, format_settings(res))
        return 0
    if args.value is None:
        raise MTError(E.BAD_REQUEST, f'для {args.key} нужно значение; пустое — две кавычки: ""')
    client.request("settings_set", {"key": args.key, "value": settings_value(args.key, args.value)})
    res = client.request("settings_get")
    _emit(args, {"settings": res}, format_settings(res))
    return 0


def settings_value(key: str, raw: str) -> object:  # noqa: PLR0911 — по ветке на ключ
    """Значение из командной строки → значение `settings_set`: пусто — вернуть умолчание."""
    text = raw.strip()
    if key == "extra_hosts":
        return [h.strip() for h in text.split(",") if h.strip()]
    if key == engine.HOTWORDS_SETTING:
        return engine.hotwords_value(text.split(",")) or None
    if key in engine.CHOICES:
        return engine.check(key, text)
    if key == "update_check":
        return _on_off(key, text)
    if key == "krisp_limit_bytes":
        if text in ("", "0"):
            return None
        if not text.isdigit():
            raise MTError(E.BAD_REQUEST, "krisp_limit_bytes — число байт, например 10737418240")
        return int(text)
    return text or None


def _on_off(key: str, text: str) -> bool | None:
    if text not in ("", "on", "off"):
        raise MTError(E.BAD_REQUEST, f"{key} — on или off")
    return None if text == "" else text == "on"


def format_settings(res: JSON) -> str:
    hosts = cast(list[str], res.get("extra_hosts") or [])
    limit = cast(int, res["krisp_limit_bytes"])
    default = limit == res.get("krisp_limit_default_bytes")
    known = "; ".join(
        f"{s['title']} ({', '.join(s['domains'])})" for s in cast(list[dict[str, Any]], res.get("known_sites") or [])
    )
    return "\n".join(([f"известные площадки\t{known}"] if known else []) + [
        f"extra_hosts\t{', '.join(hosts) if hosts else '— (только известные площадки)'}",
        f"krisp_limit_bytes\t{limit}{' (по умолчанию)' if default else ''}",
        *(f"{key}\t{res[key]}{' (по умолчанию)' if res[key] == engine.DEFAULTS[key] else ''}"
          for key in engine.CHOICES if isinstance(res.get(key), str)),
        *([f"hotwords\t{', '.join(cast(list[str], res['hotwords'])) or '—'}"] if "hotwords" in res else []),
        *([f"update_check\t{'on' if res['update_check'] else 'off'}"] if "update_check" in res else []),
        *([f"расшифровка на Mac\t{res['local_hint']}"] if res.get("local_hint") else []),
    ])  # fmt: skip


def _krisp(client: Client, args: argparse.Namespace) -> int:
    if args.krisp_cmd == "space":
        space = client.request("krisp_space", {"fresh": True})  # из консоли — всегда свежее
        _emit(args, {"space": space}, format_space(space))
        return 0
    state = client.request("krisp_probe", {} if args.meeting is None else {"meeting": args.meeting})
    return _probe_done(args, state)


def _probe_done(args: argparse.Namespace, state: JSON) -> int:
    code = _probe_exit(state)
    _emit(args, {"probe": state}, format_probe(state), ok=code == 0)
    return code


def _probe_exit(state: JSON) -> int:
    return 0 if state.get("ok") and state.get("last_probe") else EXIT_ERROR  # пропущенная — не проверка


class _PrintCtx:
    """Ход `probe --create` в терминал: подпись шага — строкой, когда меняется. Отмена — Ctrl-C."""

    def __init__(self, *, to_stderr: bool = False) -> None:
        self._last: str | None = None
        self._to_stderr = to_stderr  # с --json stdout — только итоговый объект

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        if label and label != self._last:
            self._last = label
            print(label, file=sys.stderr if self._to_stderr else sys.stdout, flush=True)

    def cancelled(self) -> bool:
        return False


def probe_create(
    paths: Paths,
    uploader: krisp_probe.Uploader | None = None,
    run: krisp_probe.Run | None = None,
    check: krisp_probe.Check | None = None,
    *,
    as_json: bool = False,
) -> int:
    """`krisp probe --create` (adapters/krisp_probe.py): загрузка — из этого процесса, настройку и пробу делает
    служба (операция `krisp_probe`, каждый раз новое соединение: ожидание Krisp идёт минуты). `uploader`, `run`,
    `check` — подмены для тестов."""

    def op(meeting: str | None) -> JSON:
        with Client(paths.socket) as client:
            return client.request("krisp_probe", {} if meeting is None else {"meeting": meeting})

    transcriber, _, _ = krisp_steps.from_home(paths.home)
    with tempfile.TemporaryDirectory(prefix="mt-probe-") as tmp:
        state = krisp_probe.create(
            uploader or transcriber,
            transcriber.journal,
            Path(tmp),
            op,
            _PrintCtx(to_stderr=as_json),
            run=run,
            check=check,
        )
    return _probe_done(argparse.Namespace(json=as_json), state)


def _speakers(client: Client, args: argparse.Namespace) -> int:
    names = parse_names(args.names)
    if names is None:
        return _fail(args, H.USAGE, "speakers: ожидаю КЛЮЧ=ИМЯ, например 1=Анна или 1:2=Анна", EXIT_USAGE)
    res = client.request("speakers", {"job": args.id, "names": names})
    _emit(args, {"job": args.id, **res}, format_speakers(res))
    return 0


def format_status(res: JSON) -> str:
    q: JSON = res["queue"]
    reasons = ", ".join(q.get("pause_reasons") or [])
    head = f"очередь: на паузе ({reasons})" if q.get("paused") else "очередь: работает"
    lines = [f"{head}; выполняется {q.get('running', 0)}, ждёт {q.get('queued', 0)}"]
    eng = cast(JSON, q["engine"]) if isinstance(q.get("engine"), dict) else None
    if eng is not None:
        down = f"; Krisp недоступен до {_date(eng['krisp_down_until'])}" if eng.get("krisp_down_until") else ""
        lines.append(f"движок: {eng.get('mode')}, при отказе Krisp — {eng.get('krisp_failure')}, "
                     f"модель {eng.get('model')}{down}")  # fmt: skip
    update = cast(JSON, q["update"]) if isinstance(q.get("update"), dict) else {}
    if update.get("state") == "running":
        lines.append("идёт обновление программы")
    elif update.get("available"):
        lines.append(f"вышла версия {update.get('latest')}: media-transcribe update")
    for job in cast(list[JSON], res.get("jobs") or []):
        progress = job.get("step_progress")
        pct = f" {round(progress * 100)}%" if isinstance(progress, int | float) else ""
        err = job.get("error")
        e = cast(JSON, err) if isinstance(err, dict) else None
        tail = f" — {e['code']}: {e['message']}" if e else ""
        if not e and (check := _check_text(job)):
            tail = f" — {check}"
        dup = job.get("duplicate")
        if isinstance(dup, dict):
            d = cast(JSON, dup)
            tail = (f" — похоже, уже расшифровано: {d.get('title')}, {_date(d.get('done_at'))}: {d.get('out_dir')}"
                    f"; решить: media-transcribe decide {job['id']} continue|cancel")  # fmt: skip
        lines.append(f"{job['id']}\t{job['state']}\t{job['step_label']}{pct}\t{job['title']}{tail}")
    return "\n".join(lines)


def _check_text(item: JSON) -> str | None:
    """Предупреждения `warnings` задания или результата одной фразой: «проверьте: пропуск 0:20–0:45»."""
    found = [str(w.get("message")) for w in cast(list[JSON], item.get("warnings") or [])]
    return "проверьте: " + ", ".join(found) if found else None


def _kept_lines(job: JSON | None) -> list[str]:
    """Сохранённый звук задания с предупреждениями (`kept_audio`) — строка `show`; не хранится — ничего."""
    kept = (job or {}).get("kept_audio")
    if not isinstance(kept, dict):
        return []
    k = cast(JSON, kept)
    return [f"звук сохранён до {_date(k.get('until'))}: {k.get('path')}"]


def format_show(res: JSON) -> str:
    """`show` для человека: id, состояние, название, дата, папка, файлы, длительность, язык, спикеры."""
    job = cast(JSON, res["job"]) if isinstance(res.get("job"), dict) else None
    reg = cast(JSON, res["registry"]) if isinstance(res.get("registry"), dict) else None
    out = cast(JSON, res["result"]) if isinstance(res.get("result"), dict) else None
    lines = [f"ключ: {res.get('key')}"]
    if job is not None:
        progress = job.get("step_progress")
        pct = f" {round(progress * 100)}%" if isinstance(progress, int | float) else ""
        lines.append(f"задание: {job['id']}, {job['state']}, {job['step_label']}{pct}")
        if isinstance(job.get("error"), dict):
            e = cast(JSON, job["error"])
            lines.append(f"ошибка: {e.get('code')}: {e.get('message')}")
    lines += _kept_lines(job)
    title = (out or {}).get("title") or (job or {}).get("title") or (reg or {}).get("title")
    lines.append(f"название: {title}")
    done = (reg or {}).get("done_at") or ((job or {}).get("updated") if (job or {}).get("state") == "done" else None)
    lines.append(f"дата: {_date(done)}" if done else "дата: —")
    if out is None:
        lines.append("папка результата: нет")
        return "\n".join(lines)
    lines.append(f"папка: {out['out_dir']}")
    for name, label in (("transcript", "transcript.md"), ("words", "words.json"), ("meta", "meta.json")):
        lines.append(f"{label}: {out.get(name) or '—'}")
    slides = f"{out['slides']} ({out['slides_count']} кадров)" if out.get("slides") else "—"
    lines.append(f"slides/: {slides}")
    dur = out.get("duration")
    lines.append(f"длительность: {_hms(dur)}" if isinstance(dur, int | float) else "длительность: —")
    lines.append(f"язык: {out.get('language') or '—'}")
    lines.append(f"движок: {out.get('engine') or '—'}")
    fallback = out.get("engine_fallback")
    if isinstance(fallback, dict):
        f = cast(JSON, fallback)
        lines.append(f"расшифровано на Mac вместо Krisp: {f.get('reason')}: {f.get('message')}")
    swap = out.get("model_fallback")
    if isinstance(swap, dict):
        f = cast(JSON, swap)
        lines.append(f"модель {f.get('from')} заменена на {f.get('to') or engine.GIGAAM}: {f.get('reason')}")
    warnings = cast(list[JSON], out.get("warnings") or [])
    for w in warnings:
        heard = w.get("speech_seconds")
        what = "речь не проверена" if heard is None else f"речи {heard:.0f} с без слов"
        lines.append(f"проверьте: {w.get('message')} ({what})")
    for part in cast(list[JSON], out.get("refilled") or []):
        span = f"{_hms(part['start'])}–{_hms(part['end'])}"
        lines.append(f"дорасшифровано на Mac: {span} ({part.get('model')}, слов: {part.get('words')})")
    missing = {(w.get("start"), w.get("end")) for w in warnings}
    for gap in cast(list[JSON], out.get("gaps") or []):
        if (gap.get("start"), gap.get("end")) in missing:
            continue
        heard = gap.get("speech_seconds")
        what = "речь не проверена" if heard is None else f"речи {heard:.0f} с — не пропуск"
        lines.append(f"без слов: {_hms(gap['start'])}–{_hms(gap['end'])} ({what})")
    speakers = cast(JSON, out.get("speakers") or {})
    lines.append("спикеры: " + (", ".join(f"{k}={v}" for k, v in speakers.items()) if speakers else "—"))
    return "\n".join(lines)


def _hms(seconds: float) -> str:
    total = round(seconds)
    h, rest = divmod(total, 3600)
    m, sec = divmod(rest, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def format_already(already: JSON) -> str:
    """Ответ `add` «уже расшифровано»: дата, папка и как сделать заново."""
    return f"уже расшифровано {_date(already.get('done_at'))}: {already.get('out_dir')}; заново — --again"


def _date(iso: object) -> str:
    """ISO-время службы → «09.12.2026» по местному времени; не дата — как есть."""
    if not isinstance(iso, str):
        return "?"
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d.%m.%Y")
    except ValueError:
        return iso


def parse_names(items: list[str]) -> dict[str, str] | None:
    """`1=Анна 1:2=Борис` → {"1": "Анна", "1:2": "Борис"}; элемент без `=` или с пустым ключом — None."""
    names: dict[str, str] = {}
    for item in items:
        key, sep, name = item.partition("=")
        if not sep or not key.strip():
            return None
        names[key.strip()] = name.strip()
    return names


def format_speakers(res: JSON) -> str:
    raw = res.get("speakers")
    labels = cast(JSON, raw) if isinstance(raw, dict) else {}
    if not labels:
        return "спикеров нет"
    return "\n".join(f"{key}\t{label}" for key, label in labels.items())


def format_space(space: JSON) -> str:
    used, n, limit = space.get("used_bytes"), space.get("meetings"), space.get("limit_bytes")
    head = f"Krisp: занято {used / 1e9:.2f} ГБ" if isinstance(used, int) else "Krisp: занято ?"
    tail = f" из {limit / 1e9:.0f} ГБ" if isinstance(limit, int) and limit > 0 else ""
    return f"{head}{tail}, встреч {n}"


def format_probe(state: JSON) -> str:
    if state.get("last_probe") is None:
        return (f"проба Krisp не идёт: {state.get('skipped') or 'нет тестовой встречи'}. "
                "Задать: media-transcribe krisp probe --set <id встречи>")  # fmt: skip
    if state.get("ok"):
        return f"проба Krisp: в порядке ({state['last_probe']})"
    err = state.get("error")
    e = cast(JSON, err) if isinstance(err, dict) else {}
    return f"проба Krisp не прошла ({state['last_probe']}): {e.get('code')}: {e.get('message')}"


def real_ports(paths: Paths) -> Ports:
    """Настоящие адаптеры: yt-dlp, файл (`fetchers.MediaFetcher`), ffmpeg (звук, кадры), Krisp (API и
    мост), вход в YouTube (мост; закрытый профиль youtube служба открывает сама), расшифровка на Mac (процесс модели
    в окружении `setup`). Сборка ничего не запускает и в
    сеть не ходит; ключ Krisp берётся из Связки при первом запросе к API."""
    bridge = Bridge()  # один мост на Krisp и YouTube
    transcriber, cleaner, ops = krisp_steps.from_home(paths.home, bridge)
    # временные cookies.txt — в папке службы, не в /tmp; профиль youtube не запущен — служба откроет его без окна
    youtube = YoutubeCookies(bridge, paths.home / "cookies-tmp", ProfileWake(ChromeProfileLauncher()))
    return Ports(
        fetcher=fetchers.MediaFetcher.default(youtube.file, Pot(asr_root()).args),
        audio=FfmpegAudio(),
        frames=FfmpegFrames(),
        vocabulary=KrispVocabulary(paths.home / VOCABULARY_JOURNAL, bridge),
        transcriber=transcriber,
        cleaner=cleaner,
        krisp=ops,
        youtube=youtube,
        local=MacAsr(asr_root()),
        speech=SileroSpeech(asr_root()),
        updates=selfupdate.ServiceUpdates(paths),
    )


def _say(line: str) -> None:
    print(f"[{datetime.now().astimezone():%Y-%m-%d %H:%M:%S}] {line}", flush=True)


def journal_listener() -> Callable[[str, JSON], None]:
    """Журнал службы (stdout → service.log под launchd): смена состояния задания и уведомления, без хода шага."""
    seen: dict[int, str] = {}

    def on(event: str, data: JSON) -> None:
        if event == "job.updated":
            state = f"{data.get('state')}/{data.get('step')}"
            if seen.get(data["id"]) == state:
                return
            seen[data["id"]] = state
            err = data.get("error")
            e = cast(JSON, err) if isinstance(err, dict) else None
            tail = f" — {e.get('code')}: {e.get('message')}" if e else ""
            _say(f"задание {data['id']} {data.get('state')} (шаг {data.get('step')}) {data.get('key')}{tail}")
        elif event == "alert":
            _say(f"{data.get('level')} {data.get('code')}: {data.get('title')} — {data.get('body')}")

    return on


def run_serve(paths: Paths, ports: Ports) -> int:
    """Служба на переднем плане: SIGTERM и SIGINT — мягкая остановка, код 0. Исполнитель сдался после
    `CRASH_LIMIT` сбоев подряд (`ServiceBroken`) — код 1: launchd перезапустит службу."""

    async def go() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        paths.ensure_home()
        with SQLiteStore(paths.db) as store:
            service = Service(store, ports, paths)
            service.subscribe(journal_listener())
            _say(f"служба {__version__} запущена: {paths.socket}")
            await serve(service, paths, stop)
            _say("служба остановлена")

    try:
        asyncio.run(go())
    except AlreadyRunning as exc:
        print(f"serve: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except ServiceBroken as exc:
        print(f"serve: служба остановлена после сбоев, launchd перезапустит её — {exc}", file=sys.stderr)
        return EXIT_ERROR
    return 0
