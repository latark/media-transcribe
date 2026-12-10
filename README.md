# media-transcribe

Ссылка на видео или звук → расшифровка со временем каждого слова (Krisp) и кадры (слайды, экран, интервал).
Работает в фоне на Mac: служба с очередью, команда `media-transcribe`, приложение в строке меню.

Устройство — [docs/architecture.md](docs/architecture.md). Протокол приложения — [docs/reference/protocol.md](docs/reference/protocol.md).

```
uv sync
make check
```

## Установка для агентов

Команда `media-transcribe` в `PATH` — для сессий агентов из любой папки (навык — `skills/media-transcribe/SKILL.md`):

```
uv tool install -e /путь/к/media-transcribe    # ссылка на исходники: правки кода видны сразу
# или копией: uv tool install --from /путь/к/media-transcribe media-transcribe  (обновлять: uv tool upgrade media-transcribe)
media-transcribe --version                      # команда в ~/.local/bin
```

Это только клиент: он говорит со службой через сокет и сам ничего не расшифровывает. Служба под launchd от него не
зависит: её plist указывает на python из `.venv` проекта (`uv run media-transcribe install` в папке проекта), а не на
tool-копию. `install` ставит службу на `.venv/bin/python` проекта и из editable-копии (`service_python`); из копии `--from` (без папки проекта) в plist попал бы python инструмента — `install` запускайте из проекта. После обновления
кода службу перезапускает `install` (или перезагрузка LaunchAgent), клиент от `uv tool` обновляется отдельно.
Проверено: `uv tool install --from <репо> media-transcribe` в пустой `UV_TOOL_DIR` даёт рабочую команду
(`--version`, `status --json` без службы — код 3 и JSON с `NOT_RUNNING`).

### Для агентов: ожидание, `show`, `--json`

```
media-transcribe add <ссылка|файл> --wait --json        # поставить, дождаться, в stdout JSON с папкой результата
media-transcribe show <номер|ссылка|файл> --json        # что известно: состояние, папка, файлы, язык, спикеры
```

`add --wait [--timeout СЕК]` подписывается на события службы (не опрашивает), ход пишет в stderr, в конце в stdout —
путь к папке результата (с `--json` — объект с `status`, `job`, `out_dir`). Срок ожидания вышел — задание НЕ
отменяется и идёт дальше (`add --wait` с той же ссылкой подхватит его). `--json` есть у всех команд, что печатают
(кроме `serve`, `install`, `uninstall`): в stdout один объект с `ok`, сбой — `{"ok": false, "error": {"code",
"message"}}`.

| Код | Когда |
|---|---|
| 0 | готово: команда выполнена; `add --wait` — задание `done`, в stdout папка результата |
| 1 | служба ответила ошибкой (в stderr `ошибка КОД: текст`) или связь оборвалась |
| 2 | неверные аргументы (в том числе `--timeout` без `--wait`) |
| 3 | служба не запущена |
| 4 | `add`: запись уже расшифрована, задание не поставлено; в stdout папка, заново — `--again` |
| 5 | `add --wait`: задание `failed`, `dead`, `cancelled` или ждёт решения (`decide`); `failed` — временная ошибка, служба повторит сама |
| 6 | `add --wait --timeout`: срок ожидания вышел; задание продолжает идти |

## Запуск службы

```
uv sync
uv run media-transcribe install          # LaunchAgent: python из .venv проекта, -m media_transcribe serve
uv run media-transcribe add <ссылка|файл> [--lang en]   # язык речи; без него — язык ролика по площадке, у файла ru
uv run media-transcribe status
uv run media-transcribe show <номер|ссылка|файл>             # что известно о записи: папка, файлы, язык, спикеры
uv run media-transcribe krisp probe --create   # создать тестовую встречу Krisp (синтетическая речь) и задать её
uv run media-transcribe krisp probe --set <id тестовой встречи>   # или задать готовую; без неё проба не идёт
uv run media-transcribe speakers <id задания>                   # спикеры задания: ключ и подпись
uv run media-transcribe speakers <id задания> 1=Иван 2=Мария    # переименовать, transcript.md пересоберётся
```

`krisp probe --create` озвучивает короткий русский текст (`say -v Milena`, ~25 с), загружает его в Krisp как
встречу «mt: probe (не удалять)», ждёт расшифровку и задаёт её тестовой; в корзину служба её не отправит. Если
настроенная встреча жива, команда откажет: сначала `krisp probe --set ""`.

Подписи спикеров по умолчанию — на языке задания: «Спикер N» у `ru`, «Speaker N» у остальных.

Журнал службы — `~/Library/Logs/media-transcribe/service.log`, база и папки заданий —
`~/Library/Application Support/media-transcribe/`, готовые результаты — `~/Documents/media-transcribe/`.
Разово, без LaunchAgent: `uv run media-transcribe serve` в отдельном окне.

Запись длиннее 2 ч служба режет на куски в паузах: каждый кусок — своя встреча Krisp `mt: <ключ> #n/N (<дата>, job <номер>)`,
слова склеиваются в один `words.json`. Спикеры разных кусков не сливаются: `2:1` — первый спикер второго куска
(переименование — `media-transcribe speakers <id> 2:1=Имя`). Подробно — docs/architecture.md, «Krisp: куски».
