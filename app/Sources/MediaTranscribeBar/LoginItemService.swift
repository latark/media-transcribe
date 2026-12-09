import AppKit
import MediaTranscribeKit
import OSLog
import ServiceManagement

/// Автозапуск через агент из Contents/Library/LaunchAgents (его кладёт scripts/bundle.sh).
/// KeepAlive/SuccessfulExit=false в plist: после сбоя launchd поднимает приложение, после «Выйти» — нет.
enum LoginItemService {
  static let plistName = "com.latark.media-transcribe.bar.plist"
  private static let log = Logger(
    subsystem: "com.latark.media-transcribe.bar", category: "login-item")

  private static var service: SMAppService { SMAppService.agent(plistName: plistName) }

  static var status: LoginItemStatus {
    switch service.status {
    case .notRegistered: .notRegistered
    case .enabled: .enabled
    case .requiresApproval: .requiresApproval
    case .notFound: .notFound
    @unknown default: .notFound
    }
  }

  /// Первый запуск: регистрируем, если пользователь сам не выключал автозапуск.
  static func registerIfNeeded() {
    let disabled = UserDefaults.standard.bool(forKey: SettingsKey.loginItemDisabled)
    log.info(
      "автозапуск: статус при запуске \(String(describing: status), privacy: .public), выключен пользователем: \(disabled)"
    )
    guard loginItemAction(status: status, userDisabled: disabled) == .register else { return }
    do {
      try service.register()
      log.info(
        "автозапуск: зарегистрирован, статус \(String(describing: status), privacy: .public)")
    } catch {
      log.error("автозапуск: не зарегистрирован: \(error.localizedDescription, privacy: .public)")
    }
  }

  /// Переключатель в настройках. Ошибку возвращаем текстом для строки под переключателем.
  static func set(enabled: Bool) -> String? {
    UserDefaults.standard.set(!enabled, forKey: SettingsKey.loginItemDisabled)
    do {
      if enabled {
        try service.register()
      } else {
        try service.unregister()
      }
      return nil
    } catch {
      return error.localizedDescription
    }
  }

  static func openSystemSettings() {
    SMAppService.openSystemSettingsLoginItems()
  }
}

/// Делегат приложения: единственный экземпляр, возврат иконки при повторном запуске, автозапуск,
/// значок и окно меню (`MenuBarController`).
final class AppDelegate: NSObject, NSApplicationDelegate {
  /// Модель и уведомления — общие для сцен (настройки, спикеры) и окна меню.
  lazy var env = AppEnvironment()
  private var menuBar: MenuBarController?

  func applicationWillFinishLaunching(_ notification: Notification) {
    // Только из собранного .app: у `swift run` идентификатора пакета нет.
    guard let id = Bundle.main.bundleIdentifier, Bundle.main.bundlePath.hasSuffix(".app") else {
      return
    }
    let own = ProcessInfo.processInfo.processIdentifier
    let others = NSRunningApplication.runningApplications(withBundleIdentifier: id)
      .map(\.processIdentifier)
    // Второй экземпляр (ручной запуск и агент одновременно) тихо выходит с кодом 0:
    // KeepAlive/SuccessfulExit=false его не перезапустит.
    if shouldYieldToRunningInstance(ownPID: own, otherPIDs: others) { exit(0) }
  }

  func applicationDidFinishLaunching(_ notification: Notification) {
    LoginItemService.registerIfNeeded()
    menuBar = MenuBarController(model: env.model)
  }

  /// Повторный `open` / клик в Finder или Spotlight: если иконку скрыли, возвращаем её.
  func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool
  {
    UserDefaults.standard.set(true, forKey: SettingsKey.showIcon)
    return true
  }

  /// Иконку скрыли или закрыли окно настроек — приложение остаётся работать (уведомления, автопауза).
  /// Иначе выход с кодом 0, и KeepAlive агента его уже не вернёт.
  func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
}
