# Протокол сокета (v1)

Сокет: `~/Library/Application Support/media-transcribe/mt.sock`. Одно JSON-сообщение на строку (NDJSON, UTF-8,
без переносов внутри). Клиент первым шлёт `hello`; служба отвечает `hello` со своей версией. Несовпадение
старшей версии — служба закрывает соединение с `error {code:"VERSION"}`.

## Запросы клиента

`{"id": <число>, "op": "<операция>", "args": {...}}` → ответ `{"id": <то же>, "ok": true, "result": {...}}` или
`{"id": ..., "ok": false, "error": {"code": "...", "message": "..."}}`.

| op | args | result |
|---|---|---|
| `hello` | `{"v": 1, "client": "bar\|cli"}` | `{"v": 1, "server": "<версия пакета>"}` |
| `add` | `{"target", "frames"?, "every"?, "subs"?, "title"?, "out"?, "now"?}` | `{"job": Job, "existing": bool}` |
| `status` | `{}` | `{"queue": Queue, "jobs": [Job]}` (последние 50) |
| `pause` | `{"job"?: id, "reason"?: "user\|power\|thermal"}` | `{}` (без `job` — вся очередь) |
| `resume` | `{"job"?: id, "reason"?}` | `{}` |
| `cancel` | `{"job": id, "delete_files": bool}` | `{}` |
| `retry` | `{"job": id}` | `{}` |
| `open` | `{"job": id, "what": "transcript\|folder"}` | `{"path": "..."}` (открывает клиент) |
| `speakers` | `{"job": id, "names": {"0": "Имя"}}` | `{}` |
| `krisp_space` | `{}` | `{"used_bytes", "limit_bytes"?, "meetings"}` |
| `youtube_login` | `{}` | `{"logged_in": bool, "profile": "YouTube"}` |
| `subscribe` | `{}` | `{}` — дальше идут события |

## События (после `subscribe`)

`{"event": "<имя>", "data": {...}}`:

- `job.updated` — `Job`
- `queue.updated` — `Queue`
- `alert` — `{"level": "info|warning|critical", "code", "title", "body", "job"?}`; приложение показывает
  уведомление Mac: `info` — пассивное, `critical` — активное.

## Типы

```
Job   = {"id": int, "key": "youtube:abc", "title": str, "url": str|null, "state": str, "step_progress": 0..1|null,
         "step_label": str, "frames": str, "attempt": int, "error": {"code","message"}|null,
         "created": ISO, "updated": ISO, "out_dir": str|null, "step": str, "now": bool}
Queue = {"paused": bool, "pause_reasons": [str], "running": int, "queued": int,
         "krisp": {"ok": bool, "last_probe": ISO|null}, "youtube": {"logged_in": bool|null}}
```

`state` — из `docs/architecture.md` («Задание»). `step_progress` известен для загрузки и ffmpeg, иначе `null`
(приложение рисует вращающийся индикатор и `step_label`, например «Krisp расшифровывает»).

## Коды ошибок

`VERSION`, `BAD_REQUEST`, `NOT_FOUND`, `DUPLICATE`, `NOT_ALLOWED` (площадка не в белом списке), `UNSUPPORTED`
(операция протокола, которую эта версия службы ещё не умеет), `SHAPE`, `NOT_LOGGED_IN`, `KRISP_NO_SPACE`,
`DISK_FULL`, `NO_BRIDGE`, `NETWORK` (сеть, 429, 5xx — повтор), `UNAVAILABLE` (запись недоступна — без повтора),
`QUALITY` (не прошла проверку качества), `INTERNAL`.

Классы (`core/retry.py`): системные (`SHAPE`, `NOT_LOGGED_IN`, `KRISP_NO_SPACE`, `DISK_FULL`, `NO_BRIDGE`) ставят
всю очередь на паузу — код попадает в `pause_reasons`; постоянные (`UNAVAILABLE`, `QUALITY`, `BAD_REQUEST`,
`NOT_ALLOWED`, `NOT_FOUND`) — задание сразу `dead`; остальные — повтор с потолком 5 попыток. `step` в `Job` — шаг,
к которому задание вернётся из `paused`/`failed`/`dead`.
