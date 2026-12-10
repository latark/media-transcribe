# pyright: basic
"""Убрать в корзину Krisp встречи, которые создал импорт ЭТОГО задания (themis-0010).

Своя встреча — только из журнала импорта задания (`--imports`): событие `ready` нашего импорта с её ID и
названием загрузки на `corpus:` (`krisp.own_meetings`). Журнал действий (`fetched`, `transcribed`,
`trashed`) уборка не читает: `corpus krisp fetch` пишет туда любую встречу, и до 15.10.2026 так могла
уйти навсегда личная встреча владельца (themis-0002). Ключ Krisp — владельца и видит все его встречи.

Только в корзину, без «Delete forever» (решение владельца 15.10.2026, через Зевса): ошибку можно вернуть
из корзины, а сама корзина Krisp очищается через 30 дней («deleted in 30 days»). До того она занимает
место тарифа — у корзины свой счётчик. «Empty trash» не трогать: там могут быть встречи владельца.

`--keep` — режим «не удалять»: проверить, что встречи наши, и ничего не нажимать (браузер не открывается).

Нынешнее название для проверки не годится: после расшифровки Krisp сам переименовывает встречу по
содержанию. Поэтому своя — по ID и названию при загрузке из журнала импорта; ID — и в адресе страницы
(`/m/<слаг>--<ID>`).

В официальном API удаления нет, поэтому — через интерфейс: страница встречи → «⋯» → «Move to trash».
Работает через общий демон CDP (браузер — из `~/.config/cdp-daemon/default.json`, с 04.12.2026 Chrome) в фоновой рабочей вкладке, окно на экран не выводится: включаем
эмуляцию фокуса (`/open {focus:true}`; после работы выключаем — вкладка общая) и жмём настоящими
событиями `Input.dispatchMouseEvent`. Пока расшифровка встречи в очереди, Krisp держит «Move to trash»
неактивной (`disabled`) — такую встречу пропускаем с сообщением, повторить позже.

Запускает посредник (metis-0034) или владелец, не роли Пантеона (guard, corpus-role). Посредник — по пути
из своей копии, `python3 -I`, рабочая папка — папка задания; хватает стандартной библиотеки и пакета
media_transcribe из той же копии (src/; перенесено из expert-corpus 04.12.2026).

    python3 tools/krisp_trash.py --imports <журнал импорта задания> [--keep] <ID встречи> [<ID> …]

Код выхода: 0 — все в корзине (или проверены при --keep), 1 — что-то не убрано, 2 — нет журнала импорта.
Встречи, загруженные до 15.10.2026, есть только в старом общем журнале `state/krisp/journal.jsonl`: его
можно передать в `--imports` вручную — из него в счёт идут тоже только `ready` с названием на `corpus:`.
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from media_transcribe.adapters import krisp_api as krisp

sys.path.insert(0, str(Path(__file__).resolve().parent))  # tools/cdp_default.py: под -I папки скрипта нет в пути
from cdp_default import BROWSER, DAEMON  # браузер и порт — из ~/.config/cdp-daemon/default.json (Chrome, 04.12.2026)

CENTER = "const r=el.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2,disabled:!!el.disabled}"


def _cdp_token():  # пароль демона CDP (~/.claude/tools/cdp-daemon.mjs, с 27.10.2026); значение не печатаем
    try:
        token = (Path.home() / ".config" / "cdp-daemon" / "token").read_text().strip()
    except OSError:
        token = ""
    if not token:
        raise SystemExit(
            f"нет пароля демона ~/.config/cdp-daemon/token — запусти `node ~/.claude/tools/cdp-daemon.mjs {BROWSER}`"
        )
    return token


def call(path: str, body: dict | None = None, timeout: int = 90):
    req = urllib.request.Request(
        DAEMON + path,
        data=json.dumps(body).encode() if body is not None else None,
        method="POST" if body is not None else "GET",
        headers={"content-type": "application/json", "X-CDP-Token": _cdp_token()},
    )
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise SystemExit(
                f"демон CDP отклонил пароль (401) — проверь ~/.config/cdp-daemon/token и перезапусти `node ~/.claude/tools/cdp-daemon.mjs {BROWSER}`"
            ) from None
        raise
    with r:
        res = json.loads(r.read().decode() or "null")
    return res.get("result", res) if isinstance(res, dict) and "result" in res else res


def cmd(method: str, params: dict | None = None):
    return call("/cmd", {"method": method, "params": params or {}, "target": "work"})


def evaluate(expr: str):
    for _ in range(10):  # пока страница переходит после удаления, демон отвечает пустым телом
        try:
            res = call("/eval", {"expr": expr})
            return json.loads(res) if isinstance(res, str) and res[:1] in "{[" else res
        except json.JSONDecodeError:
            time.sleep(1)
    raise RuntimeError("демон CDP не отвечает на /eval")


def click(point: dict) -> None:
    for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
        cmd(
            "Input.dispatchMouseEvent",
            {"type": kind, "x": point["x"], "y": point["y"], "button": "left", "clickCount": 1},
        )


def not_own(meeting_id: str, imports: Path) -> str | None:
    """Причина отказа, если встречу создал не импорт этого задания; проверяется перед каждым действием."""
    if meeting_id in krisp.own_meetings(imports):
        return None
    return (
        f"СТОП — не загрузка этого задания (нет `ready` с названием на «{krisp.OWN_PREFIX}» "
        f"в журнале импорта {imports.name})"
    )


def trash(meeting_id: str, imports: Path) -> str:
    if reason := not_own(meeting_id, imports):
        return reason
    try:
        title = krisp._call("GET", f"/meetings/{meeting_id}?fields=title").get("title") or ""
    except krisp.KrispError as e:
        return f"СТОП: встречи нет в API ({e})"
    call("/open", {"url": f"https://app.krisp.ai/m/{meeting_id}", "focus": True})
    cmd("Emulation.setFocusEmulationEnabled", {"enabled": True})  # демон, запущенный до 14.10, не знает focus
    time.sleep(3)
    menu = evaluate(f"""(()=>{{
      if(!location.pathname.endsWith({json.dumps(meeting_id)}))return {{err:'открылась не та страница: '+location.pathname}};
      const el=[...document.querySelectorAll('button,[role=button]')].find(b=>
        b.getAttribute('aria-label')==='Dropdown'||b.getAttribute('data-test-id')==='Dropdown');
      if(!el)return {{err:'нет кнопки меню'}};
      {CENTER}}})()""")
    if not isinstance(menu, dict) or "x" not in menu:
        return f"СТОП: {menu}"
    click(menu)
    time.sleep(1)
    item = evaluate(f"""(()=>{{const el=[...document.querySelectorAll('button')].filter(e=>
      (e.innerText||'').trim()==='Move to trash').pop();if(!el)return {{err:'нет пункта Move to trash'}};{CENTER}}})()""")
    if not isinstance(item, dict) or "x" not in item:
        return f"СТОП: {item}"
    if item["disabled"]:
        cmd(
            "Input.dispatchKeyEvent",
            {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27},
        )
        return "пропуск: «Move to trash» неактивна — расшифровка ещё в очереди, повторить позже"
    click(item)
    time.sleep(2)
    path = (evaluate("JSON.stringify({p:location.pathname})") or {}).get("p")  # строку демон отдаёт пустым телом  # pyright: ignore[reportAttributeAccessIssue] — по факту словарь, аннотация evaluate шире
    if path != "/meeting-notes":
        return f"СТОП: после нажатия страница {path!r} — проверить вручную"
    krisp._journal({"event": "trashed", "meeting_id": meeting_id, "title": title})  # журнал действий
    return f"в корзине: {title}"


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description="Убрать в корзину Krisp встречи, созданные импортом этого задания")
    p.add_argument("--imports", type=Path, help="журнал импорта задания (обязателен)")
    p.add_argument("--keep", action="store_true", help="не удалять: только проверить, что встречи наши")
    p.add_argument("ids", nargs="*")
    args = p.parse_args(argv)
    if args.imports is None or not args.imports.is_file():
        print(
            "krisp_trash: нужен --imports <журнал импорта задания> (файл есть) — без него ничего не удаляю",
            file=sys.stderr,
        )
        return 2
    if args.keep:
        failed = 0
        for meeting_id in args.ids:
            reason = not_own(meeting_id, args.imports)
            print(f"{meeting_id}: {reason or 'наша, оставлена (--keep)'}")
            failed += bool(reason)
        return 1 if failed else 0
    # Свои встречи — до очереди браузера: если ни одной своей, общий демон не трогаем (ревью argus 0010)
    ours = []
    for meeting_id in args.ids:
        if reason := not_own(meeting_id, args.imports):
            print(f"{meeting_id}: {reason}")
        else:
            ours.append(meeting_id)
    if not ours:
        return 1 if args.ids else 0
    from media_transcribe.adapters.lock import comet  # вкладка одна на все наши процессы — по очереди

    with comet("Krisp: уборка встреч"):
        rc = _main(ours, args.imports)
    return 1 if rc or len(ours) < len(args.ids) else 0


def _main(ids: list[str], imports: Path) -> int:
    failed = 0
    try:
        for meeting_id in ids:
            if reason := not_own(meeting_id, imports):
                print(f"{meeting_id}: {reason}")
                failed += 1
                continue
            result = trash(meeting_id, imports)
            print(f"{meeting_id}: {result}")
            failed += not result.startswith("в корзине: ")
    finally:
        # Вкладка общая: эмуляцию фокуса после себя выключаем и при ошибке (Авито и др. — без неё)
        cmd("Emulation.setFocusEmulationEnabled", {"enabled": False})
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
