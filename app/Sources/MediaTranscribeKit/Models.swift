import Foundation

/// Состояния задания (`docs/architecture.md`, «Задание»).
public nonisolated enum JobState {
  public static let queued = "queued"
  public static let paused = "paused"
  public static let failed = "failed"
  public static let dead = "dead"
  public static let done = "done"
  public static let cancelled = "cancelled"
  /// Рабочие шаги: служба сейчас что-то делает с заданием.
  public static let working: Set<String> = [
    "probing", "subtitles", "fetching", "audio", "frames", "uploading", "transcribing",
    "words", "verifying", "cleaning",
  ]
}

public nonisolated struct JobError: Codable, Sendable, Equatable {
  public var code: String
  public var message: String

  public init(code: String, message: String) {
    self.code = code
    self.message = message
  }
}

public nonisolated struct Job: Codable, Sendable, Equatable, Identifiable {
  public var id: Int
  public var key: String
  public var title: String
  public var url: String?
  /// Ссылка или полный путь к файлу, как задание было добавлено.
  public var source: String?
  public var state: String
  public var stepProgress: Double?
  public var stepLabel: String
  public var frames: String
  public var attempt: Int
  public var error: JobError?
  public var created: String
  public var updated: String
  public var outDir: String?
  /// Длительность записи, с: служба отдаёт её у готовых заданий.
  public var duration: Double?

  enum CodingKeys: String, CodingKey {
    case id, key, title, url, source, state, frames, attempt, error, created, updated, duration
    case stepProgress = "step_progress"
    case stepLabel = "step_label"
    case outDir = "out_dir"
  }

  public init(
    id: Int, key: String = "", title: String = "", url: String? = nil, source: String? = nil,
    state: String = JobState.queued, stepProgress: Double? = nil, stepLabel: String = "",
    frames: String = "slides", attempt: Int = 0, error: JobError? = nil,
    created: String = "", updated: String = "", outDir: String? = nil, duration: Double? = nil
  ) {
    self.id = id
    self.key = key
    self.title = title
    self.url = url
    self.source = source
    self.state = state
    self.stepProgress = stepProgress
    self.stepLabel = stepLabel
    self.frames = frames
    self.attempt = attempt
    self.error = error
    self.created = created
    self.updated = updated
    self.outDir = outDir
    self.duration = duration
  }

  /// Задание закончилось и дальше не двигается само.
  public var isTerminal: Bool {
    state == JobState.done || state == JobState.cancelled || state == JobState.dead
  }
  public var isWorking: Bool { JobState.working.contains(state) }
  public var canPause: Bool { isWorking || state == JobState.queued || state == JobState.failed }
  public var canResume: Bool { state == JobState.paused }
  public var canCancel: Bool { state != JobState.done && state != JobState.cancelled }
  public var canRetry: Bool { state == JobState.failed || state == JobState.dead }
  public var canOpen: Bool { state == JobState.done }
  /// Убрать из списка можно только законченное задание (служба откажет, пока записи не убраны из Krisp).
  public var canForget: Bool { isTerminal }
  /// Показывать вращающийся индикатор: шаг идёт, а доли нет.
  public var needsSpinner: Bool { isWorking && stepProgress == nil }
}

public nonisolated struct KrispStatus: Codable, Sendable, Equatable {
  public var ok: Bool
  public var lastProbe: String?
  /// Почему проба не прошла (есть при `ok == false`).
  public var error: ServiceError?
  /// Проба не запускалась: не задана тестовая встреча или нет связи с мостом (причина — служебная строка).
  public var skipped: String?

  enum CodingKeys: String, CodingKey {
    case ok, error, skipped
    case lastProbe = "last_probe"
  }

  public init(
    ok: Bool, lastProbe: String? = nil, error: ServiceError? = nil, skipped: String? = nil
  ) {
    self.ok = ok
    self.lastProbe = lastProbe
    self.error = error
    self.skipped = skipped
  }

  /// Проверку Krisp ещё не настроили.
  public var notConfigured: Bool { skipped != nil }
}

