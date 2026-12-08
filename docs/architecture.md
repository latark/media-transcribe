# media-transcribe — устройство системы

Проект от 04.12.2026. Решения владельца — `~/ai/pantheon/handoff/steno-transcribe/HANDOFF.md` (29.11–04.12),
практики и источники — `~/ai/knowledge/inbox/research-2026-11-29-media-transcribe-practices.md`.

## Что делает

Ссылка (YouTube, Rutube, Telegram, GetCourse и др. из белого списка) или файл → расшифровка со временем каждого
слова, кадры по выбранному режиму, описание записи. Работает в фоне, без кода подтверждения; управление — строка
меню, CLI и Python-библиотека (её вызывает expert-corpus).

Чего не делает: поиск, корпус, каталог, ссылки на цитаты, Яндекс Диск — это expert-corpus.

## Главные решения (ADR в `docs/adr/`)

| № | Решение |
|---|---|
| 0001 | Движок расшифровки — только Krisp; готовые субтитры площадки — до Krisp. Whisper и Gemini не используем, запасного движка нет. |
| 0002 | Krisp: официальный Meeting API по максимуму (загрузка, статус, список, текст, `/me`). Скрытое API сайта — только время слов (`krisp.tree`) и корзина (`krisp.trash`), через мост. |
| 0003 | Мост (browser-bridge в Chrome) вместо CDP-демона и заявок `browser.json`. |
| 0004 | Очередь — SQLite (WAL), пишет только служба. CLI и приложение — через сокет. |
| 0005 | Уведомления Mac шлёт приложение, а не служба. |
| 0006 | Cookies YouTube — из отдельного профиля Chrome `YouTube` (аккаунт только для скачивания). |
| 0007 | Репозиторий публичный на время разработки; в нём только синтетика. Пересмотр — при первой рабочей версии. |

## Слои

```
src/media_transcribe/
  core/       чистые функции: состояния задания, разбор ответов Krisp и дерева слов, проверка качества,
              выбор кадров, нормализация ссылки и ключ дубля, разбор субтитров (VTT/json3) в слова.
              Не импортирует subprocess, socket, urllib, sqlite3 (import-linter).
  app/        служба (`service.py`): очередь, планировщик шагов, повторы, пауза, ежедневная проба Krisp; порты
              (`ports.py`), пути (`paths.py`).
  adapters/   ytdlp, ffmpeg, krisp_api (официальный), bridge (мост: krisp.tree, krisp.trash), sites (ручной
              запасной путь через сайты-скачиватели), telegram, lock (замок вкладки браузера), slide_frames,
              store (SQLite), files, socket_server и socket_client, launchagent (plist службы); порты службы —
              fetchers (yt-dlp, Telegram, файл), subtitles, audio, frames, krisp_steps; proc (внешняя программа
              в своей группе процессов, слышит отмену).
  lib.py      публичный API для expert-corpus (раздел «Библиотека»).
  cli.py      команда `media-transcribe`.
app/          SwiftPM-пакет MediaTranscribeBar (строка меню).
```

Каждый адаптер описан `typing.Protocol` в `app/ports.py`, у каждого есть подделка в `tests/fakes.py`. Порты
лежат в `app`, а не в `adapters`: их потребляет служба, а `app` не может импортировать `adapters` (контракт слоёв).
Собирает службу из настоящих адаптеров `cli.real_ports(paths)` (`serve`):

| Порт | Адаптер |
|---|---|
| `fetcher` | `fetchers.MediaFetcher`: путь — `LocalMedia` (ffprobe-проверка, жёсткая ссылка или копия); `t.me` — `TelegramMedia` (tg-read через `proc.run` — слышит паузу и отмену — качает пост ещё на шаге сведений в `<MT_HOME>/cache/telegram/`; готовый кэш повтор берёт без новой загрузки); прочие ссылки — `YtDlpMedia` (`-J`, mp4 до 1080p, cookies `YouTube` только у YouTube и только после отказа гостю). Субтитры — `subtitles.YtDlpSubtitles`, только у ссылок yt-dlp; у файла и Telegram — нет. |
| `audio` | `audio.FfmpegAudio`: звук с параметрами `make_audio` (`ffmpeg.AUDIO_ARGS`), но отмена останавливает ffmpeg; тишина (`silencedetect`) и куски для Krisp без перекодирования (раздел «Krisp: куски»). Куски `make_audio` для expert-corpus — другой путь, не меняется. |
| `frames` | `frames.FfmpegFrames` |
| `transcriber`, `cleaner`, `krisp` | `krisp_steps.from_home(paths.home)` |

