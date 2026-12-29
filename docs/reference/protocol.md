# Протокол сокета (v1)

Сокет: `~/Library/Application Support/media-transcribe/mt.sock`. Одно JSON-сообщение на строку (NDJSON, UTF-8,
без переносов внутри). Клиент первым шлёт `hello`; служба отвечает `hello` со своей версией, самой старой
принимаемой (`min_v`) и списком возможностей (`caps`). Версия клиента вне `[min_v, v]` — служба закрывает
соединение с `error {code:"VERSION"}`. Версии — `core/protocol.py`, одно место для службы и CLI.

Форма запросов, ответов, ошибок и событий — примеры в `tests/fixtures/protocol/*.json` (по примеру на операцию):
`tests/test_protocol_fixtures.py` проверяет по ним службу, `app/Tests/.../ProtocolFixturesTests.swift` — приложение.
Меняется протокол — меняются таблица ниже и фикстура вместе.

Версия формы ответов для сторонних программ — `contract` (`core/protocol.CONTRACT`, сейчас `1.10`): она есть в
`status` и в каждом `--json` CLI рядом со `schema`. Меняется вторая цифра — поля только добавились; первая — поле
убрано или поменяло смысл. `1.1` (25.12.2026, ADR 0009) добавила движок расшифровки: `engine` в `add`, `Job`,
`Queue`, `Result` и настройках. `1.2` (25.12.2026): `local_model` — ещё и `auto` (по умолчанию, выбор по
свободной памяти в начале задания), `model_fallback` в `Job` и `Result` — GigaAM вместо Parakeet, которому не
хватило памяти. `1.3` (28.12.2026): термины — `hotwords` в `add`, `Job` и настройках, `caps` `hotwords`; их
применяет только Parakeet (поиск лучом с бустером слов), GigaAM и Krisp — нет; что вышло — `hotwords` в
`meta.json` задания. `1.4` (28.12.2026): после расшифровки любым движком похожие по звучанию слова исправляются на
термины — `terms` и `replacements` в `meta.json`, необязательное поле `c` (уверенность) у слова в `words.json`;
настройка `krisp_vocabulary`, итог записи в словарь — `krisp_vocabulary` в `meta.json`. `1.5` (28.12.2026): `gaps` в
`Result` и `quality.json` — участки без слов.
`1.6` (28.12.2026): значения `tinyasr` у `local_model`, `model`, `engine` и `model_fallback` (ADR 0010).
`1.7` (28.12.2026, ADR 0011): `warnings` в `Job` и `Result`,
`refilled` в `Result` и `quality.json`, `missing` в `quality.json`, поле `refill` у вклеенного слова в `words.json`.
Задание с потерянной речью теперь `done` с `warnings`, а не `dead`.
`1.8` (28.12.2026): `add` с `again` ставит заново и `dead`-задание, а не только `done`.
`1.9` (29.12.2026, ADR 0011): `kept_audio` в `Job` — звук задания с `warnings` хранится 30 дней.
`1.10` (29.12.2026, ADR 0012): обновления — `queue.update`, операции `update_check` и `update`, настройка
`update_check`, причина паузы `update`; `caps` `update`.

## Запросы клиента

`{"id": <число>, "op": "<операция>", "args": {...}}` → ответ `{"id": <то же>, "ok": true, "result": {...}}` или
`{"id": ..., "ok": false, "error": {"code": "...", "message": "..."}}`.

