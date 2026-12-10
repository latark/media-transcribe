# pyright: basic
"""Снять слова со временем со страницы встречи Krisp → JSON [[секунда, слово, спикер], …] для `corpus krisp fetch --words`.

Официальный API отдаёт речь одного спикера одним фрагментом на всю запись, а время каждого слова есть
только на странице встречи (`[data-speech-time]`). Работает через общий демон CDP
(`node ~/.claude/tools/cdp-daemon.mjs <браузер>`; браузер и порт — из `~/.config/cdp-daemon/default.json`,
с 04.12.2026 Chrome на 9334): открывает встречу в фоновой рабочей вкладке с
эмуляцией фокуса (`Emulation.setFocusEmulationEnabled`; без неё скрытая вкладка слова не отрисовывает) и
читает слова кусками по 5000
(большой ответ /eval роняет демон). Перед запуском — «занимаю Chrome» другим сессиям.

    python3 -I tools/krisp_words.py --imports <работа>/krisp-imports.jsonl <ID встречи> <out.json> [<слов по API>]
    # код 2 — в ответе страницы нет speech_data; код 3 — нет журнала задания или встреча не из него
"""

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # tools/cdp_default.py: под -I папки скрипта нет в пути
from cdp_default import BROWSER, DAEMON  # браузер и порт — из ~/.config/cdp-daemon/default.json (Chrome, 04.12.2026)

CHUNK = 5000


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
        return json.loads(r.read().decode() or "null")


def evaluate(expr: str):
    res = call("/eval", {"expr": expr})
    res = res.get("result", res) if isinstance(res, dict) else res
    return json.loads(res) if isinstance(res, str) else res


def main(argv: list[str]) -> int:
    """Страницу встречи открывает только для встречи из журнала импорта задания (themis-0011): в аккаунте
    Krisp лежат и личные встречи владельца, их страницу этот скрипт не открывает. Запускает посредник
    (заявка `corpus add`, docs/broker.md), не сам `corpus add`."""
    import argparse

    p = argparse.ArgumentParser(description="Слова со временем со страницы встречи Krisp этого задания")
    p.add_argument("--imports", type=Path, help="журнал импорта задания (обязателен)")
    p.add_argument("meeting")
    p.add_argument("out")
    p.add_argument("expected", nargs="?")  # слов по API — только для сообщения
    args = p.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from media_transcribe.adapters import krisp_api as krisp

    if args.imports is None or not args.imports.is_file():
        print(
            "krisp_words: нужен --imports <журнал импорта задания> (файл есть) — страницу не открываю", file=sys.stderr
        )
        return 3
    if args.meeting not in krisp.own_meetings(args.imports):
        print(
            f"krisp_words: {args.meeting} нет среди готовых встреч «{krisp.OWN_PREFIX}…» журнала задания — "
            "страницу не открываю",
            file=sys.stderr,
        )
        return 3
    from media_transcribe.adapters.lock import comet  # вкладка одна на все наши процессы — по очереди

    with comet("Krisp: слова со страницы встречи"):
        return _main(args.meeting, args.out)


def _main(meeting_id: str, out: str) -> int:
    """Слова со временем из ответа самой страницы: при открытии встречи она запрашивает
    `/v2/block/<id>/tree`, а там `speech_data` — реплики со `speakerIndex`, текстом и `wordStartTime`
    (время каждого слова). Берём тело этого ответа (`/events` + `Network.getResponseBody`) — без прокрутки
    и без чтения DOM (14.10.2026: так 2 часа встречи — секунды, а прокрутка шла полчаса).

    Слова текста и времена Krisp делит по-разному у ~15 % реплик (знаки, дефисы): тогда время слова — по
    его месту в реплике. Код 2 — ответа со speech_data нет (add.py тогда берёт время по фрагментам API)."""
    call("/open", {"url": "about:blank"})
    call("/events")  # сбросить накопленное, чтобы взять ответ именно этой встречи
    call("/open", {"url": f"https://app.krisp.ai/m/{meeting_id}", "focus": True})
    body = None
    for _ in range(20):
        time.sleep(1.5)
        events = call("/events")
        events = events if isinstance(events, list) else (events or {}).get("events", [])
        rid = next(
            (
                e["id"]
                for e in events
                if e.get("net") == "response"
                and str(e.get("status")) == "200"
                and f"/v2/block/{meeting_id}/tree" in (e.get("url") or "")
            ),
            None,
        )
        if rid:
            raw = call("/cmd", {"method": "Network.getResponseBody", "params": {"requestId": rid}, "target": "work"})
            body = raw.get("body") if isinstance(raw, dict) else None
            if body:
                break
    call("/cmd", {"method": "Emulation.setFocusEmulationEnabled", "params": {"enabled": False}, "target": "work"})
    call("/open", {"url": "about:blank"})
    speech = _speech_data(json.loads(body)) if body else None
    if not speech:
        print("в ответе страницы нет speech_data — расшифровка не готова или Krisp поменял формат", file=sys.stderr)
        return 2
    words = []
    for replica in speech:
        sp = replica.get("speech") or {}
        tokens, times = (sp.get("text") or "").split(), sp.get("wordStartTime") or []
        if not tokens or not times:
            continue
        for i, token in enumerate(tokens):
            j = i if len(tokens) == len(times) else min(len(times) - 1, round(i * len(times) / len(tokens)))
            words.append([round(float(times[j]), 2), token, replica.get("speakerIndex")])
    words.sort(key=lambda w: w[0])
    with Path(out).open("w", encoding="utf-8") as f:
        json.dump(words, f, ensure_ascii=False)
    print(f"{out}: слов {len(words)}, реплик {len(speech)}, {words[0][0]}–{words[-1][0]} с")
    return 0


def _speech_data(tree: dict) -> list | None:
    """speech_data где-то в дереве блоков встречи (блок transcripts → transcript → content)."""
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            content = node.get("content")
            if isinstance(content, dict) and isinstance(content.get("speech_data"), list):
                return content["speech_data"]
            stack.extend(node.get("children") or [])
    return None


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