Сборка ничего не запускает и в сеть не ходит; ключ Krisp берётся из Связки при первом запросе к API (тест
`tests/test_serve_e2e.py::test_real_ports_without_network_or_key`). Сайты-скачиватели (`sites.py`) служба не зовёт:
это ручной путь владельца через `lib.download_via_site`. Внешние программы шага (yt-dlp, ffmpeg) идут через
`adapters/proc.py` — своя группа процессов, отмена и пауза задания останавливают их (`SIGTERM` группе → 5 с →
`SIGKILL`). Ошибки адаптеров переводятся в коды протокола (`adapters/errors.py`, `subtitles.failure`), `INTERNAL` —
только когда код неизвестен.
Границы проверяет import-linter: `core` ← `app` ← `adapters`/`cli`/`lib`.

## Задание

Ключ дубля — `площадка:id` (`youtube:dQw4w9WgXcQ`, `rutube:<id>`, `telegram:<канал>/<пост>`, `vk:<id>`,
`file:<sha256>`; прочие разрешённые площадки — `url:<нормализованная ссылка>`), уникален в базе среди неотменённых
заданий. Повторная ссылка возвращает существующее задание; отменённое не мешает поставить ссылку заново. Площадки —
белый список `core/jobkey.py` плюс настройка `extra_hosts`; остальное — `NOT_ALLOWED`.

Состояния (таблица переходов — `core/states.py`, тест: всё достижимо, из `done`/`cancelled` выхода нет):

```
queued → probing → subtitles → fetching → audio → frames → uploading → transcribing → words → verifying
       → cleaning → done
любое рабочее → paused | failed(attempt) → (повтор того же шага) | dead
любое, кроме done → cancelled
```

`paused`, `failed` и `dead` помнят свой шаг (поле `step`); `resume` и `retry` возвращают задание в начало этого
шага, а не в начало очереди.

**Язык расшифровки** (`lang`, `core/language.py`) — свойство задания, один на все его куски. Krisp расшифровывает
на языке, который ему назвали при загрузке, и сам его не определяет: английский ролик с `language: "ru"` вернулся
русским переводом (живая проба 05.12.2026). Выбор — на шаге `probing`: язык из `add --lang xx` (операция `add`,
поле `lang`), иначе `language` из сведений yt-dlp (`-J`), обрезанный до двух букв ISO 639-1 (`en-US` → `en`), иначе
(файл, Telegram, площадка языка не знает) — `ru`. `auto` — пусть Krisp определит сам. Итог — в базе (поле `lang`
задания, схема 2) и в `meta.json` (`language` — как сказала площадка, `lang` — что ушло в Krisp). Задание,
начатое до 05.12, языка в базе не имеет — берётся из `meta.json` тем же правилом.

- `subtitles`: есть ручные субтитры нужного языка → берём их, шаги `uploading…words` пропускаются. Авто-
  субтитры YouTube — только с флагом `--subs auto` (качество ниже Krisp).
- `frames` пропускается в режиме `none` и для аудио.
- Каждый шаг идемпотентен: результат — файл в папке задания, запись атомарная (временный файл → `rename`);
  шаг с готовым файлом пропускается. Смена состояния — последняя запись транзакции.
- В базе у рабочего задания — шаг, который оно делает или сделает следующим; что выполняется сейчас, знает
  только память службы. Поэтому после падения задание просто начинает свой шаг заново, а незаконченные
  временные файлы (`*.part`) убираются при старте.
- Повторы: `min(cap, base·2^n)` с разбросом, потолок 5 попыток → `dead` с выводом всех попыток (таблица
  `attempts`). Временные ошибки: `NETWORK` (сеть, 429, 5xx), `INTERNAL` и неизвестные коды.
- Постоянные ошибки — сразу `dead`, без повторов: `UNAVAILABLE` (запись удалена или закрыта), `QUALITY` (не
  прошла проверку), `BAD_REQUEST`, `NOT_ALLOWED`, `NOT_FOUND`.
- Системные ошибки — без повтора: **пауза всей очереди** (причина паузы — код ошибки) + `alert critical`:
  `SHAPE` (ответ Krisp/моста не той формы), `NOT_LOGGED_IN` (мост, YouTube), `KRISP_NO_SPACE` (403 на `/import`),
  `DISK_FULL` (и любой `ENOSPC`), `NO_BRIDGE`. Шаг не засчитывается: после `resume` задание продолжит его.