| op | args | result |
|---|---|---|
| `hello` | `{"v": 1, "client": "bar\|cli"}` | `{"v": 1, "min_v": 1, "caps": ["check", "decide", "again", "keep_media", "lang", "space_cached", "show", "engine", "hotwords", "update"], "server": "<версия пакета>"}` (п. 1); `engine` — служба знает движки расшифровки (ADR 0009) |
| `add` | `{"target", "frames"?, "every"?, "subs"?, "title"?, "out"?, "now"?, "lang"?, "keep_media"?, "again"?, "check"?, "engine"?, "hotwords"?}` — `engine`: `auto`, `local` или `krisp` только для этого задания (иначе `BAD_REQUEST`; без него — настройка `engine`); `hotwords` — список терминов этого задания (строки до 64 знаков, не больше 100; другое — `BAD_REQUEST`), идут первыми, к ним добавляются общие из настройки | `{"job": Job, "existing": bool}`; с `check: true` и записью в реестре — `{"already": Registry}` без задания (см. «Реестр и дубли») |
| `status` | `{}` | `{"contract": "1.10", "queue": Queue, "jobs": [Job]}` (последние 50) |
| `show` | `{"job": id}` или `{"target": "<ссылка или полный путь к файлу>"}` — ровно одно из двух | `{"key": str, "job": Job\|null, "registry": Registry\|null, "result": Result\|null}`. Только чтение, в сеть не ходит. По `target` ключ считается как у `add` (ссылка — нормализуется, файл — sha256), задание — живое с этим ключом или последнее из 50 недавних; запись реестра — по тому же ключу (она переживает `forget`). `result` — что лежит сейчас в папке результата (`job.out_dir`, иначе `registry.out_dir`); папки нет — `null`. Нет ни задания, ни записи — `NOT_FOUND`; ни одного, оба или пустой `target` — `BAD_REQUEST`; площадка не в белом списке — `NOT_ALLOWED`. Возможность `show` в `caps` |
| `pause` | `{"job"?: id, "reason"?: "user\|power\|thermal\|update"}` | `{}` (без `job` — вся очередь) |
| `resume` | `{"job"?: id, "reason"?}` | `{}` |
| `cancel` | `{"job": id, "delete_files": bool}` | `{}` |
| `retry` | `{"job": id}` | `{}` |
| `decide` | `{"job": id, "action": "continue\|cancel"}` | `{}` — решение по заданию, которое ждёт из-за похожей записи (`pause_reason: "duplicate"`): `continue` — дальше со следующего шага после сведений, `cancel` — как `cancel` с `delete_files`. Задание не ждёт решения или другое `action` — `BAD_REQUEST` |
| `forget` | `{"job": id}` | `{}` — убирает из списка и базы задание в `done`, `cancelled` или `dead` (попытки уходят каскадом, рабочая папка службы `jobs/<id>` тоже). Папка результата (`out_dir`) остаётся. `queued`, `paused`, `failed`, работающее — `BAD_REQUEST`; неубранные встречи Krisp (`krisp.json`) — `BAD_REQUEST` «сначала уборка» (встречи не трогает, их уберёт `cancel` или самоуборка); нет задания — `NOT_FOUND`. Номер не переиспользуется: после `forget` новое задание получает номер больше всех прежних (`AUTOINCREMENT`) |
| `open` | `{"job": id, "what": "transcript\|folder"}` | `{"path": "..."}` (открывает клиент) |
| `speakers` | `{"job": id, "names"?: {"1": "Имя"}}` — ключ как в подписи `transcript.md` («2:1» у кусков); пустое имя — подпись по умолчанию; без `names` — только список | `{"speakers": {ключ: подпись}}` |
| `krisp_space` | `{"fresh"?: bool}` | `{"used_bytes": int, "meetings": int, "limit_bytes"?: int, "checked": iso}` (п. 12). Из кэша службы любой давности (`checked` — когда замерено): сама служба ходит в Krisp раз в 2 часа (решение владельца 10.12) и после пробы, корзины, выгрузки; `fresh: true` — замер сейчас (мост отвечает до ~10 с, клиенту — до 60 с). Кэша ещё нет — один замер на всех, кто спросил одновременно. Возможность `space_cached` в `caps` |
| `krisp_probe` | `{"meeting"?: "<32 hex>"}` | `queue.krisp` после пробы (п. 13) |
| `youtube_login` | `{}` | `{"logged_in": bool\|null, "reason": str\|null}` — `youtube.login` моста сразу, кэш `queue.youtube` обновляется. Сбой моста — не ошибка: `logged_in: null` и `reason` (профиль youtube не запущен — служба сама открывает его без окна и ждёт до 20 с; не вышло — причина вроде «Профиль youtube открыт, но мост не увидел его за 20 с», «Не удалось открыть Chrome в профиле youtube: …», «Профиль youtube не открылся, следующая попытка через N мин»; без адаптера запуска `PROFILE_NOT_RUNNING` — «Откройте Chrome в профиле youtube»; `AMBIGUOUS_PROFILE`/`WRONG_PROFILE` — «Мост: модуль youtube не привязан к профилю»; `NO_BRIDGE` — «Chrome не запущен или мост не установлен»). Нет входа — `false` и «YouTube: нет входа — войдите в Chrome в профиле youtube». Адаптера нет — `UNSUPPORTED`. Операции `chrome_profiles` больше нет (`UNSUPPORTED`): профиль выбирает мост |
| `settings_get` | `{}` | `{"extra_hosts": [str], "krisp_limit_bytes": int (действующий), "krisp_limit_default_bytes": int, "known_sites": [{"site": str, "title": str, "domains": [str]}], "engine": "auto\|local\|krisp", "krisp_failure": "local\|pause", "local_model": "auto\|parakeet\|tinyasr\|gigaam", "local_hint": str, "hotwords": [str], "krisp_vocabulary": "off\|on", "update_check": bool}`; `known_sites` — известные площадки белого списка в его порядке (только чтение; поле добавлено без смены версии, клиент без него обходится); `local_hint` — пусто, если расшифровка на Mac готова, иначе что сделать («выполните media-transcribe setup») |
| `settings_set` | `{"key", "value"}` — ключи белого списка: `extra_hosts` (список доменов вида `example.org`: нижний регистр, повторы и пустое убираются; не домен — `BAD_REQUEST`; `null` или `[]` — убрать), `krisp_limit_bytes` (целое больше нуля; `null` — умолчание, тариф Core 10 ГБ; смена уходит в `queue.updated`), `engine` (`auto` — по умолчанию, `local`, `krisp`), `krisp_failure` (`local` — по умолчанию, `pause`), `local_model` (`auto` — по умолчанию, `parakeet`, `tinyasr`, `gigaam`), `hotwords` (общие термины: список строк до 64 знаков, не больше 100; пробелы схлопываются, пустые и повторы без учёта регистра убираются; `null` или `[]` — убрать), `krisp_vocabulary` (`off` — по умолчанию, `on`), `update_check` (спрашивать ли GitHub о новой версии раз в сутки: `true` — по умолчанию, `false`; `null` — умолчание); у `engine`, `krisp_failure`, `local_model` `null` — умолчание, другое значение — `BAD_REQUEST`; новое значение действует с ближайшего задания, которое ещё не выбрало движок | `{}` |
| `update_check` | `{}` | `Update` — спросить о новой версии сейчас; сбой сети — не ошибка операции, а `error` в ответе |
| `update` | `{}` | `{}` — запустить `media-transcribe update` отдельной задачей launchd; ход — в `queue.update`. Уже идёт или копия не из git-клона — ошибка |
| `subscribe` | `{}` | `{}` — дальше идут события |

