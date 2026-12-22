import AppKit
import Foundation
import MediaTranscribeKit
import UserNotifications

/// Ключи настроек (UserDefaults).
enum SettingsKey {
  static let notificationsEnabled = "notificationsEnabled"
  static let showIcon = "showIcon"
  /// Пользователь выключил автозапуск: при запуске агента заново не регистрируем.
  static let loginItemDisabled = "loginItemDisabled"
}

/// Уведомления Mac. Работают только из .app с идентификатором пакета (ADR 0005).
final class NotificationService: NSObject, UNUserNotificationCenterDelegate {
  static var isAvailable: Bool {
    Bundle.main.bundleIdentifier != nil && Bundle.main.bundlePath.hasSuffix(".app")
  }

  override init() {
    super.init()
    if Self.isAvailable { UNUserNotificationCenter.current().delegate = self }
  }

  /// Текущее разрешение системы.
  func authorization() async -> NotificationAuthorization {
    guard Self.isAvailable else { return .denied }
    switch await UNUserNotificationCenter.current().notificationSettings().authorizationStatus {
    case .notDetermined: return .notDetermined
    case .authorized, .provisional, .ephemeral: return .authorized
    default: return .denied
    }
  }

  /// При первом запуске: уведомления включены по умолчанию, значит разрешение спрашиваем сразу.
  func requestAuthorizationOnFirstLaunch() async {
    let enabled = notificationsEnabled(
      stored: UserDefaults.standard.object(forKey: SettingsKey.notificationsEnabled) as? Bool)
    if shouldRequestNotificationAuthorization(enabled: enabled, status: await authorization()) {
      _ = await requestAuthorization()
    }
  }

  func requestAuthorization() async -> Bool {
    guard Self.isAvailable else { return false }
    let granted = try? await UNUserNotificationCenter.current().requestAuthorization(
      options: [.alert])
    return granted ?? false
  }

  func post(_ content: NotificationContent) async {
    guard Self.isAvailable,
      notificationsEnabled(
        stored: UserDefaults.standard.object(forKey: SettingsKey.notificationsEnabled) as? Bool)
    else { return }
    let center = UNUserNotificationCenter.current()
    let settings = await center.notificationSettings()
    guard settings.authorizationStatus == .authorized else { return }
    let c = UNMutableNotificationContent()
    c.title = content.title
    c.body = content.body
    if let path = content.openPath { c.userInfo = [Self.openPathKey: path] }
    c.interruptionLevel = content.level == .passive ? .passive : .active
    let request = UNNotificationRequest(identifier: content.identifier, content: c, trigger: nil)
    try? await center.add(request)
  }

  private nonisolated static let openPathKey = "openPath"

  /// Нажатие на уведомление «готово» открывает папку результата.
  nonisolated func userNotificationCenter(
    _ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse
  ) async {
    guard response.actionIdentifier == UNNotificationDefaultActionIdentifier,
      let path = response.notification.request.content.userInfo[Self.openPathKey] as? String
    else { return }
    await MainActor.run { _ = NSWorkspace.shared.open(URL(fileURLWithPath: path)) }
  }

  // Приложение-аксессуар всегда «на переднем плане»: без этого баннер не покажется.
  nonisolated func userNotificationCenter(
    _ center: UNUserNotificationCenter, willPresent notification: UNNotification
  ) async -> UNNotificationPresentationOptions {
    [.banner, .list]
  }
}

/// Следит за энергией и температурой и говорит модели, какая пауза нужна.
final class EnergyMonitor {
  private var tokens: [any NSObjectProtocol] = []
  private let onChange: (PauseReason?) -> Void

  init(onChange: @escaping (PauseReason?) -> Void) {
    self.onChange = onChange
    let center = NotificationCenter.default
    let names: [Notification.Name] = [
      .NSProcessInfoPowerStateDidChange, ProcessInfo.thermalStateDidChangeNotification,
    ]
    for name in names {
      tokens.append(
        center.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in
          MainActor.assumeIsolated { self?.evaluate() }
        })
    }
  }

  func evaluate() {
    let info = ProcessInfo.processInfo
    let thermal: ThermalLevel =
      switch info.thermalState {
      case .nominal: .nominal
      case .fair: .fair
      case .serious: .serious
      case .critical: .critical
      @unknown default: .critical
      }
    onChange(desiredEnergyPause(lowPower: info.isLowPowerModeEnabled, thermal: thermal))
  }
}

/// Всё, что живёт столько же, сколько приложение.
final class AppEnvironment {
  static let shared = AppEnvironment()

  let model: AppModel
  let notifications = NotificationService()
  private var energy: EnergyMonitor?
  private var wakeObserver: (any NSObjectProtocol)?

  private init() {
    let client = ServiceClient(socketPath: MTPaths.socket())
    model = AppModel(client: client)
    model.onAlert = { [notifications, weak model] alert in
      let title = alert.job.flatMap { id in model?.jobs.first { $0.id == id }?.title }
      Task { await notifications.post(notificationContent(for: alert, jobTitle: title)) }
    }
    model.onJobsDone = { [notifications] jobs in
      guard let content = doneSummary(jobs) else { return }
      Task { await notifications.post(content) }
    }
    model.copier = { text in
      NSPasteboard.general.clearContents()
      NSPasteboard.general.setString(text, forType: .string)
    }
    model.opener = { path, target in
      let url = URL(fileURLWithPath: path)
      switch target {
      case .transcript: NSWorkspace.shared.open(url)
      case .folder: NSWorkspace.shared.activateFileViewerSelecting([url])
      case .results: NSWorkspace.shared.open(url)
      }
    }
    // После сна сокет мог оборваться, а следующая попытка — через десятки секунд: пробуем сразу.
    wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
      forName: NSWorkspace.didWakeNotification, object: nil, queue: .main
    ) { [model] _ in
      MainActor.assumeIsolated { model.reconnectNow() }
    }
    energy = EnergyMonitor { [model] reason in model.setEnergy(desired: reason) }
    model.start()
    energy?.evaluate()
    Task { [notifications] in await notifications.requestAuthorizationOnFirstLaunch() }
  }
}