Папка задания: `~/Library/Application Support/media-transcribe/jobs/<id>/` —
`meta.json` (сведения: название, длительность, есть ли картинка, язык), `subs.json` (итог поиска субтитров, и когда их нет), `media.*`, `audio.mp3`,
`audio.json` (длительность, конец речи, куски для Krisp), `audio_<n>.mp3` (куски, только у длинной записи),
`krisp.json` (встречи кусков: номер, начало, id, в корзине ли), `words_<n>.json` (слова куска, только у длинной
записи), `words.json`, `transcript.md`, `slides/`, `quality.json`, `*.log`.
После проверки качества уборка копирует результат и удаляет `media.*`, `audio.mp3` и `audio_<n>.mp3`.
Готовый результат копируется в `~/Documents/media-transcribe/<ГГГГ-ММ-ДД>_<название>/` (или в папку, которую
передал вызывающий через библиотеку).

## Формат результата

`words.json` — `{"engine": "krisp|subtitles", "language": "ru", "duration": сек, "speakers": {"1": "Имя"},
"words": [{"w": "слово", "s": начало_сек, "e": конец_сек, "sp": "1"}]}`. Ключ спикера — раздел «Спикеры».
`transcript.md` — абзацы по спикеру, метка `**Имя | ЧЧ:ММ:СС**` в начале каждого абзаца и не реже раза в 60 с.
Формат `transcript.md` для expert-corpus не меняется на шаге выноса (раздел «Порядок работ»).

## Krisp

- Ключ — Связка ключей, служба `expert-corpus-krisp` (общий с expert-corpus; на экран не выводить).
Код: `adapters/krisp_steps.py` (загрузка, ожидание, слова, корзина, проба, место), `adapters/bridge.py` (мост),
`adapters/errors.py` (перевод `MediaError`/`KrispError`/`ProbeError` в коды протокола), `core/krisp_tree.py`,
`core/quality.py`, `core/transcript.py`, `core/krisp_space.py`. Сборка: `krisp_steps.from_home(paths.home)` →
`(transcriber, cleaner, ops)` → `Ports(transcriber=…, cleaner=…, krisp=ops)`.

- Ключ — Связка ключей, служба `expert-corpus-krisp` (общий с expert-corpus; на экран не выводить).
- Журнал загрузок `krisp-imports.jsonl` в папке службы, строка на событие, запись с `fsync` под замком:
  `intent` (имя и язык, до `POST /import`) → `import` (import_id, сразу после ответа) → `ready` (id встречи) →
  `seen` (что показал `krisp.tree` на шаге слов: имя встречи у Krisp сейчас, `meeting_source`, `app_name`,
  `duration`) → `trashed` (то же на момент корзины, единицы длительности); `abandoned` — брошенный импорт;
  `probe` — встреча стала тестовой встречей пробы (`krisp probe --create`): такую `KrispCleaner.trash` в корзину не
  отправляет (`NOT_ALLOWED`). Оборванная последняя строка пропускается.
- Повтор шага после сбоя: есть `ready` — берётся id; есть `import` без `ready` — его статус (идёт — ждём, нет —
  `abandoned` и новая загрузка); есть только `intent` — поиск своей встречи по точному имени
  (`GET /meetings?q=…&ownership=mine`), не нашлась — новая загрузка.
- Имя встречи при загрузке: `mt: <ключ> (<дата>, job <номер задания>)`, у куска длинной записи —
  `mt: <ключ> #<n>/<всего> (<дата>, job <номер>)`. Номер задания в имени — с 05.12.2026: журнал ведётся по имени,
  и без номера то же видео, поставленное заново в тот же день (после `cancel`, например с другим языком), получило
  бы встречу старого задания вместо новой загрузки. **Своя встреча** — у которой в журнале есть `ready` с именем
  `mt: …` после `intent` того же имени; id встречи берётся только отсюда. Слова и корзина для чужой —
  `NOT_ALLOWED`, мост не вызывается. Язык загрузки (`POST /import`, `language`) — `lang` задания.
- Ожидание: статус импорта и текст встречи — с шагом 30 с → 5 мин (`retry.poll_delay`), не дольше 6 ч; отмена
  задания прерывает ожидание. 403 на `/import` → `KRISP_NO_SPACE` (пауза очереди); файл больше 1 ГиБ — `BAD_REQUEST`.
- Время слов — `krisp.tree {id}` через мост; проверка формы ответа (`core/krisp_tree.py`: id — 32 hex и равен
  ожидаемому, статус `uploaded`, времена конечные и неубывающие, спикеры в пределах), иначе `SHAPE`.
