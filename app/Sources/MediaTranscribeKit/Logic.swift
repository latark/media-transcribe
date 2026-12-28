import Foundation

// Чистые функции приложения: решения без ввода-вывода, чтобы тестировать без ProcessInfo и сокета.

// MARK: - Пути

public nonisolated enum MTPaths {
  /// Корень данных: `MT_HOME` или `~/Library/Application Support/media-transcribe`.
  public static func root(environment: [String: String], home: String) -> String {
    if let override = environment["MT_HOME"], !override.isEmpty { return override }
    return home + "/Library/Application Support/media-transcribe"
  }

  public static func socket(environment: [String: String], home: String) -> String {
    root(environment: environment, home: home) + "/mt.sock"
  }

  public static func socket() -> String {
    socket(
      environment: ProcessInfo.processInfo.environment,
      home: FileManager.default.homeDirectoryForCurrentUser.path)
  }
}

// MARK: - Энергия

public nonisolated enum PauseReason: String, Codable, Sendable, Equatable {
  case user, power, thermal
}

/// Зеркало `ProcessInfo.ThermalState`, чтобы решение не зависело от системы.
public nonisolated enum ThermalLevel: Int, Sendable, Comparable {
  case nominal, fair, serious, critical

  public static func < (a: ThermalLevel, b: ThermalLevel) -> Bool { a.rawValue < b.rawValue }
}

public nonisolated enum EnergyAction: Sendable, Equatable {
  case pause(PauseReason)
  case resume(PauseReason)
}

/// Какую причину паузы нужно держать сейчас. Перегрев важнее режима энергосбережения.
public nonisolated func desiredEnergyPause(lowPower: Bool, thermal: ThermalLevel) -> PauseReason? {
  if thermal >= .serious { return .thermal }
  if lowPower { return .power }
  return nil
}

/// Что отправить службе, чтобы из `applied` (что уже поставили мы) прийти в `desired`.
public nonisolated func energyActions(applied: PauseReason?, desired: PauseReason?)
  -> [EnergyAction]
{
  if applied == desired { return [] }
  var actions: [EnergyAction] = []
  if let applied { actions.append(.resume(applied)) }
  if let desired { actions.append(.pause(desired)) }
  return actions
}

/// Решение об энергопаузе с учётом ручного «Продолжить»: энергосбережение не ставит паузу снова, пока
/// энергосостояние не сменится; перегрев (`thermal`) ставит паузу всегда.
public nonisolated struct EnergyPolicy: Sendable, Equatable {
  /// Какую паузу просит система сейчас (`desiredEnergyPause`).
  public private(set) var desired: PauseReason?
  /// Пауза, поверх которой человек нажал «Продолжить»: с той же причиной её не ставим.
  public private(set) var overridden: PauseReason?

  public init() {}

  /// Что нужно держать службе: `nil` — ничего (нет причины или человек её отклонил).
  public var effective: PauseReason? {
    guard let desired else { return nil }
    if desired == .thermal { return desired }
    return desired == overridden ? nil : desired
  }

  /// Система сообщила состояние. Сменилось — ручное решение больше не действует.
  public mutating func setDesired(_ reason: PauseReason?) {
    if reason != desired { overridden = nil }
    desired = reason
  }

  /// Человек нажал «Продолжить»: сегодняшнюю энергопаузу не возвращаем. Перегрев это не отменяет.
  public mutating func manualResume() {
    overridden = desired == .power ? desired : nil
  }
}

// MARK: - Иконка

/// Пометка состояния на шаблонном значке строки меню (рисует приложение).
public nonisolated enum IconBadge: Sendable, Hashable, CaseIterable {
  case none, ring, pause, alert
}