## События (после `subscribe`)

`{"event": "<имя>", "data": {...}}`:

- `job.updated` — `Job`
- `queue.updated` — `Queue`
- `job.removed` — `{"id": int}`: задание убрано операцией `forget`
- `alert` — `{"level": "info|warning|critical", "code", "title", "body", "job"?}`; приложение показывает
  уведомление Mac: `info` — пассивное, `critical` — активное.

## Типы

```
Job   = {"id": int, "key": "youtube:abc", "title": str, "url": str|null, "source": str (ссылка или полный путь к файлу), "state": str, "step_progress": 0..1|null,
         "step_label": str, "frames": str, "attempt": int, "error": {"code","message"}|null,
         "created": ISO, "updated": ISO, "out_dir": str|null, "step": str, "now": bool, "lang": str|null, "keep_media": bool,
         "duration": float|null (секунды, у `done` — из `audio.json`/`meta.json`; иначе null),
         "pause_reason": "user"|"duplicate"|null (только у `paused`), "duplicate": Registry|null (у ждущего решения),
         "side": {"step": "frames", "progress": 0..1|null, "label": str}|null (фоновая часть задания, пока идёт),
         "engine": "krisp"|"local"|null (шаг звука ещё не выбрал), "model": "parakeet"|"tinyasr"|"gigaam"|"gigaam-multi"|null (у `local`: какую модель взяло задание; `gigaam-multi` — GigaAM Multilingual для языка не ru и не en),
         "engine_fallback": Fallback|null, "model_fallback": ModelFallback|null,
         "hotwords": [str] (термины задания из `add`; общие из настроек сюда не входят),
         "warnings": [Warning] (из `quality.json`: что проверить в расшифровке; нет — []),
         "kept_audio": {"path": str, "until": ISO}|null (сохранённый звук задания с `warnings`: где лежит и когда служба
         его удалит — через 30 дней после уборки; только у `done` и заменённого через `again` `cancelled`. null — не
         хранится: предупреждений не было, срок вышел, задание кончилось субтитрами или не кончилось)}
Warning = {"code": "missing_speech", "start": float, "end": float, "speech_seconds": float|null (null — детектор
         речи не запускался), "message": str («пропуск 0:20–0:45»)}
ModelFallback = {"from": "parakeet"|"tinyasr", "to": "tinyasr"|"gigaam"|"gigaam-multi" (чем заменили; поле добавлено 28.12.2026, раньше всегда `gigaam` — без него читать `gigaam`), "reason": str (например «не хватило памяти»), "message": str, "at": ISO}
Fallback = {"from": "krisp", "reason": код отказа Krisp, "message": str, "step": str, "at": ISO,
         "meetings_left"?: int (встречи уже загруженных кусков: уходят в корзину на уборке или самоуборкой)}
Registry = {"key": str, "title": str, "done_at": ISO, "out_dir": str|null, "source_url": str|null,
         "duration": float|null, "match": "key"|"title", "count"?: int (у `title` — сколько похожих)}
Result = {"out_dir": str, "transcript": path|null, "words": path|null, "meta": path|null (пути файлов; нет файла — null),
         "slides": path|null (папка кадров, если в ней есть файлы), "slides_count": int,
         "title": str|null, "duration": float|null, "language": str|null, "upload_date": "ГГГГ-ММ-ДД"|null,
         "channel": str|null, "source_url": str|null (всё — из `meta.json`),
         "speakers": {ключ: подпись} (из `words.json`, как в операции `speakers`; нет файла — {}),
         "engine": "krisp"|"parakeet"|"tinyasr"|"gigaam"|"gigaam-multi"|"subtitles"|null (из `words.json`), "engine_fallback": Fallback|null,
         "model_fallback": ModelFallback|null,
         "gaps": [{"start": float, "end": float, "speech_seconds": float|null}] (из `quality.json`: участки записи без
                 слов, где есть звук; `speech_seconds` — секунды речи по детектору, `null` — детектор не запускался.
                 Участок из `warnings` — потерянная речь, остальные — музыка, шум или непроверенное. Нет таких — []),
         "warnings": [Warning] (потерянная речь; нет — []),
         "refilled": [{"start": float, "end": float, "words": int, "model": str}] (что дорасшифровано на Mac; нет — [])}
Queue = {"paused": bool, "pause_reasons": [str], "running": int, "queued": int,
         "krisp": {"ok": bool, "last_probe": ISO|null, "meeting"?: "<32 hex>", "error"?: {"code","message"}, "space"?: {…},
                   "space_error"?: {"code","message"}, "skipped"?: str}, "youtube": {"logged_in": bool|null, "reason"?: str|null, "checked"?: iso,
                   "busy"?: "checking"|"launching"}, "out_dir": str,
         "engine": {"mode": "auto"|"local"|"krisp", "krisp_failure": "local"|"pause", "model": "auto"|"parakeet"|"tinyasr"|"gigaam" (настройка),
                    "krisp_down_until": ISO|null (в `auto` после отказа Krisp новые задания до этого времени идут на Mac)},
         "update": Update}
Update = {"current": str (стоящая версия), "latest": str|null (последняя известная), "available": bool,
          "url": str|null (описание релиза), "checked": ISO|null, "error": str|null (почему не узнали),
          "state": "idle"|"running"|"done"|"failed"|"rolled_back", "message": str|null}
```

