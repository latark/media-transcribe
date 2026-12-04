"""Команда `media-transcribe` (docs/architecture.md, «CLI»).

Всё, кроме `serve`, `install` и `uninstall`, идёт в службу через сокет (ADR 0004: пишет только служба).
Коды выхода: 0 — готово, 1 — служба ответила ошибкой, 2 — неверные аргументы, 3 — служба не запущена.
"""

import argparse
import asyncio
import json
import signal
import sys
from pathlib import Path
from typing import cast

from . import __version__
from .adapters import launchagent
from .adapters.socket_client import Client, NotRunning
from .adapters.socket_server import AlreadyRunning, serve
from .adapters.store import SQLiteStore
from .app.paths import Paths
from .app.ports import JSON, Ports
from .app.service import Service
from .core import jobkey
from .core.errors import MTError

EXIT_ERROR, EXIT_USAGE, EXIT_NOT_RUNNING = 1, 2, 3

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

    st = sub.add_parser("status", help="очередь и последние задания")
    st.add_argument("--json", action="store_true", help="ответ службы как есть (JSON)")

    pause = sub.add_parser("pause", help="пауза задания или всей очереди")
    pause.add_argument("id", nargs="?", type=int)
    resume = sub.add_parser("resume", help="снять паузу задания или очереди")
    resume.add_argument("id", nargs="?", type=int)
    cancel = sub.add_parser("cancel", help="отменить задание")
    cancel.add_argument("id", type=int)
    cancel.add_argument("--delete-files", action="store_true", help="удалить и папку задания")
    rt = sub.add_parser("retry", help="повторить failed/dead с того же шага")
    rt.add_argument("id", type=int)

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
        return run_serve(paths, real_ports())
    if cmd == "install":
        print(f"служба поставлена: {launchagent.install(paths)}")
        return 0
    if cmd == "uninstall":
        print(f"служба убрана: {launchagent.uninstall()}")
        return 0
    try:
        with Client(paths.socket) as client:
            return _remote(client, cmd, args)
    except NotRunning:
        print(NOT_RUNNING, file=sys.stderr)
        return EXIT_NOT_RUNNING
    except MTError as err:
        print(f"ошибка {err.code}: {err.message}", file=sys.stderr)
        return EXIT_ERROR


def _remote(client: Client, cmd: str, args: argparse.Namespace) -> int:
    if cmd == "add":
        target: str = args.target
        if not jobkey.is_url(target):
            # Служба живёт в другой папке: путь к файлу — полный.
            target = str(Path(target).expanduser().resolve())
        req: JSON = {"target": target, "frames": args.frames, "subs": args.subs, "now": args.now}
        for name in ("every", "title", "out"):
            value = getattr(args, name)
            if value is not None:
                req[name] = str(Path(value).expanduser().resolve()) if name == "out" else value
        res = client.request("add", req)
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
    if cmd == "retry":
        client.request("retry", {"job": args.id})
        print(f"задание {args.id}: повтор")
        return 0
    raise AssertionError(cmd)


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
        lines.append(f"{job['id']}\t{job['state']}\t{job['step_label']}{pct}\t{job['title']}{tail}")
    return "\n".join(lines)


def real_ports() -> Ports:
    """Настоящие адаптеры (yt-dlp, ffmpeg, Krisp, мост). Подключаются после выноса механики — шаг 2 плана."""
    raise SystemExit("serve: настоящие адаптеры ещё не подключены (шаг 2 плана, docs/architecture.md)")


def run_serve(paths: Paths, ports: Ports) -> int:
    """Служба на переднем плане: SIGTERM и SIGINT — мягкая остановка, код 0."""

    async def go() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        paths.ensure_home()
        store = SQLiteStore(paths.db)
        try:
            await serve(Service(store, ports, paths), paths, stop)
        finally:
            store.close()

    try:
        asyncio.run(go())
    except AlreadyRunning as exc:
        print(f"serve: {exc}", file=sys.stderr)
        return EXIT_ERROR
    return 0
