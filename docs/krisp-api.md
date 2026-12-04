# Krisp: расшифровка через официальный Meeting API (13.10.2026)

> Перенесено из expert-corpus 04.12.2026 (шаг 2 `docs/architecture.md`). Код — `src/media_transcribe/adapters/krisp_api.py`,
> уборка и слова со страницы — `tools/krisp_trash.py`, `tools/krisp_words.py`. Команды `corpus krisp …` и
> журналы `data/state/krisp/` — по-прежнему expert-corpus: пакет пишет в те же журналы.
> Служба (шаг 6) зовёт тот же API из `adapters/krisp_steps.py`: свой журнал `krisp-imports.jsonl` в папке службы,
> слова — `krisp.tree` через мост, корзина — `krisp.trash` через мост (раздел «Krisp» `docs/architecture.md`).

Расшифровка — только через Krisp (решение пользователя). Тариф — Core, хранилище 10 ГБ: загруженное
удалять после выгрузки расшифровки, иначе место кончится.

## Что умеет официальный API (изучен целиком 13.10.2026)

Всего 7 методов (`https://meeting-api-docs.krisp.ai/llms.txt`), база `https://meeting-api.krisp.ai/v1`,
заголовок `Authorization: Bearer krsp_u_…` (ключ — `krsp_u_` + 96 шестнадцатеричных знаков).

| Метод | Право | Что делает |
|---|---|---|
| `GET /me` | read | чей ключ (id, email, team_id, workspace_id) — проверка ключа |
| `GET /meetings` | read | список: `limit` ≤ 100, `cursor`, `ownership`, `sort_by`, `order`, `q` (название, заметки, участники — НЕ текст речи), `from`/`to`, `tags` (ID меток), `fields` |
| `GET /meetings/{id}` | read | встреча; `fields=transcript` — фрагменты `{speaker, text, start, end}` в секундах и `speakers`; `fields=notes` — заметки и итоги |
| `GET /action-items` | read | задачи из встреч |
| `GET /tags` | read | метки (только чтение, назначить метку нельзя) |
| `POST /import` | write | `title`, `language` (`ru` или `auto`; служба шлёт `lang` задания — ISO 639-1 или `auto`, какие ещё коды Krisp берёт, не проверено), `size` ≤ 1 ГБ, `duration` (справочно) → `import_id`, `url` (S3 PUT), `expires_at` |
| `GET /import/{id}/status` | read | `uploading` → `processing` → `ready` (+`meeting_id`) или `failed` (+`error`) |

**Чего в API нет:** папок, назначения меток, удаления встреч, слов с таймкодами, вебхуков. Папка и
корзина — только в интерфейсе.

**Подводные камни (проверено на деле):**
- `ready` у импорта — встреча создана, но расшифровка ещё идёт: встреча отдаётся со статусом
  `ready` и пустыми `segments` (документация обещает 409 — на деле 200). Вебинар 2:18 загружен
  13.10.2026 в 19:49 UTC, текст появился в 21:01 — 72 мин; минутный тест и ручная загрузка через
  интерфейс в тот вечер стояли в той же очереди (внутренний статус расшифровки `pending`,
  обработчик baseten), так что дело в очереди Krisp, а не в длине. `corpus krisp` ждёт фрагменты.
- **Речь одного спикера — один фрагмент на всю запись** (вебинар: 21 448 слов, 0:00–2:18:13). Минут
  внутри API не даёт; время каждого слова есть только на странице встречи (`[data-speech-time]`).
- Отдельного «загрузка закончена» нет: сам PUT создаёт встречу и запускает расшифровку.
- Один импорт на пользователя за раз: параллельный старт — 400 `ACTION_IN_PROCESS` (повторяем).
- Не хватает места в хранилище — 403 на `POST /import`.
- Лимит 5 запросов/с (25 за 5 с) на аккаунт, общий для всех ключей; 429 — повтор с паузой.
- Cloudflare перед API отвечает «error code: 1010» на подпись Python-urllib — нужен свой `User-Agent`.
- Ключ видит все встречи аккаунта, сузить до папки нельзя. Ключ Write у нас работает и на чтение.

## Как работает `corpus krisp`