- Мост: unix-сокет `$BRIDGE_DIR/<браузер>.sock` (браузер — `BRIDGE_BROWSER`, по умолчанию `chrome`). Нет сокета —
  `NO_BRIDGE`; ответ мостом кодом `NOT_LOGGED_IN`/`SHAPE`/`NO_BRIDGE` — те же системные коды (пауза очереди).
- Проверка качества (`verifying`, `core/quality.py`, итог в `quality.json`): слов в минуту речи от 15 до 300
  (по длине до конца речи, а не всего звука: 15 минут речи и 3 часа тишины — не «8 слов в минуту»)
  (ниже — пропуски или тишина вместо речи, выше — повторы-галлюцинации; живая речь 100–180). У Krisp — покрытие:
  конец последнего слова не раньше **конца речи** (начало тишины, которой кончается запись, — `audio.json`)
  больше чем на допуск и не дальше **конца звука** больше чем на допуск; допуск — 3 % длины, не меньше 15 с. Тишина
  в конце допуск не расходует: часовая лекция с 10 минутами тишины в конце проходит. У длинной записи то же
  правило — для каждого куска отдельно (слово относится к куску по началу): пропавший средний кусок общая
  проверка не видит. Не прошла — `QUALITY`, задание `dead`, встречи остаются в Krisp для разбора.
- Уборка: только своя встреча, только корзина, и только после пройденной проверки качества. У длинной записи —
  каждая встреча-кусок, отметка в `krisp.json` сразу после каждой. `/forever` и `/trash/empty` — никогда: в коде
  службы и моста таких слов нет (тест-страж `test_no_delete_forever_in_service_code`).
  **Правило корзины** (05.12.2026, `core/krisp_tree.own_upload`, ADR 0003). Krisp сам переименовывает встречу после
  расшифровки (ИИ-заголовок вместо `mt: …`), поэтому имя загрузки сверке больше не служит. Перед корзиной:
  1. id встречи — только из своего журнала (`ready` по имени загрузки), чужая — `NOT_ALLOWED`;
  2. свежий `krisp.tree` по id: встречи уже нет (мост `NOT_FOUND`) — отметка `trashed` с `gone`, без корзины;
  3. ручная загрузка: `meeting_source` = `upload` и `app_name` = `Manual Import`;
  4. длительность встречи совпадает с длиной куска из `audio.json` (допуск 3 %, не меньше 15 с). Единицы
     `duration` в дереве встречи не разведаны, поэтому сравнение — и в секундах, и в миллисекундах: на тысячу
     они различаются, перепутать нельзя; в каких совпало — поле `unit` события `trashed`;
  5. мосту `krisp.trash` уходит имя, которое у встречи сейчас (мост сверяет `title` с ним, источник и владельца).

  Не ручная загрузка, длительность не та или её нет — `NOT_ALLOWED`: задание `dead` с причиной в сообщении,
  встреча остаётся в Krisp. Отметки `trashed` в `krisp.json` ставятся по одной, поэтому `retry` такого задания
  после разбора убирает только оставшиеся встречи.
- Ежедневная проба (`krisp_probe`): `krisp.tree` на тестовой встрече, id — в настройке `krisp_probe_meeting`
  (своя загрузка синтетического звука). Задаёт её `media-transcribe krisp probe --set <id>` (операция сокета
  `krisp_probe`: настройку пишет служба, ADR 0004) и тут же проводит пробу; `--set ""` — убрать. Итог пробы —
  `queue.krisp` в `status`, с полем `meeting` (текущая настройка). Системная ошибка → пауза очереди и
  `alert critical`; успех снимает только паузы `SHAPE`/`NOT_LOGGED_IN`/`NO_BRIDGE`. Без настройки или без адаптера
  проба не идёт.
- Тестовую встречу создаёт `media-transcribe krisp probe --create` (`adapters/krisp_probe.py`): синтетическая
  русская речь (`say -v Milena`, ~25 с, ffmpeg → mp3) уходит тем же путём, что кусок задания
  (`KrispTranscriber.upload` и `wait`, журнал `intent → import → ready`), с именем `mt: probe (не удалять)` и
  языком `ru`; в корзину не уходит, в журнале — отметка `probe`; затем `--set <id>` и проба. Отказ (`DUPLICATE`),
  если настроенная встреча жива (проба прошла): сначала `--set ""`. Проба не прошла не потому, что встречи нет
  (`UNAVAILABLE`, `NOT_FOUND`), — новая не создаётся, код пробы. Своя прошлая встреча пробы из журнала жива — берётся
  она, без новой загрузки; пропала — отметка `abandoned` и новая загрузка. Команда идёт в процессе CLI (загрузка
  долгая), служба нужна для настройки и пробы.
