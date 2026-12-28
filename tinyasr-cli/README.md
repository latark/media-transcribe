# tinyasr-cli

Отдельный процесс расшифровки моделью [TinyASR](https://huggingface.co/TelegramMessenger/TinyASR) для
media-transcribe: wav 16 кГц → слова со временем в JSON. Аргументы и формат — в шапке `src/main.rs`.

## Почему эта папка под GPL-3.0

Бинарь собирается вместе с библиотекой [dkaraush/tinyasr](https://github.com/dkaraush/tinyasr), а она под
GPL-3.0-or-later. Значит, и `tinyasr-cli` целиком распространяется под GPL-3.0-or-later (`LICENSE` в этой папке).

Остальной media-transcribe библиотеку не подключает: служба запускает этот бинарь отдельным процессом и читает
файл с результатом. Весов модели в репозитории нет: `media-transcribe setup` скачивает их с Hugging Face.

## Копия библиотеки

`tinyasr/` — `Cargo.toml`, `LICENSE` и `src/` библиотеки без изменений, коммит записан в `tinyasr/COMMIT`
(тегов и релизов у неё нет, замер 28.12.2026). Не git-зависимость: в репозитории библиотеки лежат модели с
историей, около 2 ГБ, и Cargo качал бы их при каждой сборке. `media-transcribe doctor --updates` сообщает, что в
репозитории библиотеки есть коммиты новее.

## Откуда берётся бинарь

- `media-transcribe setup` скачивает его из GitHub Release `tinyasr-cli-v<версия>` и сверяет sha256. Релиз
  собирает GitHub Actions (`.github/workflows/tinyasr-cli.yml`); рядом с бинарём лежат `LICENSE` и архив
  исходников со всеми зависимостями (`cargo vendor`).
- `media-transcribe setup --build-tinyasr` собирает его из этой папки на своём Mac (нужен Rust, `rustup`).

## Выпуск новой версии

1. Поднять `version` в `Cargo.toml`, выполнить `cargo update -p tinyasr-cli`. Обновление библиотеки — заменить
   `tinyasr/` файлами нового коммита, записать его в `tinyasr/COMMIT` и в `adapters/updates.py`, заново замерить.
2. Влить в `main`, поставить тег `tinyasr-cli-v<версия>` — workflow выложит релиз.
3. Вписать версию и sha256 из релиза в `src/media_transcribe/core/local_asr.py` (`TINYASR_CLI`).

## Проверки

    cargo test --locked