public nonisolated enum IconState: String, Sendable, Equatable, CaseIterable {
  case idle, working, paused, needsHelp

  /// Значок всегда свой (волна → строки, как у иконки приложения); состояние — пометка в углу.
  public var badge: IconBadge {
    switch self {
    case .idle: .none
    case .working: .ring
    case .paused: .pause
    case .needsHelp: .alert
    }
  }

  public var accessibilityLabel: String {
    switch self {
    case .idle: "Media Transcribe: заданий нет"
    case .working: "Media Transcribe: идёт работа"
    case .paused: "Media Transcribe: расшифровка на паузе"
    case .needsHelp: "Media Transcribe: нужно внимание, откройте меню"
    }
  }
}

/// Причины паузы, которые ставит не человек и не энергия, а служба при системной ошибке.
public nonisolated func isSystemPauseReason(_ reason: String) -> Bool {
  PauseReason(rawValue: reason) == nil
}

public nonisolated func iconState(connected: Bool, queue: Queue?, jobs: [Job]) -> IconState {
  guard connected, let queue else { return .needsHelp }
  if queue.pauseReasons.contains(where: isSystemPauseReason) || !queue.krisp.ok
    || jobs.contains(where: { $0.state == JobState.dead })
  {
    return .needsHelp
  }
  if queue.paused { return .paused }
  if queue.running > 0 || queue.queued > 0 { return .working }
  return .idle
}

// MARK: - Тексты

/// Русское множественное число: 1 задание, 2 задания, 5 заданий.
public nonisolated func plural(_ n: Int, _ one: String, _ few: String, _ many: String) -> String {
  let m100 = n % 100
  let m10 = n % 10
  if m100 >= 11 && m100 <= 14 { return many }
  if m10 == 1 { return one }
  if m10 >= 2 && m10 <= 4 { return few }
  return many
}

// MARK: - Место в Krisp

/// Размер в десятичных гигабайтах, как в Krisp и CLI: «5,2», «10»; меньше гигабайта — в мегабайтах.
nonisolated func krispSize(_ bytes: Int64) -> String {
  let style = FloatingPointFormatStyle<Double>.number
    .locale(Locale(identifier: "ru_RU")).precision(.fractionLength(0...1))
  if bytes < 1_000_000_000 {
    return
      "\((Double(bytes) / 1e6).formatted(.number.locale(Locale(identifier: "ru_RU")).precision(.fractionLength(0)))) МБ"
  }
  return (Double(bytes) / 1e9).formatted(style) + " ГБ"
}

/// Пора ли снова спрашивать место у службы: она отдаёт кэш и сама обновляет его раз в 2 часа,
/// поэтому приложению хватает раза в 5 минут. После сбоя — при следующем открытии, но не чаще раза в минуту
/// (окно и «приложение стало активным» приходят одновременно).
public nonisolated func krispSpaceRefreshDue(
  last: Date?, failed: Bool, now: Date, interval: TimeInterval = 300
) -> Bool {
  guard let last else { return true }
  return now.timeIntervalSince(last) >= (failed ? min(interval, 60) : interval)
}

/// Сбой, после которого место не спрашиваем снова: служба не умеет `krisp_space` или у неё нет моста.
public nonisolated func krispSpaceFailureIsFinal(code: String) -> Bool {
  code == "UNSUPPORTED" || code == "NO_BRIDGE"
}

/// «Проверить сейчас» для Krisp: проба занимает мост, поэтому не чаще раза в 5 минут.
public nonisolated let krispProbeInterval: TimeInterval = 5 * 60

public nonisolated func krispProbeAllowed(
  last: Date?, now: Date, interval: TimeInterval = krispProbeInterval
) -> Bool {
  guard let last else { return true }
  return now.timeIntervalSince(last) >= interval
}

// MARK: - Буфер обмена и время

/// Ссылка из буфера обмена, которую можно подставить в поле: одна строка с http(s).
public nonisolated func linkFromClipboard(_ text: String?) -> String? {
  guard let trimmed = text?.trimmingCharacters(in: .whitespacesAndNewlines),
    !trimmed.isEmpty, !trimmed.contains(where: \.isNewline), !trimmed.contains(" "),
    let url = URL(string: trimmed), let scheme = url.scheme?.lowercased(),
    scheme == "http" || scheme == "https", url.host != nil
  else { return nil }
  return trimmed
}