public nonisolated struct YouTubeStatus: Codable, Sendable, Equatable {
  /// `nil` — вход не проверен (не проверяли или мост не ответил; тогда есть `reason`).
  public var loggedIn: Bool?
  /// Понятная причина, если вход проверить не удалось или его нет (текст для меню).
  public var reason: String?
  /// Когда проверяли (ISO 8601).
  public var checked: String?
  /// Что служба делает сейчас: `checking` — спрашивает мост, `launching` — открывает профиль youtube; `nil` — ничего.
  public var busy: String?

  enum CodingKeys: String, CodingKey {
    case reason, checked, busy
    case loggedIn = "logged_in"
  }

  public init(
    loggedIn: Bool? = nil, reason: String? = nil, checked: String? = nil, busy: String? = nil
  ) {
    self.loggedIn = loggedIn
    self.reason = reason
    self.checked = checked
    self.busy = busy
  }
}

public nonisolated struct Queue: Codable, Sendable, Equatable {
  public var paused: Bool
  public var pauseReasons: [String]
  public var running: Int
  public var queued: Int
  public var krisp: KrispStatus
  public var youtube: YouTubeStatus
  /// Папка с результатами; у старой службы нет.
  public var outDir: String?

  enum CodingKeys: String, CodingKey {
    case paused, running, queued, krisp, youtube
    case pauseReasons = "pause_reasons"
    case outDir = "out_dir"
  }

  public init(
    paused: Bool = false, pauseReasons: [String] = [], running: Int = 0, queued: Int = 0,
    krisp: KrispStatus = KrispStatus(ok: true), youtube: YouTubeStatus = YouTubeStatus(),
    outDir: String? = nil
  ) {
    self.outDir = outDir
    self.paused = paused
    self.pauseReasons = pauseReasons
    self.running = running
    self.queued = queued
    self.krisp = krisp
    self.youtube = youtube
  }
}

public nonisolated enum AlertLevel: String, Codable, Sendable, Equatable {
  case info
  case warning
  case critical

  public init(from decoder: any Decoder) throws {
    let raw = try decoder.singleValueContainer().decode(String.self)
    // Неизвестный уровень из будущей версии протокола считаем предупреждением.
    self = AlertLevel(rawValue: raw) ?? .warning
  }
}

public nonisolated struct Alert: Codable, Sendable, Equatable {
  public var level: AlertLevel
  public var code: String
  public var title: String
  public var body: String
  public var job: Int?

  public init(level: AlertLevel, code: String, title: String, body: String, job: Int? = nil) {
    self.level = level
    self.code = code
    self.title = title
    self.body = body
    self.job = job
  }
}

/// Результат `status`.
public nonisolated struct StatusResult: Codable, Sendable, Equatable {
  public var queue: Queue
  public var jobs: [Job]
}

/// Результат `add`.
public nonisolated struct AddResult: Codable, Sendable, Equatable {
  public var job: Job
  public var existing: Bool
}

/// Результат `krisp_space`.
public nonisolated struct KrispSpace: Codable, Sendable, Equatable {
  public var usedBytes: Int64
  public var limitBytes: Int64?
  public var meetings: Int
  /// Когда служба в последний раз спрашивала Krisp (ISO 8601): место берётся из её кэша.
  public var checked: String?

  enum CodingKeys: String, CodingKey {
    case meetings, checked
    case usedBytes = "used_bytes"
    case limitBytes = "limit_bytes"
  }

  public init(usedBytes: Int64, limitBytes: Int64? = nil, meetings: Int, checked: String? = nil) {
    self.usedBytes = usedBytes
    self.limitBytes = limitBytes
    self.meetings = meetings
    self.checked = checked
  }

  /// Свободно меньше 15 % лимита (`docs/architecture.md`, «Krisp»).
  public var isLow: Bool {
    guard let limit = limitBytes, limit > 0 else { return false }
    return Double(limit - usedBytes) / Double(limit) < 0.15
  }

  /// Насколько заполнено: больше 80 % — предупреждение, больше 95 % — тревога.
  public var level: SpaceLevel {
    guard let fraction else { return .normal }
    if fraction > 0.95 { return .critical }
    return fraction > 0.8 ? .warning : .normal
  }

  /// Доля занятого места 0…1 для индикатора; без лимита — `nil`.
  public var fraction: Double? {
    guard let limit = limitBytes, limit > 0 else { return nil }
    return min(1, max(0, Double(usedBytes) / Double(limit)))
  }
}

public nonisolated enum SpaceLevel: Sendable, Equatable {
  case normal, warning, critical
}

/// Результат `open`.
public nonisolated struct OpenResult: Codable, Sendable, Equatable {
  public var path: String
}

public nonisolated enum FramesMode: String, CaseIterable, Sendable, Identifiable {
  case slides, screen, interval, describe, none
  public var id: String { rawValue }
}