- **Ключ:** Krisp → Settings → Integrations → Developer Tools → API → **Create**: имя `expert-corpus`,
  право **Write**, срок 90 дней или без срока. Показывается один раз. Скопировать ТОЛЬКО ключ и сразу
  в Связку ключей: `security add-generic-password -U -s expert-corpus-krisp -a token -w "$(pbpaste)"`,
  затем очистить буфер `pbcopy < /dev/null` (13.10.2026 в первый раз в Связку попала инструкция из
  буфера — `corpus krisp` теперь проверяет, что ключ начинается на `krsp_`). Отозвать — там же, «Revoke».
- `corpus krisp me` — проверка ключа.
- `corpus krisp import <аудио> --title "corpus: <урок> (<дата>)" --language ru [--imports <журнал задания>]` —
  импорт, загрузка, ожидание встречи и расшифровки. Журналов два (themis-0010): журнал импорта
  `data/state/krisp/imports.jsonl` и, с `--imports`, журнал задания — только import → ready / failed;
  журнал действий `data/state/krisp/journal.jsonl` — transcribed, fetched, trashed (`fetch` пишет сюда
  и личные встречи).
- `python3 -I tools/krisp_words.py --imports <работа>/krisp-imports.jsonl <ID встречи> <words.json> [ожидаемо слов]` —
  слова со временем со страницы встречи, кусками по 5000. Запускает только посредник Метиды по заявке
  `browser.json` (docs/broker.md), не `corpus add`. Без журнала задания или для встречи не из него — код 3,
  страница не открывается. Слов на странице нет — код 2 (посредник кладёт `words_N.none`).
- `corpus krisp fetch <ID встречи> <…/transcript.md> --words <words.json>` — абзацы «Спикер | ММ:СС»:
  закрываются на конце предложения после ~30 с и принудительно через 60 с; спикер — по фрагменту API.
  Без `--words` — по фрагментам API (годится, только когда спикеров несколько). Затем `corpus catalog`,
  в каталоге — `source`, `url`, `note`.
- **Уборка:** `python3 tools/krisp_trash.py --imports <журнал импорта задания> [--keep] <ID встречи> …` —
  после сохранения расшифровки в корзину Krisp («⋯» → «Move to trash»), без «Delete forever». Только
  встречи, которые создал импорт этого задания, — `krisp.own_meetings(<журнал задания>)`: событие `ready`
  с названием загрузки на `corpus:` (журнал действий уборка не читает; импорт без `--title "corpus: …"`
  назван по файлу — такую встречу уборка не тронет). Без `--imports` ничего не удаляет (код 2);
  `--keep` — только проверка, браузер не открывается; `corpus add --keep-krisp` — встречи не убирать, журнал задания остаётся в папке работы (и после Диска). Событие `trashed` — в журнал действий. Запускает
  посредник (metis-0034) или владелец; `corpus add` передаёт журнал своего задания сам. Пока расшифровка в очереди, Krisp держит кнопку неактивной — скрипт пропускает встречу.
  Корзину целиком не очищать.
- **Папка `expert-corpus` в Krisp** (создана 13.10.2026, личная) — для глаз: видно, что наше. API
  папок не знает; положить встречу — страница встречи → «Add to folder» → `expert-corpus`.
- **Фоновая вкладка Comet.** Окно на экран не выводим: как Playwright, включаем на рабочей вкладке
  `Emulation.setFocusEmulationEnabled({enabled:true})` — страница считает себя видимой и в фокусе,
  отрисовывает текст и принимает нажатия; жмём настоящими `Input.dispatchMouseEvent`. Без эмуляции
  скрытая вкладка слова не отрисовывает, а `element.click()` по пунктам меню не срабатывает.
- MCP Krisp (интеграция с Claude) только читает встречи — для загрузки не годится.

## Почему не через интерфейс в браузере (опыт 13.10.2026)

Окно «New → Upload file» перед загрузкой считает длительность файла через видеоэлемент, а браузер
не грузит медиа на скрытой вкладке (окно Comet закрыто другим окном) — загрузка не стартует.
Перехват авторизации веб-клиента запрещён защитой Claude Code. Официальный API этих проблем не имеет.

## Справочно: другие пути

### Официальное (MCP, webhook)

- **MCP** `https://mcp.krisp.ai/mcp` (тарифы Core и Advanced): только чтение — поиск встреч,
  документ встречи (расшифровка, итоги). Загрузки и удаления нет.
- Webhook API — выгрузка встреч на свой сервер; для нас не нужен.

