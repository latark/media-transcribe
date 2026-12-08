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
