# Установка, обновление, удаление

Установка по шагам: у каждого шага есть проверка и ожидаемый вывод. Не прошла проверка — дальше не идите, смотрите
[«Если что-то не так»](#если-что-то-не-так). Пометка «не проверено» значит, что утверждение не прогонялось на живой
системе. Как пользоваться после установки — [usage.md](usage.md).

## Быстрая установка

Из папки проекта, после `git clone`:

```bash
make bootstrap                 # или: tools/bootstrap.sh
make bootstrap ARGS=--no-app   # без приложения в строке меню (нет Xcode Command Line Tools)
```

Скрипт [`tools/bootstrap.sh`](../tools/bootstrap.sh) проходит шаги 1–3, 8 (сертификат, сборка и запуск приложения)
и 10–11 ниже и в конце запускает проверку `media-transcribe doctor`. Каждый
шаг можно повторять: что уже сделано, он пропускает. Строка шага — `ок`, `пропущено` или `не ок` (причина рядом;
остальные шаги идут дальше, код выхода 1). Программы берутся из [Brewfile](../Brewfile). Приложение пересобирается,
только если номер сборки (число коммитов) изменился; всегда — `MT_BOOTSTRAP_REBUILD=1 make bootstrap`. Папку вместо
ссылки навыка скрипт не трогает, а предупреждает.

Krisp необязателен. Руками остаются ключ Krisp (шаг 4) и мост с входом в Krisp (шаги 5–6): их нельзя сделать без вас, скрипт в конце
печатает, что именно. Шаги ниже — те же действия по одному, с проверкой каждого: нужны, если `bootstrap` написал «не ок».

Что нужно сразу, а что позже:

| Шаг | Нужен для | Без него |
|---|---|---|
| 1–3 | службы и команды | ничего не работает |
| 3а | расшифровки на Mac (по умолчанию) | речь без субтитров расшифровывается только в Krisp (если он подключён) |
| 4 (по желанию) | расшифровки в Krisp — разгрузки Mac | речь расшифровывается на Mac |
| 5 (по желанию) | слов со временем, места в Krisp, уборки встреч | Krisp не работает: время слов берётся только через мост |
| 6 (по желанию) | YouTube-роликов, где нужен вход | открытые ролики идут как гость |
| 7 | — | шаг убран: ссылки `t.me/…` служба не принимает |
| 8 | приложения в строке меню | всё работает из консоли |
| 9–11 | проверки Krisp, команды и навыка для агентов | — |

## 0. Mac

```bash
sw_vers -productVersion     # 15.0 или выше
uname -m                    # arm64
```

macOS 15 — минимум приложения (`LSMinimumSystemVersion`). Apple Silicon: у службы `PATH` с `/opt/homebrew/bin`
(`/usr/local/bin` тоже есть, но Intel не проверялся).

## 1. Программы Homebrew

```bash
brew install ffmpeg deno
```

Проверка:

```bash
ffmpeg -version | head -1          # ffmpeg version …
ffprobe -version | head -1         # ffprobe version …
deno --version | head -1           # deno …
```

Зачем: `ffmpeg`/`ffprobe` — звук и кадры; `deno` — yt-dlp решает им задачи плеера YouTube (без него
скачивание с YouTube ломается чаще), на нём же работает генератор PO-токенов (`setup --pot`, по желанию,
[usage.md](usage.md#youtube-подтвердите-что-вы-не-бот)). `doctor` показывает версию Deno.
Служба берёт программы из `/opt/homebrew/bin` — не из вашего `PATH`.
Текст на кадрах (режим `--frames describe`) читает встроенное распознавание macOS — Apple Vision через пакет
`ocrmac`, его ставит `uv sync` (шаг 2); Homebrew для этого не нужен. Tesseract не используется с 22.12.2026: на кадрах
записей экрана он заметно хуже (`adapters/ocr.py`).

## 2. Python и код

```bash
brew install uv                    # или https://docs.astral.sh/uv/ ; проверка: uv --version
git clone https://github.com/latark/media-transcribe && cd media-transcribe
uv sync
uv run media-transcribe --version  # 0.2.0
```

`uv sync` сам ставит Python 3.14 (файл `.python-version`) и зависимости в `.venv/` проекта (в том числе yt-dlp).
Дальше все команды — из папки проекта через `uv run`; без `uv run` — после шага 10.

## 3. Служба

```bash
uv run media-transcribe install
uv run media-transcribe status
```

Ожидаемо: `служба поставлена: ~/Library/LaunchAgents/com.latark.media-transcribe.plist`, затем
`очередь: работает; выполняется 0, ждёт 0`. Служба стартует при входе в систему и поднимается после падения.

```bash
launchctl print gui/$(id -u)/com.latark.media-transcribe | grep -E "state|program ="
# state = running
# program = <папка проекта>/.venv/bin/python
```

`install` — из папки проекта: в plist записывается python из `.venv` проекта. Журнал —
`~/Library/Logs/media-transcribe/service.log`. Без launchd, в одном окне: `uv run media-transcribe serve`.

## 3а. Расшифровка на Mac

```bash
uv run media-transcribe setup                   # Parakeet v3 (~2,3 ГБ), TinyASR (~0,15 ГБ) и GigaAM v4 (~0,9 ГБ)
uv run media-transcribe setup --model gigaam-multi  # по желанию: GigaAM Multilingual v2 (~3,1 ГБ) для других языков
uv run media-transcribe setup --model gigaam    # только выбранные (флаг можно повторить)
uv run media-transcribe setup --pot             # по желанию: PO-токены YouTube (usage.md, «YouTube»)
```

`setup` ставит своё окружение Python 3.12 (`uv venv`, версии пакетов закреплены) в `~/.local/share/media-transcribe`
(с `MT_ASR` — в неё) и веса моделей в общий кэш Hugging Face: `HF_HUB_CACHE`, иначе `HF_HOME/hub`, иначе
`~/.cache/huggingface/hub` — тот же, что у других программ на `huggingface_hub`. Ревизия каждой модели закреплена,
у весов сверяется sha256. Та же ревизия уже есть в кэше (её скачала другая программа) — `setup` пишет «модель уже
есть: <путь>, не скачиваю» и второй копии не делает. Нужны сеть и `uv`; ход скачивания виден в терминале. Повтор
безопасен: готовое пропускается. Проверка — `media-transcribe doctor`, строка «расшифровка на Mac»: `ok`.
Есть ли новее закреплённых пакетов окружения и ревизий моделей — `media-transcribe doctor --updates` (только отчёт,
ничего не ставит; раз в неделю его же гоняет GitHub Actions, workflow `updates`).

Веса, скачанные до 25.12.2026 в `~/.local/share/media-transcribe/models`, `setup` переносит в общий кэш
переименованием (без копии, если кэш на том же диске) и удаляет старую папку только после сверки sha256 перенесённых
весов; в конце пишет размеры до и после. Служба кэш только читает (`HF_HUB_OFFLINE=1`) и токен Hugging Face не
получает: процессу модели передаётся только `HF_HUB_CACHE`.

TinyASR — запасная модель ([ADR 0010](adr/0010-tinyasr-fallback.md)). Ей нужна программа `tinyasr-cli`
([GPL-3.0](../tinyasr-cli/README.md)): `setup` скачивает закреплённый релиз под macOS arm64 и сверяет sha256.
`setup --build-tinyasr` вместо этого собирает её из исходников — нужен Rust (`cargo`). Программу не удалось
получить при `setup` без `--model` — он предупредит и поставит остальное; тогда запасной работает GigaAM v4.

Какую модель брать — настройка `local_model`: по умолчанию `auto`, выбор по свободной памяти в начале каждого
задания ([usage.md](usage.md#чем-расшифровывать)); явно — `media-transcribe settings local_model gigaam`, в
приложении — «Настройки» → «Расшифровка». Parakeet нужно ~4 ГБ свободной памяти, TinyASR — ~0,5 ГБ, GigaAM v4 —
~2 ГБ (замеры — ADR [0009](adr/0009-local-engine-default.md) и [0010](adr/0010-tinyasr-fallback.md)). TinyASR берёт
пакет языка задания (скачивается при первом задании на новом языке), GigaAM v4 знает русский и английский; задания с
`--lang auto` идут в Parakeet или, если поставлена, в GigaAM Multilingual v2 (~5 ГБ).

С 28.12.2026 вместо GigaAM v3 — v4: после обновления `doctor` пишет «gigaam не готова», пока не
запущен `media-transcribe setup`. Папку v3 в кэше `setup` не удаляет (`models--istupakov--gigaam-v3-onnx`, 0,9 ГБ) —
освободить место можно, как ниже.

Удаление — папка `~/.local/share/media-transcribe`. Общий кэш моделей ни `uninstall`, ни `--purge` не трогают:
им могут пользоваться другие программы. Освободить место — `hf cache ls` и `hf cache rm <модель>` (пакет
`huggingface_hub`) или удалить папки `models--mlx-community--parakeet-tdt-0.6b-v3`,
`models--istupakov--gigaam-v4-onnx`, `models--istupakov--gigaam-multilingual-v2-onnx`,
`models--TelegramMessenger--TinyASR` в кэше.

## 4. Ключ Krisp

Ключ создаёт владелец аккаунта: Krisp → Settings → Integrations → Developer Tools → API → Create, право Write.
Лежит в Связке ключей, служба `media-transcribe-krisp`, учётная запись `token`. Если записи с этим именем нет, читается
прежнее имя `expert-corpus-krisp`. Без ключа задания без субтитров получают `KRISP_NOT_CONFIGURED` (остальные идут), а
`doctor` пишет «не подключено». Расшифровки на самом Mac пока нет (ADR [0009](adr/0009-local-engine-default.md)).

```bash
security add-generic-password -U -s media-transcribe-krisp -a token -w   # без значения: ключ спросит скрыто, дважды
```

Проверка без вывода самого ключа:

```bash
security find-generic-password -s media-transcribe-krisp -a token >/dev/null && echo есть     # есть
```

Что ключ рабочий, покажет проба Krisp (шаг ниже). При первом чтении ключа служба может вызвать окно Связки —
«Всегда разрешать» (не проверено на чистой Связке). Ключ на экран, в чаты и репозиторий не выводить; `-w "ключ"`
в командной строке не писать — его видно в списке процессов.
Подробности API — [krisp-api.md](krisp-api.md).

## 5. Мост (browser-bridge) и вход в Krisp

Мост — расширение в вашем Chrome и хост native messaging. Через него служба берёт слова со временем, смотрит место в
Krisp и убирает свои тестовые и рабочие встречи. Установка — в README проекта browser-bridge (`scripts/install.sh`,
затем расширение загружается руками один раз). Войдите в Krisp (app.krisp.ai) в том профиле Chrome, где стоит мост.

```bash
<папка browser-bridge>/bin/bridge status
# chrome […]: работает (хост …, профиль …; модули: krisp, …; держит chrome.sock)
```

В строке должен быть модуль `krisp`. Нет строки или `NO_BRIDGE` — Chrome закрыт или расширение не загружено.
Папку Chrome служба не читает никогда (ADR [0003](adr/0003-bridge-not-cdp.md), [0006](adr/0006-youtube-cookies-chrome-profile.md)).

## 6. Профиль Chrome для YouTube

Отдельный профиль Chrome со входом в аккаунт YouTube (ADR [0006](adr/0006-youtube-cookies-chrome-profile.md)). В нём
тоже стоит расширение «Мост», а модуль привязан по почте профиля:

```bash
<папка browser-bridge>/bin/bridge bind youtube <почта профиля>
<папка browser-bridge>/bin/bridge status
# chrome [youtube / <почта>]: работает (…; модули: youtube)
```

Привязка записывается в `~/.config/browser-bridge/profiles.json`. Служба сама открывает профиль без окна
(`open -g -na "Google Chrome" --args --profile-email=… --no-startup-window`), если он закрыт, а сам Chrome запущен.
Проверка входа: поле `queue.youtube` в `uv run media-transcribe status --json` и строка «YouTube» в окне приложения
(приложение показывает то же и кнопку «Проверить вход»; служба проверяет сама раз в 2 часа и при отказе).

## 7. Telegram (не входит в службу)

Ссылки `t.me/…` служба не принимает: `add` отвечает `NOT_ALLOWED`. Вложение поста скачивается отдельным
инструментом чтения Telegram, дальше файл добавляется как обычный: `media-transcribe add <файл>`. Ставить для этого
здесь ничего не нужно.

## 8. Сертификат подписи и приложение в строке меню

Нужны Xcode Command Line Tools (`swift --version` — Swift 6.2 или новее).

```bash
tools/make-signing-identity.sh
security find-identity -p codesigning | grep "media-transcribe dev"    # одна строка с хешем
```

Скрипт создаёт самоподписанный сертификат «media-transcribe dev» в связке login (10 лет), повторный запуск ничего не
делает. Нужен, чтобы подпись приложения не менялась при каждой пересборке: иначе macOS забывает разрешения
(уведомления) и регистрацию автозапуска. **Сертификат не пересоздавайте** без нужды: у нового хеш другой.

```bash
app/scripts/bundle.sh              # около минуты; в конце «Подпись: сертификат «media-transcribe dev»» и «Собрано: …»
codesign --verify --deep --strict --verbose=2 "app/build/Media Transcribe.app"    # valid on disk
mkdir -p ~/Applications
ditto "app/build/Media Transcribe.app" ~/Applications/"Media Transcribe.app"
open ~/Applications/"Media Transcribe.app"
```

Приложение держите именно в `~/Applications`: агент автозапуска указывает на тот экземпляр, который его зарегистрировал.
При первом запуске приложение регистрирует себя в автозапуске и просит разрешение на уведомления — разрешите. Если
в «Системные настройки → Основные → Объекты входа» оно «требует одобрения», включите его там.

Проверка: в строке меню значок «звуковая волна»; открыв его, вы видите «Krisp работает …» и поле «Добавить». Надпись
«Служба не запущена» — вернитесь к шагу 3.
Подпись: после подписи `bundle.sh` печатает `codesign -d -r-` и сверяет требование к подписи (строка `designated`)
с эталоном `~/Library/Application Support/media-transcribe/app-requirement.txt`. Первая сборка, подписанная
сертификатом, записывает эталон («Эталон требования записан: …»). Дальше требование изменилось или подпись ad-hoc —
громкое «ВНИМАНИЕ» в выводе: разрешение на уведомления и вход могут сброситься. Смена нарочная (новый сертификат) —
удалите файл эталона, следующая сборка запишет новый. Установленное приложение с эталоном сверяет
`media-transcribe doctor`. Вручную:

```bash
codesign -d -r- ~/Applications/"Media Transcribe.app" 2>&1 | grep designated
# designated => identifier "com.latark.media-transcribe.bar" and certificate leaf = H"<хеш>"
```

Карантин: `xattr ~/Applications/"Media Transcribe.app"` — пусто (приложение собрано локально, Gatekeeper не
вмешивается; проверено на одном Mac, 11.12.2026).

## 9. Проба Krisp

Один раз: создаёт тестовую встречу «mt: probe (не удалять)» (синтетическая русская речь, `say -v Milena`, ~25 с) и
проверяет всю цепочку — ключ, загрузку, мост.

```bash
uv run media-transcribe krisp probe --create     # до нескольких минут; в конце «проба Krisp: в порядке (…)»
uv run media-transcribe krisp space              # Krisp: занято X ГБ из 10 ГБ, встреч N
```

Голос Milena должен быть установлен (Системные настройки → Универсальный доступ → Речь → Системный голос → Milena;
не проверено на чистой системе). Дальше служба сама повторяет пробу раз в сутки. Встречу не удаляйте.

## 10. Команда для агентов

Чтобы `media-transcribe` работала из любой папки и в сессиях агентов:

```bash
uv tool install -e .               # ссылка на исходники: правки кода видны сразу
media-transcribe --version         # 0.2.0
which media-transcribe             # ~/.local/bin/media-transcribe
```

Команда не найдена — `uv tool update-shell`, затем новое окно терминала. Это только клиент: служба ставится из
папки проекта (шаг 3), а не из этой копии. Вариант копией: `uv tool install --from . media-transcribe`
(обновлять: `uv tool upgrade media-transcribe`).

## 11. Навык для агентов Claude Code

```bash
mkdir -p ~/.claude/skills
ln -s "$PWD/skills/media-transcribe" ~/.claude/skills/media-transcribe
ls -l ~/.claude/skills/media-transcribe/SKILL.md       # файл виден по ссылке
```

После этого агент сам зовёт `media-transcribe`, когда просят расшифровать видео. Правила — [usage.md](usage.md#для-агентов).

## Проверка установки

```bash
media-transcribe doctor            # в конце «итог: ok N, warn M, fail 0»; код выхода 0
```

`fail` — что-то из шагов 1–9 не сделано или сломано: под строкой — команда исправления. `warn` — необязательное
(голос Milena, приложение, вход в YouTube, тестовая встреча, команда или навык); `off` — «не подключено» (нет Krisp
или моста), это не сбой; подробности —
[usage.md](usage.md#проверка-установки-doctor).

## Обновление

```bash
media-transcribe update             # до последней версии
media-transcribe update --check     # только узнать, есть ли новая
media-transcribe update --rollback  # вернуть версию, что стояла до обновления
```

То же делает кнопка «Обновить» в приложении: оно само скажет, что вышла новая версия (служба спрашивает GitHub раз
в сутки; `media-transcribe settings update_check off` — не спрашивать). Задания не теряются: очередь доделывает
идущий шаг (до часа; `--now` — не ждать, шаг начнётся заново), встаёт на паузу и после обновления идёт дальше.
Перезапускаются служба и приложение, заодно обновляются программы из `Brewfile`, команда `uv tool` и уже
поставленные модели. В конце — `doctor`.

- **Нужна копия из `git clone`** без своих правок, на `main` или на теге. Правили код сами и хотите применить —
  `media-transcribe update --local` (ничего не скачивает).
- **Стоит версия 0.1.0** (там команды `update` ещё нет) — один раз из папки проекта:
  `git pull && uv sync && uv run media-transcribe update --local`.
- **Не вышло или прервали** — вывод команды, при обновлении кнопкой и после закрытия терминала —
  `~/Library/Logs/media-transcribe/update.log`. Повторить можно сколько угодно раз: `update` доделывает начатое, даже
  если код уже новый. Так же он догоняет службу после своего `git pull`.
- **Откат** возвращает прежний код. Если новая версия сменила базу очереди, спросит согласия (`--yes`): база вернётся
  из копии, снятой перед обновлением (`~/Library/Application Support/media-transcribe/backups/`), задания после
  обновления из неё пропадут, расшифровки на диске останутся. Не вышел на полпути — вернётся новая версия со
  службой; откат можно повторить. Код уже прежний, а служба или приложение не встали — повторный
  `--rollback` доводит откат, не возвращая новую версию. На версию без команды `update` (0.1.0) так не откатиться — только вручную через
  git.
- **Мост** (browser-bridge) обновляется отдельно: `git pull` в его папке и «Обновить» у расширения в
  `chrome://extensions`.

## Удаление

Одной командой:

```bash
uv run media-transcribe uninstall --dry-run      # печатает, что убрал бы --purge и что из этого есть; ничего не трогает
uv run media-transcribe uninstall --purge        # убирает то, что в таблице помечено «да», после вопроса y/N
uv run media-transcribe uninstall --purge --yes  # без вопроса (без терминала `--yes` обязателен)
```

Без флагов `uninstall` убирает только службу. `--purge` убирает строки таблицы с пометкой «да» в таком порядке:
служба, приложение (перед этим завершается), корень службы, журнал, `uv tool`, ссылка навыка. Пути берутся из
`MT_HOME`, `MT_OUT`, `MT_LOGS`, как их видит служба. Защита: удаляется только внутри домашней папки пользователя, никогда
не папка результатов `MT_OUT` и не то, что её содержит или лежит в ней. Корень службы вне домашней папки (например,
`MT_HOME=/tmp/…`) `--purge` не трогает: уберите его сами. Ссылка удаляется как ссылка; навык-папка не удаляется.
Код выхода: 0 — готово, 1 — часть не убрана («не ок» в выводе), 2 — нет подтверждения.

| Что | Где | `--purge` | Как убрать руками |
|---|---|---|---|
| Приложение и его автозапуск | `~/Applications/"Media Transcribe.app"` | да | «Выйти» в меню приложения; `rm -r ~/Applications/"Media Transcribe.app"`; запись в «Основные → Объекты входа» исчезнет после удаления или уберите её там |
| Служба | `~/Library/LaunchAgents/com.latark.media-transcribe.plist` | да | `uv run media-transcribe uninstall` |
| База очереди, рабочие папки заданий, журнал загрузок Krisp, сокет | `~/Library/Application Support/media-transcribe/` (`MT_HOME`) | да | `rm -r "$HOME/Library/Application Support/media-transcribe"` |
| Журнал службы | `~/Library/Logs/media-transcribe/` (при `MT_LOGS` — только `service.log` в ней) | да | `rm -r ~/Library/Logs/media-transcribe` |
| Команда для агентов | `~/.local/bin/media-transcribe` | да | `uv tool uninstall media-transcribe` |
| Навык | `~/.claude/skills/media-transcribe` | да, только ссылка | `rm ~/.claude/skills/media-transcribe` (только ссылка) |
| Сертификат подписи | связка login, «media-transcribe dev» | **нет** | `security delete-identity -c "media-transcribe dev"` (не проверено) или «Связка ключей» → найти → удалить |
| Среда проекта | `<папка проекта>/.venv` | нет | удалить папку проекта или `.venv` |
| Ключ Krisp | Связка, служба `media-transcribe-krisp` (или прежнее имя `expert-corpus-krisp`) | **нет** | `security delete-generic-password -s media-transcribe-krisp -a token`; запись с прежним именем может читать и expert-corpus — её не удаляйте, если пользуетесь им |

Не удаляется само и не должно удаляться без вашего решения:

- **`~/Documents/media-transcribe/` (`MT_OUT`) — ваши результаты** (расшифровки и кадры). `uninstall`, в том числе
  `--purge`, и пункты выше их не трогают.
- Тестовая встреча «mt: probe (не удалять)» в Krisp и записи о других встречах — в вашем аккаунте Krisp.
- Мост и профиль Chrome для YouTube — отдельные проекты со своим удалением.

Проверка, что ничего не осталось:

```bash
launchctl print gui/$(id -u)/com.latark.media-transcribe 2>&1 | head -1    # Could not find service …
ls ~/Library/LaunchAgents | grep media-transcribe                           # пусто
```

## Если что-то не так

Сначала — `doctor`: он проверяет всё из шагов 1–11 и у каждой проблемы печатает команду исправления.

```bash
uv run media-transcribe doctor            # строки ok / warn / FAIL / off; под каждой проблемой — «исправить: …»
uv run media-transcribe doctor --json     # то же для агента; код выхода 7, если есть fail
```

Службе он не нужен. Описание проверок и итогов — [usage.md](usage.md#проверка-установки-doctor). Дальше — журнал
и состояние:

```bash
tail -n 30 ~/Library/Logs/media-transcribe/service.log
uv run media-transcribe status
```

### Служба не запускается (launchd)

| Симптом | Проверка | Что делать |
|---|---|---|
| `media-transcribe` отвечает «служба media-transcribe не запущена», код 3; `doctor` — FAIL у «LaunchAgent службы» или «служба в launchd» | `launchctl print gui/$(id -u)/com.latark.media-transcribe` — «Could not find service» | `uv run media-transcribe install` из папки проекта |
| Служба есть, но `state` не `running` | `tail -n 30` журнала; `plutil -lint ~/Library/LaunchAgents/com.latark.media-transcribe.plist` — «OK» | исправить причину из журнала; повторить `install` |
| В plist путь к python, которого нет (проект перенесли, `.venv` удалён) | `plutil -p ~/Library/LaunchAgents/com.latark.media-transcribe.plist \| grep python` и `ls` этого пути | `uv sync`, затем `uv run media-transcribe install` из папки проекта |
| Служба отключена | `launchctl print-disabled gui/$(id -u) \| grep media-transcribe` — `disabled` (не проверено: по launchd.info) | `launchctl enable gui/$(id -u)/com.latark.media-transcribe`, затем `install` |
| `install` падает «код 5 … Input/output error» | прежняя служба ещё выходит | `install` сам ждёт до 30 с и повторяет 5 раз; если не вышло — подождите минуту и повторите |
| Службу запускали из tool-копии | в plist python лежит в `~/.local/share/uv/tools/…` | `install` из папки проекта: он выберет `.venv` проекта |

Служба перезапускается сама после падения и ошибки (`KeepAlive`), но не после штатной остановки.

### Приложение пишет «Служба не запущена»

Приложение само переподключается раз в 30 с; после 5 неудач перестаёт, пока вы не откроете окно меню или не
разбудите Mac. Поставьте службу (шаг 3) и откройте меню. Если служба идёт, а приложение «не видит»: сокет
`~/Library/Application Support/media-transcribe/mt.sock` должен существовать (`ls`).

### Подпись, разрешения, уведомления

- Приложение просит разрешения заново или пропало из «Объектов входа» — подпись изменилась после пересборки.
  `media-transcribe doctor`, строка «подпись приложения», сравнивает требование к подписи установленного приложения
  с эталоном (`app-requirement.txt`, его пишет `bundle.sh`): хеш после `certificate leaf =` должен совпасть. Не
  совпал — сертификат пересоздавали или собрали без него (в выводе `bundle.sh` будет «Подпись: ad-hoc» и
  «ВНИМАНИЕ»): сделайте `tools/make-signing-identity.sh`, пересоберите.
- Нет уведомлений: «Системные настройки → Уведомления → Media Transcribe» — разрешить. Отказ после первого
  запроса меняется только там (по общему поведению macOS — не проверено на этом приложении).
- Уведомления работают только из `.app`: голый бинарник из `.build` их показать не может.
- Пересборка с тем же сертификатом сохраняет разрешения — утверждение разработки, повторной проверки на чистой
  системе нет.

### Очередь на паузе

| В скобках | Причина | Что делать |
|---|---|---|
| `power` | включён режим энергосбережения; приложение остановило тяжёлые шаги (звук, кадры) | снимется само, когда режим выключат; вручную — `media-transcribe resume` |
| `thermal` | Mac перегрет (`thermalState` serious и выше) | остыть; снимется само |
| `user` | вы поставили паузу | `media-transcribe resume` |
| `update` | идёт обновление | подождать; прервали — служба снимет паузу сама |
| `NOT_LOGGED_IN` | Krisp не вошёл в профиле Chrome с мостом, либо Связка ключей заперта или ждёт ответа на окно доступа (30 с) | войти в Krisp (app.krisp.ai) или открыть Связку и разрешить доступ; затем `resume` |
| `SHAPE` | Krisp или мост ответили не в той форме (сайт Krisp изменился, мост старый) | обновить мост (шаг 5); `krisp probe`; не прошла — завести задачу с `service.log` |
| `NO_BRIDGE`, `PROFILE_NOT_RUNNING`, `WRONG_PROFILE`, `AMBIGUOUS_PROFILE` | Chrome закрыт, расширение не загружено, открыт не тот профиль, мост в нескольких профилях без привязки | открыть Chrome; `bridge status`; `bridge bind <модуль> <почта>` |
| `KRISP_NO_SPACE` | в Krisp меньше 15 % места | см. ниже |
| `DISK_FULL` | диск Mac полон | освободить место; `resume` |

Паузы `power` и `thermal` ставит приложение; без приложения их нет: служба питание и нагрев не видит.

### Krisp не подключён

Задание `dead` с `KRISP_NOT_CONFIGURED` — ключа Krisp в Связке нет ни под одним именем, а движок — `krisp`
(или `auto` с `krisp_failure pause`). Очередь не на паузе. Либо расшифровка на Mac (`settings engine auto` и
[шаг 3а](#3а-расшифровка-на-mac)), либо ключ ([шаг 4](#4-ключ-krisp)) и мост (шаг 5); затем
`media-transcribe retry <номер>`.

### Расшифровка на Mac не поставлена

Задание `dead` с `LOCAL_NOT_READY` — нет окружения или ни одной нужной модели. `media-transcribe setup` (или
`setup --model gigaam`, если выбрана она), затем `media-transcribe retry <номер>`.

### Нет места в Krisp

```bash
uv run media-transcribe krisp space      # Krisp: занято X ГБ из 10 ГБ, встреч N
```

Тариф Core — 10 ГБ. Служба убирает в корзину только встречи из своего журнала загрузок, после выгрузки текста.
Личные встречи она не трогает: освободите место в Krisp сами. Другой лимит —
`media-transcribe settings krisp_limit_bytes <байт>`. Корзину Krisp служба не очищает.

### Другое

- **Нет команды `media-transcribe`** — шаг 10, затем `uv tool update-shell` и новое окно терминала; без неё —
  `uv run media-transcribe …` из папки проекта.
- **YouTube просит войти** — задание ждёт; войдите в профиль Chrome из шага 6; очередь продолжится после `resume`.
- **Задание упало** — `media-transcribe show <номер>` покажет ошибку; `failed` служба повторит сама, `dead` —
  `media-transcribe retry <номер>`, если причина временная.
