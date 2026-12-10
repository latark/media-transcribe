# media-transcribe — правила для агентов (Claude Code, Codex)

Устройство и порядок работ — `docs/architecture.md`; протокол сокета — `docs/reference/protocol.md`;
решения — `docs/adr/`. Для людей и агентов-пользователей: установка и «если что-то не так» — `docs/install.md`,
как пользоваться и коды выхода — `docs/usage.md`, справка по командам — `docs/reference/cli.md` (создаётся из
кода: `make docs`), предложения по доработке — `docs/improvements.md`. Направление Пантеона — metis-pantheon (потребитель — expert-corpus, themis-sources).

- **Репозиторий публичный.** Не класть: ключи, cookies, тексты курсов, ответы Krisp с реальными встречами,
  почту и имена из личных встреч. Тесты и примеры — только синтетика. Увиденное в публичной истории не стирается.
- **Krisp:** в аккаунте личные встречи владельца. Удалять (в корзину) только встречи из своего журнала загрузок;
  `/forever` и `/trash/empty` — никогда. Ключ — Связка ключей, служба `expert-corpus-krisp`, на экран не выводить.
- **Браузер:** только мост (`~/projects/other/browser-bridge`, операции `krisp.tree`, `krisp.trash`). CDP-демон в
  `src/` не вызывать, кроме `adapters/sites.py` (ручной запасной путь скачивания).
- **Слои:** `core` без ввода-вывода; границы проверяет `lint-imports`.
- **Поведение для expert-corpus** (`media_transcribe.lib`) меняется только вместе с тестами expert-corpus и
  проверкой `corpus verify-file` (см. AGENTS.md expert-corpus).
- Проверка работы: `uv run media-transcribe status` (код 0 — служба жива, 3 — нет), журнал —
  `~/Library/Logs/media-transcribe/service.log`; при правке команд или ключей — `make docs`, иначе `tests/test_docs.py`
  покажет расхождение с `docs/reference/cli.md`. Службу, plist, сертификат и приложение владельца не трогать.
- Перед сдачей — `make check`. Ради линтера код не переписываем без причины; строгие проверки — с первого коммита.
- Пишем по-русски: документация, комментарии, сообщения коммитов. Без пометок об авторстве Claude.