`lang` в `add` — язык речи для Krisp: двухбуквенный код ISO 639-1 (`en`, `en-US` обрежется до `en`) или `auto`;
другое — `BAD_REQUEST`. Без него язык выбирается на шаге сведений (язык ролика по площадке, у файла — `ru`), до
этого `lang` задания — `null` (`docs/architecture.md`, «Задание»).

`keep_media` в `add` — `true`/`false` (по умолчанию `false`, другой тип — `BAD_REQUEST`; CLI — `add --keep-media`).
С ним по готовности в `out_dir` лежит `media.<расширение>` — исходный файл записи, как скачан или взят (до
извлечения звука, без перекодирования; не звук для Krisp). Файл локального задания — жёсткая ссылка, если тот же том,
иначе копия. Опция хранится в задании и переживает перезапуск службы. Без неё `media.*` в `out_dir` нет.
Даже когда субтитры нашлись и кадры не нужны, запись с `keep_media` скачивается (видео до 720p). Без кадров
(`frames=none`) и без `keep_media` площадка отдаёт только звук.

`out_dir` содержит: `words.json`, `transcript.md`, `quality.json`, `slides/` (если есть кадры), `meta.json` и
`media.<расширение>` (только с `keep_media`). `meta.json` — сведения о записи (`title`, `duration`, `has_video`,
`language`, `lang`, `upload_date`, `channel`) плюс:

