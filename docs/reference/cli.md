# Справка по командам media-transcribe

<!-- Файл создан tools/gen-cli-ref.py из argparse — не править руками: make docs. -->

Обзор и примеры — [usage.md](../usage.md). Коды выхода — [там же](../usage.md#для-агентов).
`--json` есть у всех команд, что печатают (кроме `serve`, `install`, `uninstall`).

## media-transcribe

```
usage: media-transcribe [-h]
                        {add,status,show,pause,resume,cancel,forget,decide,retry,speakers,krisp,settings,doctor,setup,search,update,serve,install,uninstall} ...

Ссылка или файл → расшифровка и кадры

positional arguments:
  {add,status,show,pause,resume,cancel,forget,decide,retry,speakers,krisp,settings,doctor,setup,search,update,serve,install,uninstall}
    add                 поставить ссылку или файл в очередь
    status              очередь и последние задания
    show                задание или готовая запись: состояние, папка результата, файлы, язык,
                        спикеры, пропуски речи
    pause               пауза задания или всей очереди
    resume              снять паузу задания или очереди
    cancel              отменить задание
    forget              убрать готовое, отменённое или неудавшееся задание из списка
    decide              задание ждёт решения: похоже, запись уже расшифрована
    retry               повторить failed/dead с того же шага
    speakers            имена спикеров задания: ключ=имя; без имён — список
    krisp               Krisp вне заданий: место, проба
    settings            настройки службы: без аргументов — показать; ключ значение — изменить
    doctor              проверить установку: программы, службу, Krisp, мост, приложение; у каждой
                        проверки — как исправить
    setup               поставить расшифровку на Mac: окружение Python и модели (один раз, нужна
                        сеть)
    search              поиск по готовым расшифровкам: запись, файл, минута и текст вокруг
    update              обновить программу до последней версии
    serve               служба (её запускает launchd)
    install             поставить LaunchAgent
    uninstall           убрать LaunchAgent; с --purge — и всё остальное, с --dry-run — показать,
                        что уберёт

options:
  -h, --help            show this help message and exit

примеры:
# поставить и дождаться; в JSON — путь к результату
media-transcribe add https://youtu.be/<id> --wait --json
# уже расшифровано? где текст
media-transcribe show https://youtu.be/<id> --json
# очередь; что не так с установкой и как исправить
media-transcribe status
media-transcribe doctor

коды выхода: 0 ок, 1 ошибка, 2 аргументы, 3 служба не запущена, 4 уже расшифровано, 5 задание не
вышло, 6 срок --wait, 7 doctor нашёл fail
```

## media-transcribe add

```
usage: media-transcribe add [-h] [--frames {slides,screen,interval,describe,none}] [--every EVERY]
                            [--subs {manual,auto,off}] [--title TITLE] [--out OUT] [--now]
                            [--lang LANG] [--keep-media] [--engine {auto,local,krisp}]
                            [--hotword ТЕРМИН] [--again] [--wait] [--timeout СЕК] [--json]
                            target

positional arguments:
  target                ссылка или путь к файлу

options:
  -h, --help            show this help message and exit
  --frames {slides,screen,interval,describe,none}
  --every EVERY         секунд между кадрами (для --frames interval)
  --subs {manual,auto,off}
  --title TITLE
  --out OUT             папка для готового результата
  --now                 срочно: первым в очереди
  --lang LANG           язык речи для Krisp: ru, en, de… или auto; без него — язык ролика по
                        площадке, у файла — ru
  --keep-media          оставить исходный файл записи в папке результата
  --engine {auto,local,krisp}
                        чем расшифровать это задание: auto — Krisp, если подключён, иначе на Mac;
                        local — на Mac; krisp — только Krisp; без флага — по настройке engine
  --hotword ТЕРМИН      термин этого задания (имя, название, англ. слово); флаг повторяется, к ним
                        добавятся общие из настройки hotwords. Parakeet и TinyASR учитывают их при
                        расшифровке; после любого движка похожие по звучанию слова исправляются
  --again               готовое или dead задание с той же ссылкой — сделать заново
  --wait                ждать конца задания (события службы): ход — в stderr, в конце путь к папке
                        результата в stdout; код 0 готово (и с предупреждением о пропуске речи:
                        поле warnings), 4 уже было, 5 не вышло, 6 срок ожидания
  --timeout СЕК         с --wait: сколько секунд ждать; по сроку код 6, задание НЕ отменяется
  --json                машиночитаемый ответ: один JSON-объект в stdout

примеры:
# в очередь, номер задания сразу
media-transcribe add https://youtu.be/<id>
# ждать конца, итог одним JSON
media-transcribe add https://youtu.be/<id> --wait --json
# файл без кадров, речь на английском
media-transcribe add ~/Movies/zoom.mp4 --frames none --lang en
# расшифровать заново (без --again — код 4)
media-transcribe add https://youtu.be/<id> --again
```

## media-transcribe status

```
usage: media-transcribe status [-h] [--json]

options:
  -h, --help  show this help message and exit
  --json      машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe show

```
usage: media-transcribe show [-h] [--json] target

Цель — номер задания, ссылка или путь к файлу записи. Ничего не ставит и не меняет. Строка
«проверьте: пропуск …» (в --json — result.warnings) — там слышна речь без слов; «дорасшифровано на
Mac» — такой участок заполнен локальной моделью.

positional arguments:
  target      номер задания, ссылка или путь к файлу

options:
  -h, --help  show this help message and exit
  --json      машиночитаемый ответ: один JSON-объект в stdout

примеры:
media-transcribe show 42
# job и result.dir — папка с transcript.md
media-transcribe show https://youtu.be/<id> --json
```

## media-transcribe pause

```
usage: media-transcribe pause [-h] [--json] [id]

positional arguments:
  id

options:
  -h, --help  show this help message and exit
  --json      машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe resume

```
usage: media-transcribe resume [-h] [--json] [id]

positional arguments:
  id

options:
  -h, --help  show this help message and exit
  --json      машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe cancel

```
usage: media-transcribe cancel [-h] [--delete-files] [--json] id

positional arguments:
  id

options:
  -h, --help      show this help message and exit
  --delete-files  удалить и папку задания
  --json          машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe forget

```
usage: media-transcribe forget [-h] [--json] id

positional arguments:
  id

options:
  -h, --help  show this help message and exit
  --json      машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe decide

```
usage: media-transcribe decide [-h] [--json] id {continue,cancel}

positional arguments:
  id
  {continue,cancel}  continue — всё равно расшифровать, cancel — отменить

options:
  -h, --help         show this help message and exit
  --json             машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe retry

```
usage: media-transcribe retry [-h] [--json] id

positional arguments:
  id

options:
  -h, --help  show this help message and exit
  --json      машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe speakers

```
usage: media-transcribe speakers [-h] [--json] id [КЛЮЧ=ИМЯ ...]

Ключ — как в подписи transcript.md: 1, 2… У записи из кусков — <кусок>:<номер> (1:2 — второй
спикер первого куска): Krisp нумерует спикеров каждого куска заново. Одно имя на несколько ключей
— один человек. Пустое имя (2=) — снова «Спикер 2».

positional arguments:
  id
  КЛЮЧ=ИМЯ

options:
  -h, --help  show this help message and exit
  --json      машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe krisp

```
usage: media-transcribe krisp [-h] {space,probe} ...

positional arguments:
  {space,probe}
    space        занятое место в хранилище Krisp
    probe        проба моста на тестовой встрече (раз в сутки служба делает её сама)

options:
  -h, --help     show this help message and exit
```

## media-transcribe krisp space

```
usage: media-transcribe krisp space [-h] [--json]

options:
  -h, --help  show this help message and exit
  --json      машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe krisp probe

```
usage: media-transcribe krisp probe [-h] [--set ID | --create] [--json]

options:
  -h, --help  show this help message and exit
  --set ID    id тестовой встречи (32 hex) — запомнить и проверить; пустая строка — убрать
  --create    создать тестовую встречу «mt: probe (не удалять)»: синтетическая речь (say),
              загрузка в Krisp, затем --set на неё и проба
  --json      машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe settings

```
usage: media-transcribe settings [-h] [--json] [key] [value]

Ключи: extra_hosts (домены через запятую, например example.org,example.com; пусто — убрать),
krisp_limit_bytes (байт; 0 или пусто — вернуть умолчание), engine (auto — Krisp, если подключён,
иначе на Mac; local — всегда на Mac; krisp — только Krisp), krisp_failure (что делать, когда Krisp
отказал, при engine auto: local — расшифровать на Mac с пометкой; pause — пауза очереди),
local_model (auto — по свободной памяти и языку задания в начале расшифровки; parakeet — точнее на
английском, до ~3 ГБ памяти; tinyasr — TinyASR, до 0,3 ГБ памяти; gigaam — GigaAM v4 для русского
и английского, до 2 ГБ, GigaAM Multilingual для остальных языков, до ~5 ГБ; auto берёт parakeet,
при нехватке памяти — tinyasr, а если она не готова или упала — gigaam), hotwords (общие термины
через запятую, например Kubernetes,Claude Code: имена, названия, английские слова; Parakeet и
TinyASR учитывают их при расшифровке, после любого движка похожие по звучанию слова исправляются),
krisp_vocabulary (on — слова терминов уходят в словарь Krisp; off — по умолчанию: в пробе
29.12.2026 словарь на загруженные файлы не подействовал). update_check (on — по умолчанию: служба
раз в сутки спрашивает GitHub о новой версии; off — нет). Пусто — вернуть умолчание.

positional arguments:
  key         extra_hosts | krisp_limit_bytes | engine | krisp_failure | local_model | hotwords |
              krisp_vocabulary | update_check
  value       новое значение; пустая строка — вернуть умолчание

options:
  -h, --help  show this help message and exit
  --json      машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe doctor

```
usage: media-transcribe doctor [-h] [--updates] [--json]

Независимые проверки с итогом ok, warn, fail или off (не подключено: Krisp, мост — не сбой);
служба не нужна. Код выхода 0 — fail нет, 7 — есть. Ничего не меняет; ключ Krisp — только наличие
записи в Связке. С --updates — только сверка закреплённых версий расшифровки на Mac с PyPI,
Hugging Face и GitHub (нужна сеть, код выхода 0 при любом итоге).

options:
  -h, --help  show this help message and exit
  --updates   есть ли новее пакеты окружения расшифровки (parakeet-mlx, onnx-asr, onnxruntime),
              ревизии моделей и библиотека TinyASR; только отчёт, ничего не ставит
  --json      машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe setup

```
usage: media-transcribe setup [-h] [--model {parakeet,tinyasr,gigaam,gigaam-multi}]
                              [--build-tinyasr] [--pot] [--json]

Ставит окружение в ~/.local/share/media-transcribe (MT_ASR меняет папку), веса моделей — в общий
кэш Hugging Face (HF_HUB_CACHE, HF_HOME/hub, иначе ~/.cache/huggingface/hub): модель, которая там
уже есть той же ревизии, не качается заново. Проверяет место на диске и sha256 весов. Повтор
безопасен: готовое пропускается. Служба не нужна.

options:
  -h, --help            show this help message and exit
  --model {parakeet,tinyasr,gigaam,gigaam-multi}
                        только эта модель (можно несколько раз); без флага — parakeet (~6 мин на
                        час звука, до ~3 ГБ памяти, 25 европейских языков), tinyasr (до 0,3 ГБ,
                        пакеты русского и английского по ~33 МБ, остальные языки докачиваются по
                        заданию) и gigaam (запас TinyASR: GigaAM v4, русский и английский, до 2
                        ГБ); по желанию gigaam-multi (GigaAM Multilingual v2, ещё 19 языков, до ~5
                        ГБ памяти, 3,1 ГБ весов); модель задания выбирают настройка local_model и
                        язык задания
  --build-tinyasr       собрать бинарь tinyasr-cli из исходников (нужен Rust), а не скачивать из
                        релиза
  --pot                 ещё генератор PO-токенов YouTube (bgutil на Deno): реже проверка «вы не
                        бот»; по желанию
  --json                машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe search

```
usage: media-transcribe search [-h] [--limit LIMIT] [--json] query [query ...]

Ищет в папке результатов (MT_OUT, по умолчанию ~/Documents/media-transcribe) абзацы transcript.md,
где есть все слова запроса; регистр и диакритика не важны (ё = е), слово* — по началу слова.
Служба не нужна: свой индекс SQLite FTS5 в MT_HOME догоняет папку перед каждым поиском. Ничего не
найдено — код 0 и пустой список.

positional arguments:
  query          слова запроса

options:
  -h, --help     show this help message and exit
  --limit LIMIT  сколько мест вернуть (по умолчанию 20)
  --json         машиночитаемый ответ: один JSON-объект в stdout

примеры:
media-transcribe search harness
# по началу слова: агент, агенты, агентов
media-transcribe search 'агент* память' --json
```

## media-transcribe update

```
usage: media-transcribe update [-h] [--check | --rollback | --local] [--now] [--wait МИНУТ]
                               [--yes] [--json]

Ставит последний релиз в папку клона и приводит в соответствие всё остальное: зависимости, службу,
приложение в строке меню, команду uv tool, модели на Mac. Идущий шаг расшифровки служба сначала
доделывает, очередь после обновления продолжается. Перед сменой схемы базы очереди снимается её
копия.

options:
  -h, --help    show this help message and exit
  --check       только узнать, есть ли новая версия; ничего не менять
  --rollback    вернуть версию, стоявшую до последнего обновления
  --local       ничего не скачивать: переприменить стоящий код (после своего git pull)
  --now         не ждать конца идущего шага: после перезапуска службы он начнётся заново
  --wait МИНУТ  сколько ждать конца идущего шага (по умолчанию 60); дольше — код выхода 6
  --yes         с --rollback: согласие вернуть и прежнюю базу очереди, если новая версия её
                сменила
  --json        машиночитаемый ответ: один JSON-объект в stdout
```

## media-transcribe serve

```
usage: media-transcribe serve [-h]

options:
  -h, --help  show this help message and exit
```

## media-transcribe install

```
usage: media-transcribe install [-h]

options:
  -h, --help  show this help message and exit
```

## media-transcribe uninstall

```
usage: media-transcribe uninstall [-h] [--dry-run] [--purge] [--yes]

Без флагов убирает только службу (LaunchAgent). --purge убирает ещё приложение в ~/Applications,
корень службы (MT_HOME), журнал, команду uv tool и ссылку навыка. Никогда не трогает папку
результатов (MT_OUT), сертификат подписи и ключ Krisp: как убрать их вручную, команда печатает.

options:
  -h, --help  show this help message and exit
  --dry-run   напечатать, что убрал бы --purge, и что из этого есть; ничего не трогать
  --purge     убрать службу, приложение, корень службы, журнал, uv tool и ссылку навыка; без
              терминала нужен --yes
  --yes       с --purge: не спрашивать подтверждения (обязателен без терминала)
```
