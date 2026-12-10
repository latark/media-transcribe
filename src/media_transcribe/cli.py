"""Команда `media-transcribe` (docs/architecture.md, «CLI»).

Всё, кроме `serve`, `install` и `uninstall`, идёт в службу через сокет (ADR 0004: пишет только служба).
Коды выхода: 0 — готово, 1 — служба ответила ошибкой, 2 — неверные аргументы, 3 — служба не запущена,
4 — `add`: запись уже расшифрована (реестр), задание не поставлено; заново — `add --again`.
"""

import argparse
import asyncio
import json
import signal
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import cast

from . import __version__
from .adapters import fetchers, krisp_probe, krisp_steps, launchagent
from .adapters.audio import FfmpegAudio
from .adapters.bridge import Bridge
from .adapters.chrome_profile import ChromeProfileLauncher
from .adapters.frames import FfmpegFrames
from .adapters.socket_client import Client, NotRunning
from .adapters.socket_server import AlreadyRunning, serve
from .adapters.store import SQLiteStore
from .adapters.youtube_cookies import YoutubeCookies
from .app.paths import Paths
from .app.ports import JSON, Ports
from .app.profile_wake import ProfileWake
from .app.service import Service, ServiceBroken
from .core import errors as E
from .core import jobkey
from .core.errors import MTError

EXIT_ERROR, EXIT_USAGE, EXIT_NOT_RUNNING, EXIT_ALREADY = 1, 2, 3, 4

TIMED_OUT = (
    "служба не ответила за 60 секунд. Если это место в Krisp, мост мог не открыть окно в Chrome; "
    "посмотрите: media-transcribe status"
)
NOT_RUNNING = (
    "служба media-transcribe не запущена.\n"
    "Поставить её в автозапуск: media-transcribe install; запустить разово в этом окне: media-transcribe serve"
)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="media-transcribe", description="Ссылка или файл → расшифровка и кадры")
    sub = p.add_subparsers(dest="cmd", required=True)

    add = sub.add_parser("add", help="поставить ссылку или файл в очередь")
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
    add.add_argument("--again", action="store_true", help="готовое задание с той же ссылкой — сделать заново")

    st = sub.add_parser("status", help="очередь и последние задания")
    st.add_argument("--json", action="store_true", help="ответ службы как есть (JSON)")

    pause = sub.add_parser("pause", help="пауза задания или всей очереди")
    pause.add_argument("id", nargs="?", type=int)
    resume = sub.add_parser("resume", help="снять паузу задания или очереди")
    resume.add_argument("id", nargs="?", type=int)
    cancel = sub.add_parser("cancel", help="отменить задание")
    cancel.add_argument("id", type=int)
    cancel.add_argument("--delete-files", action="store_true", help="удалить и папку задания")
    forget = sub.add_parser("forget", help="убрать готовое, отменённое или неудавшееся задание из списка")
    forget.add_argument("id", type=int)
    dec = sub.add_parser("decide", help="задание ждёт решения: похоже, запись уже расшифрована")
    dec.add_argument("id", type=int)
    dec.add_argument(
        "action", choices=["continue", "cancel"], help="continue — всё равно расшифровать, cancel — отменить"
    )
    rt = sub.add_parser("retry", help="повторить failed/dead с того же шага")
    rt.add_argument("id", type=int)

    spk = sub.add_parser(
        "speakers",
        help="имена спикеров задания: ключ=имя; без имён — список",
        description="Ключ — как в подписи transcript.md: 1, 2… У записи из кусков — <кусок>:<номер> (1:2 — второй "
        "спикер первого куска): Krisp нумерует спикеров каждого куска заново. Одно имя на несколько ключей — "
        "один человек. Пустое имя (2=) — снова «Спикер 2».",
    )
    spk.add_argument("id", type=int)
    spk.add_argument("names", nargs="*", metavar="КЛЮЧ=ИМЯ")

    krisp = sub.add_parser("krisp", help="Krisp вне заданий: место, проба")
    ksub = krisp.add_subparsers(dest="krisp_cmd", required=True)
    ksub.add_parser("space", help="занятое место в хранилище Krisp")
    probe = ksub.add_parser("probe", help="проба моста на тестовой встрече (раз в сутки служба делает её сама)")
    which = probe.add_mutually_exclusive_group()
    which.add_argument("--set", metavar="ID", dest="meeting",
                       help="id тестовой встречи (32 hex) — запомнить и проверить; пустая строка — убрать")  # fmt: skip
    which.add_argument("--create", action="store_true",
                       help=f"создать тестовую встречу «{krisp_probe.NAME}»: синтетическая речь (say), загрузка "
                            "в Krisp, затем --set на неё и проба")  # fmt: skip

    st_cmd = sub.add_parser(
        "settings",
        help="настройки службы: без аргументов — показать; ключ значение — изменить",
        description="Ключи: extra_hosts (домены через запятую, например example.org,example.com; пусто — убрать), "
        "krisp_limit_bytes (байт; 0 или пусто — вернуть умолчание).",
    )
    st_cmd.add_argument("key", nargs="?", help="extra_hosts | krisp_limit_bytes")
    st_cmd.add_argument("value", nargs="?", help="новое значение; пустая строка — вернуть умолчание")

    sub.add_parser("serve", help="служба (её запускает launchd)")
    sub.add_parser("install", help="поставить LaunchAgent")
    sub.add_parser("uninstall", help="убрать LaunchAgent")
    return p