```
"source": {"kind": "youtube|rutube|vk|url|file", "id": str, "url": str|null,
           "upload_date": "ГГГГ-ММ-ДД"|null, "channel": str|null}
"sha256": "<64 hex>"            # только с keep_media: sha256 файла media.*
```

`kind` и `id` — ключ задания, разделённый по первому двоеточию (`youtube:AbC…` → `youtube`, `AbC…`; у файла `id` —
sha256 файла). `url` — нормализованная ссылка, у файла `null`. `upload_date` и `channel` — из сведений площадки на
шаге сведений (yt-dlp `upload_date`, `channel` или `uploader`), отдельных запросов нет; не
отдала — `null` (у файла всегда `null`).

`state` — из `docs/architecture.md` («Задание»). `step_progress` известен для загрузки и ffmpeg, иначе `null`
(приложение рисует вращающийся индикатор и `step_label`, например «Krisp расшифровывает»).

`side` — часть задания, которая идёт рядом с основным шагом: кадры, пока задание в шагах Krisp (`uploading`,
`transcribing`, `words`; `docs/architecture.md`, «Кадры рядом с Krisp»). Не идёт — `null`; ключ появился без смены
версии протокола, старое приложение его не читает. Основной шаг кончился раньше кадров и задание ждёт их в
`verifying` — `step_label` и `step_progress` показывают ход кадров, и старое приложение видит его как ход шага.

## Коды ошибок