- Место: сумма `storage_size` встреч (мост `krisp.list` — в мосте его ещё нет; официальный `/meetings` размера не
  отдаёт) → op `krisp_space`; лимит — настройка `krisp_limit_bytes` (по умолчанию 10 ГБ); меньше 15 % свободно —
  предупреждение после пробы.
- `transcript.md` пишется на шаге `verifying` (`core/transcript.py`) и заново после переименования спикеров.
- Браузер ручного пути (`adapters/sites.py`, `tools/krisp_*.py`) и порт демона CDP — из
  `~/.config/cdp-daemon/default.json`, по умолчанию Chrome на 9334 (Comet выведен 04.12.2026).

### Krisp: куски

Krisp не берёт длинные записи: 4 ч 06 мин отклонена («Recording exceeds maximum duration»), 2 ч 08 мин принята
(проверено в expert-corpus). Поэтому служба режет звук длиннее `core/chunks.KRISP_CHUNK` (7200 с — то же число,
что у `make_audio`) на куски не длиннее него. Код: `core/chunks.py` (план, конец речи, склейка), `adapters/audio.py`
(`silences`, `cut`), шаги службы `audio` → `uploading` → `transcribing` → `words` → `verifying` → `cleaning`.

- **Шаг `audio`**: после `audio.mp3` — один проход `ffmpeg silencedetect` (тише −35 дБ не короче 0,5 с — тишина) и
  длительность (ffprobe). Граница куска — в окне последних 5 минут перед пределом (у предела в секундах в тестах —
  четверть предела): посередине самой длинной паузы в окне; паузы нет — ровно по пределу. Кусок режется без
  перекодирования (`-c copy`, граница по кадру mp3, ~26 мс) в `audio_<n>.mp3`. Итог шага — `audio.json`:
  `duration`, `speech_end`, `pieces` (`n`, `start`, `end`, `speech_end`, `silent`, `file`). Короткая запись — один
  кусок, сам `audio.mp3`, лишних файлов нет.
- **Кусок без речи** (`silent`: тишина от его начала до конца) в Krisp не уходит: расшифровка пустой записи не
  появится, и ожидание текста ждало бы 6 ч.
- **Встреча на кусок**: имя `mt: <ключ> #<n>/<всего> (<дата>, job <номер>)` (один кусок — без `#n/N`; старые
  загрузки без номера задания журнал читает как раньше). Журнал `intent → import → ready → trashed` ведётся по имени, то есть на каждый кусок. Служба пишет
  встречу куска в `krisp.json` сразу после её загрузки, слова куска — в `words_<n>.json`, отметку корзины — после
  каждой встречи: повтор задания после сбоя на втором куске первый не загружает, не читает и не убирает заново.
  Старый `krisp.json` (`{"meeting_id", "trashed"}`) читается как кусок 1.
- **Ход шага** — по кускам: доля = (готовые куски + доля текущего) / всего, подпись «…: кусок n из N».
- **Склейка** (`chunks.merge`): время слов куска + начало куска; слова по порядку начала. Спикеры — раздел
  «Спикеры».
- **Проверка качества** — по концу речи всей записи и по каждому куску (выше, «Проверка качества»).

## YouTube и yt-dlp

- yt-dlp ставится в окружение проекта (`yt-dlp[default]`), служба раз в сутки обновляет до nightly.
- Публичные ролики — гостем. Cookies — только если гость получил «Sign in to confirm» или ролик закрытый:
  `--cookies-from-browser "chrome:YouTube"` (профиль `YouTube`). Первый раз
  macOS спросит доступ к «Chrome Safe Storage» — «Разрешать всегда».
- Паузы: `--sleep-requests 1 --sleep-interval 5 --max-sleep-interval 10`, загрузки по одной.
- «Субтитры сначала» (`adapters/subtitles.py`, класс `YtDlpSubtitles` — порт `Fetcher.subtitles`): один заход
  `--skip-download --write-subs [--write-auto-subs] --sub-langs "ru.*,en.*" --sub-format "vtt/json3"
  --dump-json --no-simulate` (без `--no-simulate` `--dump-json` не даёт записать файлы). `--write-auto-subs` — только
  при `--subs auto`: иначе yt-dlp зря качает лишнюю дорожку и лишний раз ходит в сеть.
