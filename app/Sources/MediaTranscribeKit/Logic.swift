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

// MARK: - Иконка

/// Пометка состояния на шаблонном значке строки меню (рисует приложение).
public nonisolated enum IconBadge: Sendable, Equatable {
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
    case .idle: "Media Transcribe: очередь пуста"
    case .working: "Media Transcribe: идёт работа"
    case .paused: "Media Transcribe: пауза"
    case .needsHelp: "Media Transcribe: нужна помощь"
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

/// Человеческая причина паузы очереди и, если есть, что делать.
public nonisolated func pauseReasonText(_ reason: String) -> String {
  switch reason {
  case "user": "Вы поставили очередь на паузу"
  case "power": "Режим энергосбережения"
  case "thermal": "Mac нагрелся"
  case "NOT_LOGGED_IN": "Нужен вход в YouTube: войдите в профиль Chrome «YouTube»"
  case "SHAPE": "Krisp ответил в неожиданной форме: нужна проверка"
  case "KRISP_NO_SPACE": "В Krisp нет места: удалите лишние встречи"
  case "DISK_FULL": "На диске нет места"
  case "NO_BRIDGE": "Нет связи с мостом браузера: запустите Chrome с расширением"
  default: "Пауза: \(reason)"
  }
}

public nonisolated func stateLabel(_ state: String) -> String {
  switch state {
  case JobState.queued: "В очереди"
  case JobState.paused: "На паузе"
  case JobState.failed: "Ошибка, повтор позже"
  case JobState.dead: "Не получилось"
  case JobState.done: "Готово"
  case JobState.cancelled: "Отменено"
  case "probing": "Проверка ссылки"
  case "subtitles": "Субтитры"
  case "fetching": "Загрузка"
  case "audio": "Звук"
  case "frames": "Кадры"
  case "uploading": "Отправка в Krisp"
  case "transcribing": "Krisp расшифровывает"
  case "words": "Время слов"
  case "verifying": "Проверка качества"
  case "cleaning": "Уборка"
  default: state
  }
}

public nonisolated func framesLabel(_ mode: FramesMode) -> String {
  switch mode {
  case .slides: "Слайды"
  case .screen: "Экран"
  case .interval: "По времени"
  case .describe: "Слайды и текст"
  case .none: "Без кадров"
  }
}

/// Подпись шага задания: `step_label` службы, а если пусто — название состояния.
public nonisolated func jobSubtitle(_ job: Job) -> String {
  if job.state == JobState.failed || job.state == JobState.dead, let error = job.error {
    return error.message
  }
  return job.stepLabel.isEmpty ? stateLabel(job.state) : job.stepLabel
}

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

/// «5,2 из 10 ГБ · 157 встреч»; без лимита — «занято 5,2 ГБ · 157 встреч».
public nonisolated func krispSpaceText(_ space: KrispSpace) -> String {
  let meetings = "\(space.meetings) \(plural(space.meetings, "встреча", "встречи", "встреч"))"
  guard let limit = space.limitBytes, limit > 0 else {
    return "занято \(krispSize(space.usedBytes)) · \(meetings)"
  }
  // Единицу пишем один раз: «5,2 из 10 ГБ», но «800 МБ из 10 ГБ».
  let used = krispSize(space.usedBytes)
  let total = krispSize(limit)
  let unit = String(total.suffix(2))
  let usedShort = used.hasSuffix(unit) ? String(used.dropLast(3)) : used
  return "\(usedShort) из \(total) · \(meetings)"
}

/// Короткая строка вместо места, когда `krisp_space` не ответил.
public nonisolated func krispSpaceErrorText(_ error: ServiceError?) -> String {
  switch error?.code {
  case "NO_BRIDGE": "нет связи с Chrome"
  case "NOT_LOGGED_IN": "нужен вход в Krisp"
  case "UNSUPPORTED": "служба не умеет проверять место"
  default: "не удалось узнать место"
  }
}

/// Пора ли снова спрашивать место: раз в несколько минут, после сбоя — чаще.
public nonisolated func krispSpaceRefreshDue(
  last: Date?, failed: Bool, now: Date, interval: TimeInterval = 300
) -> Bool {
  guard let last else { return true }
  return now.timeIntervalSince(last) >= (failed ? min(interval, 30) : interval)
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
}

/// `alert` службы → уведомление Mac: `info` — пассивное, остальное — активное (ADR 0005).
public nonisolated func notificationContent(for alert: Alert) -> NotificationContent {
  NotificationContent(
    identifier: "alert.\(alert.code).\(alert.job.map(String.init) ?? "queue")",
    title: alert.title, body: alert.body,
    level: alert.level == .info ? .passive : .active)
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
  return NotificationContent(
    identifier: "done.batch", title: title, body: body, level: .passive)
}