`VERSION`, `BAD_REQUEST` (неверные `args` или строка не JSON), `NOT_FOUND`, `DUPLICATE`, `NOT_ALLOWED` (площадка
не в белом списке), `UNSUPPORTED` (операции нет в этой версии службы — клиент новее или опечатка; соединение
остаётся открытым; или нет адаптера, например Krisp), `SHAPE`, `NOT_LOGGED_IN`, `KRISP_NO_SPACE`,
`KRISP_NOT_CONFIGURED` (ключа Krisp в Связке нет: Krisp не подключён), `LOCAL_NOT_READY` (расшифровка на Mac не
поставлена или модель не скачана: `media-transcribe setup`), `DISK_FULL`, `NO_BRIDGE`, `AMBIGUOUS_PROFILE`, `PROFILE_NOT_RUNNING`, `WRONG_PROFILE` (мост стоит в нескольких профилях Chrome, нужный профиль не запущен, открыт не тот — как `NO_BRIDGE`), `NETWORK` (сеть, 429, 5xx — повтор), `UNAVAILABLE` (запись недоступна — без повтора),
`QUALITY` (не прошла проверку качества), `INTERNAL` (сбой службы; в ответе на запрос — короткий текст без
подробностей исключения, след — в `service.log`).

Подсказки к кодам для CLI (`hint` и `retryable` в `--json`) — `core/error_hints.py`, описание — `docs/usage.md`
(«Подсказки в ошибках»); по сокету они не ходят: ответ службы остаётся `{"code", "message"}`.

Классы (`core/retry.py`): системные (`SHAPE`, `NOT_LOGGED_IN`, `KRISP_NO_SPACE`, `DISK_FULL`, `NO_BRIDGE`, `AMBIGUOUS_PROFILE`, `PROFILE_NOT_RUNNING`, `WRONG_PROFILE`) ставят
всю очередь на паузу — код попадает в `pause_reasons`; постоянные (`UNAVAILABLE`, `QUALITY`, `BAD_REQUEST`,
`NOT_ALLOWED`, `NOT_FOUND`, `KRISP_NOT_CONFIGURED`, `LOCAL_NOT_READY`) — задание сразу `dead`, очередь не встаёт; остальные — повтор с потолком 5 попыток.
Исключение — режим `auto` с `krisp_failure: local` (ADR 0009): системный отказ Krisp или `KRISP_NOT_CONFIGURED` на
шагах Krisp не ставит очередь на паузу, а уводит задание в `transcribing_local` с `engine_fallback`; Krisp
«недоступен» час (`queue.engine.krisp_down_until`), удачная проба возвращает его раньше. Модель на Mac не готова —
пауза, как прежде. `step` в `Job` — шаг,
к которому задание вернётся из `paused`/`failed`/`dead`.

## Уточнения для клиентов (приложение строки меню, 04.12.2026)

Места, где текст выше допускал два прочтения. Служба и клиенты поступают так:

1. **`hello` — обычный запрос** с `id`: `{"id":1,"op":"hello","args":{"v":1,"client":"bar"}}`, ответ — обычный
   ответ. До `hello` служба другие операции не принимает. `v` — целое число (не `1.9`, не `true`, не строка);
   служба принимает клиентов от `min_v` до своей `v`. Клиент вне окна — ответ `VERSION` с тем же `id` (в тексте —
   кого обновить: службу или клиент) и закрытие соединения. Клиент старее службы, но в окне, работает как раньше:
   новые операции и поля он просто не использует.
   `caps` — необязательные возможности, которые клиент может проверить, не сравнивая версии пакета:
   `check` (`add` с `check` — сверка с реестром готовых), `decide` (операция `decide`), `again` (`add` с `again`),
   `keep_media` (`add` с `keep_media`), `lang` (`add` с `lang`), `space_cached` (`krisp_space` из кэша с
   `checked`), `show` (операция `show`), `engine` (движки расшифровки), `hotwords` (термины в `add` и настройках), `update` (операции `update_check`, `update` и `queue.update`). Возможности нет в списке — клиент её не предлагает. Неизвестную операцию служба отвечает
   `UNSUPPORTED`, а не закрывает соединение.