- Дорожка (`core/subtitles.py`, `pick_track`): ручные ru → ручные en → (только `subs=auto`) авто ru → авто en;
  `subs=off` — не искать. У авто-субтитров YouTube в списке есть машинные переводы (`ru` у английского ролика):
  если есть `*-orig`, берутся только они. Авто-VTT YouTube «нарастает» — повторы убираются (`dedupe_rolling`).
  Файл не скачался при том, что дорожка в списке, — как «субтитров нет» (дальше Krisp).
- Вход (`fetch_with_login_fallback`): сначала гостем; только отказ с «Sign in to confirm», «Private video»,
  «members-only», «Join this channel» (при ненулевом коде выхода) — один повторный заход с
  `--cookies-from-browser "chrome:YouTube"`. Cookies всё равно не помогли или профиль не открылся —
  `NOT_LOGGED_IN` (пауза очереди); закрытый ролик при входе — `UNAVAILABLE`; 429, 5xx, обрыв — `NETWORK`.
  Браузер не открывается, CDP и мост не используются.

## Кадры

Режим задаётся на задание (`--frames`), по умолчанию `slides`:

| Режим | Что |
|---|---|
| `slides` | `-skip_frame nokey` + `select='gt(scene,0.3)'`, затем перцептивный хеш (dHash, расстояние ≤ 6) против дублей |
| `screen` | запись экрана: порог сцены 0,1 и не реже кадра в 30 с, тот же dHash |
| `interval` | кадр каждые N с (`--every 10`), без отбора дублей |
| `describe` | `slides` + текст с кадров (OCR через Apple Vision, `ocrmac`) в `slides/_ocr.txt` |
| `none` | без кадров |

Имя кадра — `slide_<ЧЧММСС>.jpg` (время кадра), как в expert-corpus. Две секунды совпали — второй кадр получает
следующую свободную секунду.

Правила — `core/frames.py` (режим → `Plan`, фильтр ffmpeg, dHash), запуск — `adapters/frames.py` (`FfmpegFrames`,
порт `Frames`). Уточнения:

- Первый кадр берётся всегда (у него нет предыдущего, оценка сцены нулевая). Время кадра — из `showinfo`.
- dHash — 9×8 пикселей яркости, 64 бита; кадр сравнивается с последним *оставленным*, а не с предыдущим:
  медленно меняющийся экран набирает расстояние и даёт новый кадр, слайд на 5 минут — один.
- `screen` не использует `-skip_frame nokey` (у записи экрана ключевые кадры редки) и ищет сцену на 2 кадрах в
  секунду; «не реже раза в 30 с» работает вместе с dHash: кадр, похожий на оставленный, отбрасывается.
- `describe` без `ocrmac` — `BAD_REQUEST` до запуска ffmpeg («только macOS», `ocrmac` — зависимость только для
  darwin). Формат `_ocr.txt` — как у старого `make_slides`: `--- <кадр> [ЧЧ:ММ:СС] ---` и текст.
- ffmpeg идёт в своей группе процессов; отмена — по схеме из «Нагрузки».

## Нагрузка

LaunchAgent `com.latark.media-transcribe`: `ProcessType=Standard`, `LowPriorityIO`, `Nice=10`,
`KeepAlive={Crashed:true, SuccessfulExit:false}`. Не `Background`: при нём macOS почти не даёт процессора и сети
(06.12.2026: сведения yt-dlp не пришли за 5 мин дважды, вручную — 7 с; старт службы — ~2 мин). Одно тяжёлое действие за раз на ресурс: сеть (сведения,
субтитры, скачивание) — 1, ffmpeg (звук, кадры) — 1, Krisp (загрузка, ожидание, слова, корзина) — 1; проверка
качества — отдельно. Задание с `--now` идёт первым в очереди.
ffmpeg — в своей группе процессов; отмена: `q` → ждать 5 с → `SIGTERM` группе → `SIGKILL`.
Режим энергосбережения и `thermalState ≥ fair` — приложение шлёт `pause {reason:"power"}`, обратно — `resume`.
Поллинга нет: статус Krisp — с нарастающим шагом 30 с → 5 мин.

## Связь: сокет

`~/Library/Application Support/media-transcribe/mt.sock` (папка 0700, сокет 0600; путь не длиннее 103 байт —
`sun_path` в macOS 104 байта с нулём). `MT_HOME` переопределяет корень службы, `MT_OUT` — папку готовых
результатов (тесты, вторая копия рядом с рабочей), `MT_LOGS` — папку журнала. Служба не запущена — CLI пишет, как
её запустить, код 3.

