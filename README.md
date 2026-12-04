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
uv run media-transcribe krisp probe --set <id тестовой встречи>   # без неё ежедневная проба Krisp не идёт
```

Журнал службы — `~/Library/Logs/media-transcribe/service.log`, база и папки заданий —
`~/Library/Application Support/media-transcribe/`, готовые результаты — `~/Documents/media-transcribe/`.
Разово, без LaunchAgent: `uv run media-transcribe serve` в отдельном окне.

Запись длиннее 2 ч служба режет на куски в паузах: каждый кусок — своя встреча Krisp `mt: <ключ> #n/N (<дата>, job <номер>)`,
слова склеиваются в один `words.json`. Спикеры разных кусков не сливаются: `2:1` — первый спикер второго куска
(ключ для переименования — операция сокета `speakers`, `{"2:1": "Имя"}`). Подробно — docs/architecture.md, «Krisp: куски».