/// Что отправить службе из поля ввода или после перетаскивания: ссылка остаётся ссылкой, `file://` и путь в
/// кавычках превращаются в обычный путь (`~` и относительные пути проверяет служба).
public nonisolated func normalizedTarget(_ text: String) -> String {
  var value = text.trimmingCharacters(in: .whitespacesAndNewlines)
  if value.count >= 2, let first = value.first, first == value.last, first == "\"" || first == "'" {
    value = String(value.dropFirst().dropLast())
  }
  if value.lowercased().hasPrefix("file://"), let url = URL(string: value), url.isFileURL {
    return url.path
  }
  return value
}

/// Перетащенный адрес: файл — путь, остальное — ссылка.
public nonisolated func dropTarget(_ url: URL) -> String {
  url.isFileURL ? url.path : url.absoluteString
}

/// Разбор ISO 8601 с долями секунды и без них.
public nonisolated func parseISO(_ text: String?) -> Date? {
  guard let text else { return nil }
  let withFraction = Date.ISO8601FormatStyle(includingFractionalSeconds: true)
  if let d = try? withFraction.parse(text) { return d }
  return try? Date.ISO8601FormatStyle().parse(text)
}

// MARK: - Уведомления

public nonisolated enum NotificationLevel: Sendable, Equatable {
  case passive, active
}

public nonisolated struct NotificationContent: Sendable, Equatable {
  public var identifier: String
  public var title: String
  public var body: String
  public var level: NotificationLevel
  /// Папка, которую открывает нажатие на уведомление.
  public var openPath: String?
}

/// Разрешение на уведомления в системе (зеркало `UNAuthorizationStatus`, чтобы решение не зависело от системы).
public nonisolated enum NotificationAuthorization: Sendable, Equatable {
  case notDetermined, denied, authorized
}

/// Уведомления включены по умолчанию: пока человек не менял настройку, считаем «да».
public nonisolated func notificationsEnabled(stored: Bool?) -> Bool { stored ?? true }

/// Разрешение спрашиваем при первом запуске: включены, а система ещё не спрашивала.
public nonisolated func shouldRequestNotificationAuthorization(
  enabled: Bool, status: NotificationAuthorization
) -> Bool {
  enabled && status == .notDetermined
}

/// Одно сводное уведомление на пачку готовых заданий (всегда пассивное).
public nonisolated func doneSummary(_ jobs: [Job]) -> NotificationContent? {
  guard let first = jobs.first else { return nil }
  let title: String
  let body: String
  if jobs.count == 1 {
    title = "Расшифровка готова"
    body = first.title
  } else {
    title = "Готово: \(jobs.count) \(plural(jobs.count, "задание", "задания", "заданий"))"
    let names = jobs.prefix(3).map(\.title).joined(separator: ", ")
    body = jobs.count > 3 ? names + " и ещё \(jobs.count - 3)" : names
  }
  // Пропуски речи — в том же уведомлении: отдельное о готовом задании было бы вторым.
  let checked = jobs.filter { jobCheckNote($0) != nil }
  var heading = title
  var text = body
  if jobs.count == 1, let note = jobCheckNote(first) {
    heading = "Расшифровка готова, но проверьте"
    text = first.title + "\n" + note
  } else if !checked.isEmpty {
    text += "\nПроверьте пропуски: " + checked.map(\.title).joined(separator: ", ")
  }
  return NotificationContent(
    identifier: "done.batch", title: heading, body: text, level: .passive,
    openPath: doneOpenPath(jobs))
}

/// Что открыть по нажатию на «готово»: папка задания; у пачки — общая папка заданий, если она одна.
nonisolated func doneOpenPath(_ jobs: [Job]) -> String? {
  let dirs = jobs.compactMap(\.outDir).filter { !$0.isEmpty }
  guard dirs.count == jobs.count, let first = dirs.first else { return nil }
  if dirs.count == 1 { return first }
  let parents = Set(dirs.map { ($0 as NSString).deletingLastPathComponent })
  return parents.count == 1 ? parents.first : nil
}