2. **`id`** — целое, уникальное в пределах соединения; ответы и события приходят вперемешку, ответ ищут по `id`.
3. **`subscribe` не присылает снимок.** Клиент вызывает `subscribe`, и сразу за ним `status`: подписка первая,
   чтобы между снимком и событиями не было дыры. Всё, что пришло событием до ответа на `status`, снимок
   перекрывает. После переподключения подписку и снимок запрашивают заново.
4. **`status`**: `jobs` — не больше 50 последних заданий; порядок не важен, клиент сортирует по `id`.
5. **Причины паузы.** `pause_reasons` — множество строк: `user`, `power`, `thermal`, `update` (идёт обновление; снимает его само, оставшуюся от прерванного — служба) или код системной ошибки
   (`NOT_LOGGED_IN`, `SHAPE`, `KRISP_NO_SPACE`, `DISK_FULL`, `NO_BRIDGE`, `AMBIGUOUS_PROFILE`, `PROFILE_NOT_RUNNING`, `WRONG_PROFILE`). Очередь `paused`, пока множество не
   пусто. `pause` без `reason` — то же, что `reason:"user"`. `resume` с `reason` снимает только эту причину;
   `resume` без `reason` снимает все причины (ручное решение владельца; служба вправе поставить системную
   причину заново). Повторный `pause` с той же причиной и `resume` без неё — не ошибки.
6. **Пауза и продолжение отдельного задания** (`job` задан) — состояние `paused` у задания, причин у него нет.
7. **`open`** возвращает путь, открывает его клиент: `transcript` — файл `transcript.md` (`NSWorkspace.open`),
   `folder` — папка результата (показать в Finder). Задание без результата — `NOT_FOUND`.
8. **Готовые задания** событием `alert` не объявляются: приложение само замечает переход в `done` по
   `job.updated` и показывает одно сводное уведомление на пачку (задания, завершившиеся с паузой до 3 с между
   ними). Готовые задания из первого снимка после запуска — не новые.
9. **Уровни `alert`:** `info` → пассивное уведомление; `warning` и `critical` → активное. Неизвестный уровень
   клиент считает `warning`; неизвестные события клиент пропускает.
10. **`youtube.logged_in`** — кэш входа (ADR 0006): `true` — вход есть, `false` — нет (`reason` — «YouTube: нет входа — …»),
    `null` — не проверен или мост не ответил (`reason` — что делать). Служба обновляет его плановой проверкой раз в 2 часа,
    после отказа «нет входа», после захода yt-dlp с cookies и по `youtube_login`. `busy` есть только на время
    работы: `checking` — идёт `youtube_login`, `launching` — служба открывает профиль youtube (и при скачивании).
    `krisp_space`
    приложение запрашивает после `status` и при каждом изменении `krisp.last_probe`.
11. **Даты** (`created`, `updated`, `last_probe`) — ISO 8601, доли секунды допустимы.
12. **`krisp_space`.** `used_bytes` — сумма `storage_size` всех встреч аккаунта, `meetings` — их число,
    `limit_bytes` — настройка службы `krisp_limit_bytes` (по умолчанию 10 ГБ), `checked` — время замера (кэш
    отдаётся любой давности, плановый замер — раз в 2 часа). Свободно — `limit_bytes −
    used_bytes`; меньше 15 % — служба сама шлёт `alert warning` с кодом `KRISP_NO_SPACE` после пробы. Служба без
    адаптера Krisp отвечает `UNSUPPORTED`; ответ моста не той формы — `SHAPE`, моста нет — `NO_BRIDGE` (ошибкой
    ответа, очередь этот запрос на паузу не ставит).
