# media-transcribe

Ссылка на видео или звук, либо файл на Mac → расшифровка со временем каждого слова и кадры (слайды, экран).
Работает в фоне: служба с очередью под launchd, команда `media-transcribe`, приложение в строке меню.
Готовые субтитры площадки берутся сразу; речь без них расшифровывается на Mac локальной моделью (Parakeet v3;
при нехватке памяти — TinyASR, резерв — GigaAM v4), Krisp — необязательная разгрузка
([ADR 0009](docs/adr/0009-local-engine-default.md)). Имена, названия и английские слова из названия, описания,
слайдов и своего списка исправляются после расшифровки любым движком ([docs/usage.md](docs/usage.md)).

## Требования

- Mac с macOS 15 или новее, Apple Silicon (на Intel не проверялось);
- Homebrew: `ffmpeg`, `deno`; [uv](https://docs.astral.sh/uv/) (он сам ставит Python 3.14);
- для расшифровки на Mac: ~3,4 ГБ на диске (Parakeet, GigaAM v4 и TinyASR, веса — в общем кэше Hugging Face; Multilingual для других языков — ещё 3,1 ГБ, по желанию) и один раз сеть
  (`media-transcribe setup`);
- по желанию: ключ Krisp Meeting API в Связке ключей;
- по желанию: Chrome с расширением «Мост» (проект browser-bridge, отдельный репозиторий) — для слов со временем и
  уборки в Krisp; профиль Chrome со входом в YouTube — для роликов, где нужен вход;
- Xcode Command Line Tools (Swift) — только для приложения в строке меню.

Подробности и проверка каждого шага — [docs/install.md](docs/install.md).

## Быстрая установка

```bash
git clone https://github.com/latark/media-transcribe && cd media-transcribe
make bootstrap                      # программы из Brewfile, uv sync, служба, приложение, команда, навык, проверка
```

Без приложения в строке меню (нет Xcode Command Line Tools) — `make bootstrap ARGS=--no-app`. Каждый шаг можно
повторять: сделанное пропускается, а в конце видно, что осталось. По шагам, вручную:

```bash
brew bundle --file Brewfile         # или: brew install ffmpeg deno
uv sync
uv run media-transcribe install     # служба: LaunchAgent, стартует при входе в систему
uv run media-transcribe setup       # расшифровка на Mac: окружение и модели (один раз, нужна сеть)
uv run media-transcribe status      # ожидается: «очередь: работает; выполняется 0, ждёт 0»
```

Ключ Krisp и мост (по желанию) — [шаги 4–5 установки](docs/install.md#4-ключ-krisp). Приложение в строке меню, команда для
агентов и навык — [шаги 8, 10, 11](docs/install.md#8-сертификат-подписи-и-приложение-в-строке-меню).

## Первый запуск

```bash
uv run media-transcribe krisp probe --create        # с Krisp, один раз: проверка Krisp и моста на тестовой встрече
uv run media-transcribe add "https://www.youtube.com/watch?v=<id>" --wait
```

В конце команда печатает путь к папке результата (`~/Documents/media-transcribe/<дата>_<название>/`):
`transcript.md` — текст со временем и спикерами, `words.json` — слова, `slides/` — кадры.
Обычно ждать не нужно: без `--wait` задание ставится в очередь, ход виден в приложении и в `media-transcribe status`.

## Для программ

Другие программы (агенты, expert-corpus, свои скрипты) зовут команду с `--json`: в stdout ровно один объект,
коды выхода постоянные ([usage.md](docs/usage.md#для-агентов)).

```bash
media-transcribe add <ссылка|файл> --wait --json     # {"ok", "status", "job", "out_dir", "schema", "contract"}
media-transcribe show <номер|ссылка|файл> --json     # result.transcript, result.words, result.engine, …
media-transcribe add <ссылка> --engine local --json  # движок только для этого задания
```

`contract` — версия формы ответов (сейчас `1.10`): поля только добавляются, вторая цифра растёт. `result.engine` —
чем получен текст (`subtitles`, `parakeet`, `tinyasr`, `gigaam`, `krisp`), `result.engine_fallback` — почему на Mac, а не в
Krisp, `result.model_fallback` — какая модель заменена посреди задания и почему. Модель на Mac по
умолчанию выбирается по свободной памяти (`local_model auto`). Через сокет службы — [протокол](docs/reference/protocol.md). Krisp программе не нужен.

Расшифровка TinyASR идёт через отдельную программу [`tinyasr-cli/`](tinyasr-cli/README.md) под GPL-3.0: служба
запускает её как процесс и не линкует.

## Дальше

- [docs/usage.md](docs/usage.md) — как пользоваться: ссылки и файлы, язык, кадры, дубли, спикеры, пауза, агенты,
  коды выхода;
- Обновление — `media-transcribe update` (или кнопка в приложении);
- [docs/install.md](docs/install.md) — установка, обновление, удаление (`uninstall --dry-run`, `--purge`), «если что-то не так»;
- [docs/reference/cli.md](docs/reference/cli.md) — справка по всем командам (создаётся из кода);
- [docs/improvements.md](docs/improvements.md) — что можно улучшить;
- [docs/architecture.md](docs/architecture.md) — устройство; [docs/reference/protocol.md](docs/reference/protocol.md) —
  протокол службы; [docs/adr/](docs/adr/) — решения; [AGENTS.md](AGENTS.md) — правила для агентов.

Проверка перед правкой кода: `make check`.
