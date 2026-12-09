# MediaTranscribeBar — приложение строки меню

SwiftPM-пакет без `.xcodeproj` (swift-tools-version 6.2, режим Swift 6, `defaultIsolation(MainActor)`).
Своей логики очереди нет: приложение говорит со службой по unix-сокету
(`~/Library/Application Support/media-transcribe/mt.sock`, корень переопределяет `MT_HOME`) по
`docs/reference/protocol.md`.

- `Sources/MediaTranscribeKit` — модели протокола, клиент сокета (`NWConnection(.unix)`, NDJSON, переподключение
  с нарастающей паузой), `AppModel` (`@Observable`) и чистые функции (иконка по очереди, пауза по энергии, тексты).
- `Sources/MediaTranscribeBar` — интерфейс: `MenuBarExtra` (`.window`), своё окно настроек, уведомления Mac.
- `Tests` — Swift Testing; клиент и модель проверяются против поддельной службы на настоящем сокете.

Проверка: `swift format lint --strict -r Sources Tests && swift build && swift test` (или `make swift` из корня).
Сборка приложения: `scripts/bundle.sh` → `build/MediaTranscribeBar.app` (ad-hoc подпись, `LSUIElement`, без
песочницы). Уведомления работают только из этого `.app`: у голого бинарника нет идентификатора пакета.

Место в Krisp (`krisp_space`) окно спрашивает при открытии, не чаще раза в 5 минут (после сбоя — раз в 30 секунд), и после каждой пробы.

Службу ставит `media-transcribe install`; без неё окно пишет «Служба не запущена».

## Значок, автозапуск, запуск вручную

- **Значок приложения** рисует `scripts/make-icon.swift` (AppKit, без зависимостей, около 3 с): скруглённый квадрат
  по сетке Apple, градиент, мотив «звуковая волна → строки текста». `bundle.sh` собирает из него iconset →
  `iconutil` → `Contents/Resources/AppIcon.icns` (`CFBundleIconFile` = `AppIcon`). Бинарников в git нет.
- **Значок строки меню** — шаблонное изображение 18 pt, нарисованное в коде (`MenuBarGlyph.swift`), тот же мотив.
  Состояние — пометка в правом нижнем углу: пусто — очередь пуста, колечко — идёт работа, две чёрточки — пауза,
  круг с «!» — нужна помощь. Чужих символов (треугольник «⚠») нет.
- **В Dock приложения нет никогда**: `LSUIElement`, `setActivationPolicy` не вызывается (окно настроек тоже).
- **Автозапуск** — агент `Contents/Library/LaunchAgents/com.latark.media-transcribe.bar.plist`, который регистрирует
  само приложение через `SMAppService.agent(plistName:)`: при первом запуске, пока вы не выключили переключатель
  «Открывать при входе в систему» в настройках (флаг `loginItemDisabled`). `RunAtLoad` — запуск при входе;
  `KeepAlive {SuccessfulExit: false}` — после сбоя (kill, падение) launchd поднимает приложение заново, после
  «Выйти» (код 0) — нет, до следующего входа в систему. Статус «требуется одобрение» → в настройках строка с кнопкой
  «Открыть Настройки» (Основные → Объекты входа).
- **Один экземпляр**: второй запущенный процесс (вручную и от агента) тихо выходит с кодом 0. Повторный `open`
  возвращает значок строки меню, если его скрыли (`applicationShouldHandleReopen`).
- **Запуск вручную**: `ditto build/MediaTranscribeBar.app ~/Applications/MediaTranscribeBar.app`, затем Spotlight
  («Media Transcribe») или `open ~/Applications/MediaTranscribeBar.app`. Агент указывает на тот экземпляр, который
  его зарегистрировал, поэтому держите приложение в `~/Applications`.
- Логика выбора действия по статусу `SMAppService` — чистые функции в `MediaTranscribeKit/LoginItem.swift`.

## Вход в YouTube, место в Krisp, папка результатов

- Вход в YouTube приложение не проверяет: строка «YouTube: вход не проверяется», без кнопки и без выбора профиля. Службе папка Chrome закрыта (macOS блокирует чтение), проверка придёт через расширение моста.
- «Место в Krisp» спрашивается с тайм-аутом 60 с (мост к Krisp отвечает до 10 с и дольше); после сбоя — повтор через минуту. Причина сбоя пишется в журнал `os_log` (subsystem `com.latark.media-transcribe.bar`, категория `krisp-space`).
- «Все расшифровки» в меню открывает папку результатов (`queue.out_dir`, по умолчанию `~/Documents/media-transcribe`).
- Слово «очередь» в интерфейсе не используется: «Расшифровка на паузе», «Продолжить», «Ждёт расшифровки».