13. **Проба Krisp** раз в сутки (тестовая встреча — настройка `krisp_probe_meeting`). Итог — в `queue.krisp`:
    `ok`, `last_probe`, `meeting` (тестовая встреча пробы), при сбое `error`, при удаче `space`. Системная ошибка пробы (`SHAPE`, `NOT_LOGGED_IN`,
    `NO_BRIDGE`, `AMBIGUOUS_PROFILE`, `PROFILE_NOT_RUNNING`, `WRONG_PROFILE`) ставит очередь на паузу с этим кодом в `pause_reasons` и шлёт `alert critical`; удачная проба
    снимает только эти причины. Без настройки проба не идёт: `krisp.skipped`, `last_probe: null` (приложение пишет «Krisp: проверка не настроена»). Операция
    `krisp_probe` проводит пробу сразу; с `meeting` сначала запоминает тестовую встречу (пустая строка — убрать
    настройку), не id из 32 hex — `BAD_REQUEST`. Ответ — новое `queue.krisp`, следом событие `queue.updated`.

`cancel`: неубранные встречи Krisp задания из его `krisp.json` сразу уходят в корзину (любое состояние, кроме `done`; страж качества не нужен). Выполняющееся задание — после остановки шага; с `delete_files` — до удаления папки. Ошибка корзины отмену не ломает: задание `cancelled`, `alert`, встречи уберёт самоуборка через 7 суток (у `dead` и `cancelled` без отмены вручную — тоже).

`add` с `again: true`: если задание с тем же ключом готово (`done`) или не вышло окончательно (`dead`), оно переходит в `cancelled` (папка результата остаётся) и ставится новое; незаконченное возвращается как есть (`existing: true`).

## Реестр и дубли (10.12.2026, ADR 0008)

Служба помнит всё, что уже расшифровала: таблица `registry` (ключ записи, название, длительность, дата, папка
результата). Строка появляется, когда задание становится `done`; `forget` и самоуборка её не трогают. Сверка
включается только аргументом `check: true` в `add` — его шлют приложение и CLI.

- **По ключу, сразу.** `add` с `check: true` без `again`: ключ записи есть в реестре (или готовое задание с этим
  ключом), и папка результата на месте — задание не ставится, ответ `{"already": Registry}` с `match: "key"`. Сети
  нет: ключ считается из ссылки или пути. Папку удалили — это не повтор: прежнее готовое задание уходит в
  `cancelled`, ставится новое (как с `again`). Незаконченное задание с этим ключом возвращается как есть
  (`{"job", "existing": true}`).
- **По названию и длительности, после сведений.** У задания, поставленного с `check`, после шага `probing`
  служба сравнивает название площадки и длительность с реестром: название приводится к нижнему регистру, `ё` → `е`,
  знаки и пробелы схлопываются; короче 12 знаков не сравнивается; длительность совпадает в пределах ±3 % или ±20 с.
  Строки с тем же ключом, без папки и без длительности не в счёт; записи без названия не сравниваются. Нашлось —
  задание в `paused` с `pause_reason: "duplicate"` и полем `duplicate` (первая, самая новая, `match: "title"`,
  `count` — сколько всего), `step` — следующий после сведений шаг. Следом `alert` `warning`, код `DUPLICATE`,
  заголовок «Похоже, уже расшифровано», текст «<название>, <ДД.ММ.ГГГГ>». Решение — `decide`; `resume` задания
  тоже снимает паузу и продолжает.
- **`again: true`** — без сверки: поведение как до реестра.
- **Без `check`** (expert-corpus, старые клиенты) — ничего не меняется: ответа `already` и
  паузы по названию нет, `add` возвращает `{"job", "existing"}`, готовое задание с тем же ключом — `existing: true`.
- **Заполнение задним числом** — при каждом старте службы, повтор ничего не добавляет: готовые задания базы, затем
  папки `<out_root>/*/meta.json`. Ключ папки — из блока `source` (`<kind>:<id>`); у результатов без него —
  `legacy:<имя папки>`, такая строка участвует только в сверке по названию.