Запуск службы — LaunchAgent (`media-transcribe install`, `adapters/launchagent.py`):
`ProgramArguments = [<python>, "-m", "media_transcribe", "serve"]`, где python — тот, кем запущен `install`
(`uv run media-transcribe install` в папке проекта → `.venv/bin/python` проекта); `WorkingDirectory` — корень
службы; `EnvironmentVariables` — `PATH` с Homebrew, `MT_HOME`, `MT_OUT`, `PYTHONUNBUFFERED=1`. Переустановка:
`bootout` прежней службы возвращается до выхода её процесса, и `bootstrap` в это время падает с кодом 5, поэтому
`install` ждёт, пока `launchctl print gui/<uid>/com.latark.media-transcribe` перестанет находить службу (до 30 с),
и повторяет `bootstrap` при коде 5 (до 5 раз через 2 с); не вышло — сообщение с выводом launchctl, код 1. Журнал (stdout и
stderr) — `~/Library/Logs/media-transcribe/service.log`, папку создаёт `install`. В журнал служба пишет запуск,
остановку, смену состояния каждого задания (с кодом ошибки) и уведомления; подробный вывод каждой попытки — в
таблице `attempts` базы.
Протокол — NDJSON,
`docs/reference/protocol.md`. У приложения своей логики нет: всё, что оно умеет, есть в CLI.

## CLI

```
media-transcribe add <ссылка|файл> [--frames slides|screen|interval|describe|none] [--every N]
                     [--subs manual|auto|off] [--title T] [--out DIR] [--now] [--lang xx|auto]
media-transcribe status [--json] | pause [id] | resume [id] | cancel <id> | retry <id>
media-transcribe krisp space                          # место в Krisp (мост krisp.list)
media-transcribe krisp probe [--set <id встречи> | --create]
                     # проба моста сейчас; --set — задать тестовую встречу, --create — создать её (раздел «Krisp»)
media-transcribe speakers <id> [КЛЮЧ=ИМЯ …]           # спикеры задания; с парами — переименовать
media-transcribe serve                                # служба (её запускает launchd)
media-transcribe install | uninstall                  # LaunchAgent
```

## Библиотека (для expert-corpus)

`media_transcribe.lib` — синхронные функции без очереди, поведение как у нынешних функций expert-corpus:
`download_video`, `download_telegram`, `download_via_site`, `probe`, `duration`, `has_video`, `make_audio`,
`make_slides`, `sha256`, `youtube_meta`, `youtube_title`, `rutube_mirror`, `krisp` (модуль: `import_file`,
`wait_transcript`, `fetch`, `transcript_markdown`, `words_markdown`, `own_meetings`, `trashed_meetings`, `me`),
`lock` (бывший `comet.py`). expert-corpus подключает пакет зависимостью из git (`[tool.uv.sources]`).

Где что лежит после шага 2 (перенесено 04.12 из expert-corpus, коммит `9e3a43c`):

| Было в expert-corpus | Стало |
|---|---|
| `add.py`: `probe`, `ProbeError`, `duration`, `has_video`, `make_audio`, `make_slides`, лимиты | `adapters/ffmpeg.py` |
| `legacy-pipeline/slides.py` | `adapters/slide_frames.py` (запускается `make_slides` отдельным процессом) |
| `add.py`: `youtube_meta`, `youtube_title`, `_oembed`, `_ssl`, `rutube_mirror`, `download_video`, `norm_title`, `same_length` | `adapters/ytdlp.py` |
| `add.py`: `download_telegram` | `adapters/telegram.py` |
| `add.py`: `sha256` | `adapters/files.py` |
| `krisp.py` | `adapters/krisp_api.py` |
| `sites.py` | `adapters/sites.py` (единственное место с демоном CDP, тест `tests/test_no_cdp.py`) |
| `comet.py` | `adapters/lock.py` |
| `tools/krisp_trash.py`, `tools/krisp_words.py`, `docs/krisp-api.md` | те же пути здесь |

Все ошибки пакета — подклассы `MediaError(RuntimeError)` (`core/errors.py`): `ProbeError`, `KrispError`,
`SiteError`; скачивание бросает `MediaError` (в expert-corpus было `AddError`). Пути expert-corpus стали
параметрами с прежними умолчаниями: журналы Krisp — `$EXPERT_CORPUS_DATA/state/krisp/` (как `DATA_DIR`),
замок — `$EXPERT_CORPUS_CACHE/comet.lock`, `people.yaml` — параметр `people_file` у `rutube_mirror`, путь
`tg-read` — параметр `tg_read`. `krisp_api`, `lock` и `common` — только стандартная библиотека: их грузят
`tools/*.py` под `python3 -I`.