### Внутренний API веб-клиента (`https://api.krisp.ai/v2`, сессия app.krisp.ai)

Krisp его не описывает и может поменять в любой момент. Найден в коде app.krisp.ai
(`assets/index-*.js`, `useMeetingActions-*.js`, `index-RNRD7pFn.js`); сам код в репозиторий не кладём.

| Что | Адрес |
|---|---|
| список встреч | `POST /meetings/list` |
| детали встречи | `GET /meetings/{id}/details` |
| речь по словам (таймкоды) | `GET /meetings/{id}/speech-data/{…}` |
| уверенность слов | `GET /meetings/{id}/transcript/word-confidence` |
| удалить в корзину | `DELETE /meetings/{id}` |
| удалить навсегда | `/meetings/{id}/forever` — НЕ вызывать: только корзина, Krisp очищает её сам через 30 дней |
| корзина | `/meetings/list?src=trash`, `/meetings/trash/summary`; `/meetings/trash/empty` — НЕ вызывать |
| словарь терминов | `/vocabulary` — занести «Куклин», «ЕФРСБ», «Т-Банкрот», «ПЗЗ», «ВРИ» и т. п. |
| статус записи | `/recordings/{id}/status` |

#### Разведка страницы встречи 29.11.2026 (демон Comet, своя вкладка)

- Страница: `/m/<slug>--<id>?active_tab=transcript`. `GET /meetings/{id}` и `?fields=transcript` — 403,
  `/details` и `/word-confidence` — 404: старые адреса из таблицы выше сайт больше не вызывает.
- **Всё содержимое встречи — один запрос `GET /v2/block/{id}/tree`** (200, ~40 КБ на 5 мин). Дерево блоков:
  `meeting` → `meeting_note` (`action_items`, `key_points`, `paragraph`), `agenda`, `transcripts` →
  `transcript`, `recordings` → `recording` (аудио mp3, экран webm, видео mp4; `url` на `files.krisp.ai`).
- **Время слов — в блоке `transcript`**: `content.speech_data[i].speech` = `{start, end, text, confidence[],
  wordStartTime[]}` (по одному числу на слово, секунды), `speakerIndex`; рядом `language`,
  `processor: krisp_stt`, `status`, `correction_status`. Ресурс `speakers_map` у `meeting` — имена спикеров.
  Отдельного запроса speech-data, websocket и ленивой подгрузки при прокрутке нет.
- В корзине: `content.deleted_at`, `hard_delete_at` (через 30 дней).
- React: `E6 {data, speechRanges}` → `H3` → `zT {speech, speakers, meeting}` (строка спикера) → `kT {textChunks}`
  → `span[data-speech-time]`. Кэш клиента — IndexedDB `krisp-database` / `entity-scoped`, ключи
  `swr-cache::v2::<user>::<team>::doc::meeting_<id>`; слова там не лежат.
- Правки текста — `PUT /meetings/{id}/speech-data/{n}`, `PUT /meetings/{id}/transcript/replacement`,
  `PUT /transcript/{id}/regenerate {language}` (перерасшифровка). Нам не нужны, кроме, возможно, regenerate.
- Вывод для моста: чтение слов — одна операция `krisp.tree` (GET block tree, из ответа отдавать только
  `transcript.speech_data` и `speakers_map`); DOM страницы не нужен.

Адрес загрузки файла литералом в коде не найден. Загрузка — через кнопку импорта в интерфейсе:
файл подставляется в поле выбора файла командой CDP `DOM.setFileInputFiles` (демон Comet), без
самодельного HTTPS-сервера `krisp-serve.py` (удалён 15.10.2026: отдавал файлы любой странице).

### Правила

- В аккаунте есть личные встречи. Удалять только встречи из своего журнала загрузок (ID, имя
  файла, размер, время), и только после того, как расшифровка сохранена и проверена (слов на
  минуту, совпадение длительности). Корзину целиком не очищать никогда.
- Любой неожиданный ответ — остановка с ошибкой, без молчаливого пропуска: API может поменяться.
- Время — из фрагментов официального API (`corpus krisp fetch`), а не из экспорта: экспорт склеивает
  речь спикера в блок на всю запись (так получилось у 46 из 54 расшифровок Krisp в корпусе).
- Демон Comet общий для всех сессий: `/close` не вызывать, большие ответы `/eval` читать кусками
  до 400 КБ.