def main(argv: list[str] | None = None) -> int:  # noqa: PLR0911 — по выходу на команду
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--version"]:
        print(__version__)
        return 0
    args = build_parser().parse_args(argv)
    paths = Paths.from_env()
    cmd: str = args.cmd
    if cmd == "serve":
        return run_serve(paths, real_ports(paths))
    if cmd in ("install", "uninstall"):
        return _launch(cmd, paths)
    try:
        if cmd == "krisp" and args.krisp_cmd == "probe" and args.create:
            return probe_create(paths)
        with Client(paths.socket) as client:
            return _remote(client, cmd, args)
    except NotRunning:
        print(NOT_RUNNING, file=sys.stderr)
        return EXIT_NOT_RUNNING
    except MTError as err:
        print(f"ошибка {err.code}: {err.message}", file=sys.stderr)
        return EXIT_ERROR
    except TimeoutError:
        print(TIMED_OUT, file=sys.stderr)
        return EXIT_ERROR
    except (OSError, ValueError) as exc:  # сокет оборвался, служба прислала не JSON
        print(f"связь со службой оборвалась ({exc}). Посмотрите: media-transcribe status", file=sys.stderr)
        return EXIT_ERROR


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


def _remote(client: Client, cmd: str, args: argparse.Namespace) -> int:  # noqa: PLR0911, PLR0912 — по выходу на команду
    if cmd == "add":
        target: str = args.target
        if not jobkey.is_url(target):
            # Служба живёт в другой папке: путь к файлу — полный.
            target = str(Path(target).expanduser().resolve())
        req: JSON = {"target": target, "frames": args.frames, "subs": args.subs, "now": args.now, "again": args.again,
               "keep_media": args.keep_media, "check": True}  # fmt: skip
        for name in ("every", "title", "out", "lang"):
            value = getattr(args, name)
            if value is not None:
                req[name] = str(Path(value).expanduser().resolve()) if name == "out" else value
        res = client.request("add", req)
        if "already" in res:
            print(format_already(cast(JSON, res["already"])))
            return EXIT_ALREADY
        job: JSON = res["job"]
        word = "уже в очереди" if res.get("existing") else "в очереди"
        print(f"{job['id']}\t{word}\t{job['key']}\t{job['title']}")
        return 0
    if cmd == "status":
        res = client.request("status")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=1))
        else:
            print(format_status(res))
        return 0
    if cmd in ("pause", "resume"):
        client.request(cmd, {} if args.id is None else {"job": args.id})
        what = "очередь" if args.id is None else f"задание {args.id}"
        print(f"{what}: {'пауза' if cmd == 'pause' else 'продолжает'}")
        return 0
    if cmd == "cancel":
        client.request("cancel", {"job": args.id, "delete_files": args.delete_files})
        print(f"задание {args.id} отменено")
        return 0
    if cmd == "forget":
        client.request("forget", {"job": args.id})
        print(f"задание {args.id} убрано из списка")
        return 0
    if cmd == "decide":
        client.request("decide", {"job": args.id, "action": args.action})
        word = "продолжает" if args.action == "continue" else "отменено"
        print(f"задание {args.id}: {word}")
        return 0
    if cmd == "retry":
        client.request("retry", {"job": args.id})
        print(f"задание {args.id}: повтор")
        return 0
    if cmd == "speakers":
        return _speakers(client, args)
    if cmd == "krisp":
        return _krisp(client, args)
    if cmd == "settings":
        return _settings(client, args)
    raise AssertionError(cmd)


def _settings(client: Client, args: argparse.Namespace) -> int:
    if args.key is None:
        print(format_settings(client.request("settings_get")))
        return 0
    if args.value is None:
        raise MTError(E.BAD_REQUEST, f'для {args.key} нужно значение; пустое — две кавычки: ""')
    client.request("settings_set", {"key": args.key, "value": settings_value(args.key, args.value)})
    print(format_settings(client.request("settings_get")))
    return 0


def settings_value(key: str, raw: str) -> object:
    """Значение из командной строки → значение `settings_set`: пусто — вернуть умолчание."""
    text = raw.strip()
    if key == "extra_hosts":
        return [h.strip() for h in text.split(",") if h.strip()]
    if key == "krisp_limit_bytes":
        if text in ("", "0"):
            return None
        if not text.isdigit():
            raise MTError(E.BAD_REQUEST, "krisp_limit_bytes — число байт, например 10737418240")
        return int(text)
    return text or None


