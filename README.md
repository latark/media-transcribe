# media-transcribe

Ссылка на видео или звук → расшифровка со временем каждого слова (Krisp) и кадры (слайды, экран, интервал).
Работает в фоне на Mac: служба с очередью, команда `media-transcribe`, приложение в строке меню.

Устройство — [docs/architecture.md](docs/architecture.md). Протокол приложения — [docs/reference/protocol.md](docs/reference/protocol.md).

```
uv sync
make check
```

## Запуск службы

```
uv sync
uv run media-transcribe install          # LaunchAgent: python из .venv проекта, -m media_transcribe serve
uv run media-transcribe add <ссылка|файл> [--lang en]   # язык речи; без него — язык ролика по площадке, у файла ru
uv run media-transcribe status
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