## Спикеры

Krisp отдаёт номера спикеров с нуля (`speakerIndex`). В `words.json` номер — с единицы (`sp: "1"` — первый
спикер), и у каждого спикера есть имя в `speakers`: из Krisp или подпись по умолчанию. Подпись в `transcript.md`
берётся из `speakers`, без имени — подпись по умолчанию. Так номер в `words.json`, подпись и ключ переименования
совпадают.

**Подпись по умолчанию — на языке задания** (`lang` из `meta.json`; `auto` или нет — `language` из `words.json`,
иначе `ru`): `ru` — «Спикер N», любой другой язык — «Speaker N» (`core/transcript.LABELS`). Имя вида «Спикер N» или
«Speaker N» с тем же ключом считается подписью по умолчанию: при выводе оно берёт язык задания, при склейке кусков
настоящим именем не считается.

**Старые файлы** (до 04.12) нумеровали спикеров с нуля: есть `sp: "0"` (строкой или числом). Такой файл читается
одинаково с новым: при разборе (`transcript.normalized`) номера и ключи `speakers` сдвигаются на единицу, на диске
файл не переписывается. Переименование такого файла пишет ключ в его же нумерации (подпись «Спикер 1» — ключ `0`),
слова не трогает.

**Куски длинной записи.** Krisp расшифровывает каждый кусок отдельно и нумерует спикеров в нём заново: «спикер 1»
второго куска — не обязательно тот же человек, что «спикер 1» первого. Сливать их по номеру — значит молча
приписать одному человеку чужие слова. Поэтому у записи из нескольких кусков ключ спикера — `<кусок>:<номер>`
(`"2:1"` — первый спикер второго куска), подпись — «Спикер 2:1». Один и тот же человек в разных кусках — разные
ключи; владелец сводит их переименованием (`{"1:1": "Лектор", "2:1": "Лектор"}` — одинаковое имя в подписи). Номер
куска в ключе — по всем кускам записи, включая тихие. У записи из одного куска ключ — просто номер.

Переименование — операция сокета `speakers`, `media-transcribe speakers <id> 1=Имя 2=Имя` и окно задания в
приложении. Ключ — как в подписи `transcript.md`: номер спикера, у записи из кусков — `<кусок>:<номер>`
(`1:2=Лектор`). Без пар команда печатает спикеров задания (`ключ<TAB>подпись`). Неизвестный ключ — `BAD_REQUEST` со
списком ключей; пустое имя (`2=`) — вернуть подпись по умолчанию. Имена пишутся в `words.json` папки задания и
папки результата, `transcript.md` пересобирается. Связь с `people.yaml` — дело expert-corpus.

## Проверки и CI

`make check`: `ruff format --check`, `ruff check` (E,F,B,I,UP,SIM,PL,RUF,S), `pyright --strict`, `lint-imports`,
`pytest`, `swift format lint --strict`, `swift build`, `swift test`. CI (репозиторий публичный): Python —
ubuntu, Swift — macOS. В тестах только синтетика: ни текстов курсов, ни ответов Krisp с личными встречами,
ни cookies.

## Порядок работ

1. Каркас репозитория и этот документ (сделано 04.12).
2. Вынос механики из expert-corpus **без изменения поведения**: код из `add.py` (скачивание, ffprobe, звук,
   кадры), `krisp.py`, `sites.py`, `comet.py`, `tools/krisp_*.py`, `docs/krisp-api.md` → сюда; expert-corpus
   импортирует из `media_transcribe.lib`. Проверка: все тесты expert-corpus зелёные, итог
   `corpus verify-file ~/projects/brokerAssistantApp/app/apps/analyzer/knowledge/*.md` тот же.
   Часть «сюда» сделана 04.12 (ветка `extract-mechanics`, таблица в разделе «Библиотека»); переключение
   expert-corpus на пакет — следующий шаг.
3. Очередь, служба, сокет, CLI (параллельно с 2 — на подделках адаптеров).
4. Приложение в строке меню (параллельно — на протоколе).
5. Режимы кадров и «субтитры сначала» (после 2).
6. Krisp через официальный API + мост (`krisp.tree`, `krisp.trash`), проба, место; живая проверка корзины на
   синтетической загрузке (после 2).
7. Спикеры (`media-transcribe speakers <id> 1=Имя`) и место Krisp в меню (после 3–6). Слежение за каналами —
   дело потребителя, а не службы (решение владельца 05.12.2026).
8. Пересмотр: делать ли репозиторий приватным (решение 30.11) — принести владельцу.