def format_settings(res: JSON) -> str:
    hosts = cast(list[str], res.get("extra_hosts") or [])
    limit = cast(int, res["krisp_limit_bytes"])
    default = limit == res.get("krisp_limit_default_bytes")
    return "\n".join([
        f"extra_hosts\t{', '.join(hosts) if hosts else '— (только известные площадки)'}",
        f"krisp_limit_bytes\t{limit}{' (по умолчанию)' if default else ''}",
    ])  # fmt: skip


def _krisp(client: Client, args: argparse.Namespace) -> int:
    if args.krisp_cmd == "space":
        print(format_space(client.request("krisp_space", {"fresh": True})))  # из консоли — всегда свежее
        return 0
    state = client.request("krisp_probe", {} if args.meeting is None else {"meeting": args.meeting})
    print(format_probe(state))
    return _probe_exit(state)


def _probe_exit(state: JSON) -> int:
    return 0 if state.get("ok") and state.get("last_probe") else EXIT_ERROR  # пропущенная — не проверка


class _PrintCtx:
    """Ход `probe --create` в терминал: подпись шага — строкой, когда меняется. Отмена — Ctrl-C."""

    def __init__(self) -> None:
        self._last: str | None = None

    def progress(self, fraction: float | None, label: str | None = None) -> None:
        if label and label != self._last:
            self._last = label
            print(label, flush=True)

    def cancelled(self) -> bool:
        return False


def probe_create(
    paths: Paths,
    uploader: krisp_probe.Uploader | None = None,
    run: krisp_probe.Run | None = None,
    check: krisp_probe.Check | None = None,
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
            uploader or transcriber, transcriber.journal, Path(tmp), op, _PrintCtx(), run=run, check=check
        )
    print(format_probe(state))
    return _probe_exit(state)


def _speakers(client: Client, args: argparse.Namespace) -> int:
    names = parse_names(args.names)
    if names is None:
        print("speakers: ожидаю КЛЮЧ=ИМЯ, например 1=Анна или 1:2=Анна", file=sys.stderr)
        return EXIT_USAGE
    print(format_speakers(client.request("speakers", {"job": args.id, "names": names})))
    return 0


def format_status(res: JSON) -> str:
    q: JSON = res["queue"]
    reasons = ", ".join(q.get("pause_reasons") or [])
    head = f"очередь: на паузе ({reasons})" if q.get("paused") else "очередь: работает"
    lines = [f"{head}; выполняется {q.get('running', 0)}, ждёт {q.get('queued', 0)}"]
    for job in cast(list[JSON], res.get("jobs") or []):
        progress = job.get("step_progress")
        pct = f" {round(progress * 100)}%" if isinstance(progress, int | float) else ""
        err = job.get("error")
        e = cast(JSON, err) if isinstance(err, dict) else None
        tail = f" — {e['code']}: {e['message']}" if e else ""
        dup = job.get("duplicate")
        if isinstance(dup, dict):
            d = cast(JSON, dup)
            tail = (f" — похоже, уже расшифровано: {d.get('title')}, {_date(d.get('done_at'))}: {d.get('out_dir')}"
                    f"; решить: media-transcribe decide {job['id']} continue|cancel")  # fmt: skip
        lines.append(f"{job['id']}\t{job['state']}\t{job['step_label']}{pct}\t{job['title']}{tail}")
    return "\n".join(lines)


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
    """Настоящие адаптеры: yt-dlp, tg-read, файл (`fetchers.MediaFetcher`), ffmpeg (звук, кадры), Krisp (API и
    мост), вход в YouTube (мост; закрытый профиль youtube служба открывает сама). Сборка ничего не запускает и в
    сеть не ходит; ключ Krisp берётся из Связки при первом запросе к API."""
    bridge = Bridge()  # один мост на Krisp и YouTube
    transcriber, cleaner, ops = krisp_steps.from_home(paths.home, bridge)
    # временные cookies.txt — в папке службы, не в /tmp; профиль youtube не запущен — служба откроет его без окна
    youtube = YoutubeCookies(bridge, paths.home / "cookies-tmp", ProfileWake(ChromeProfileLauncher()))
    return Ports(
        fetcher=fetchers.MediaFetcher.default(paths.cache, youtube.file),
        audio=FfmpegAudio(),
        frames=FfmpegFrames(),
        transcriber=transcriber,
        cleaner=cleaner,
        krisp=ops,
        youtube=youtube,
    )


def _say(line: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {line}", flush=True)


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
        store = SQLiteStore(paths.db)
        try:
            service = Service(store, ports, paths)
            service.subscribe(journal_listener())
            _say(f"служба {__version__} запущена: {paths.socket}")
            await serve(service, paths, stop)
            _say("служба остановлена")
        finally:
            store.close()

    try:
        asyncio.run(go())
    except AlreadyRunning as exc:
        print(f"serve: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except ServiceBroken as exc:
        print(f"serve: служба остановлена после сбоев, launchd перезапустит её — {exc}", file=sys.stderr)
        return EXIT_ERROR
    return 0
