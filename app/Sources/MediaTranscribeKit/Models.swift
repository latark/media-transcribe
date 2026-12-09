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
  public var state: String
  public var stepProgress: Double?
  public var stepLabel: String
  public var frames: String
  public var attempt: Int
  public var error: JobError?
  public var created: String
  public var updated: String
  public var outDir: String?

  enum CodingKeys: String, CodingKey {
    case id, key, title, url, state, frames, attempt, error, created, updated
    case stepProgress = "step_progress"
    case stepLabel = "step_label"
    case outDir = "out_dir"
  }

  public init(
    id: Int, key: String = "", title: String = "", url: String? = nil,
    state: String = JobState.queued, stepProgress: Double? = nil, stepLabel: String = "",
    frames: String = "slides", attempt: Int = 0, error: JobError? = nil,
    created: String = "", updated: String = "", outDir: String? = nil
  ) {
    self.id = id
    self.key = key
    self.title = title
    self.url = url
    self.state = state
    self.stepProgress = stepProgress
    self.stepLabel = stepLabel
    self.frames = frames
    self.attempt = attempt
    self.error = error
    self.created = created
    self.updated = updated
    self.outDir = outDir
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
  /// Показывать вращающийся индикатор: шаг идёт, а доли нет.
  public var needsSpinner: Bool { isWorking && stepProgress == nil }
}

public nonisolated struct KrispStatus: Codable, Sendable, Equatable {
  public var ok: Bool
  public var lastProbe: String?
  /// Почему проба не прошла (есть при `ok == false`).
  public var error: ServiceError?

  enum CodingKeys: String, CodingKey {
    case ok, error
    case lastProbe = "last_probe"
  }

  public init(ok: Bool, lastProbe: String? = nil, error: ServiceError? = nil) {
    self.ok = ok
    self.lastProbe = lastProbe
    self.error = error
  }
}

public nonisolated struct YouTubeStatus: Codable, Sendable, Equatable {
  /// `nil` — ещё не проверяли.
  public var loggedIn: Bool?
  /// Папка профиля Chrome, который проверяли, и когда (ISO 8601).
  public var profile: String?
  public var checked: String?

  enum CodingKeys: String, CodingKey {
    case profile, checked
    case loggedIn = "logged_in"
  }

  public init(loggedIn: Bool? = nil, profile: String? = nil, checked: String? = nil) {
    self.loggedIn = loggedIn
    self.profile = profile
    self.checked = checked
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

  enum CodingKeys: String, CodingKey {
    case meetings
    case usedBytes = "used_bytes"
    case limitBytes = "limit_bytes"
  }

  public init(usedBytes: Int64, limitBytes: Int64? = nil, meetings: Int) {
    self.usedBytes = usedBytes
    self.limitBytes = limitBytes
    self.meetings = meetings
  }

  /// Свободно меньше 15 % лимита (`docs/architecture.md`, «Krisp»).
  public var isLow: Bool {
    guard let limit = limitBytes, limit > 0 else { return false }
    return Double(limit - usedBytes) / Double(limit) < 0.15
  }

  /// Доля занятого места 0…1 для индикатора; без лимита — `nil`.
  public var fraction: Double? {
    guard let limit = limitBytes, limit > 0 else { return nil }
    return min(1, max(0, Double(usedBytes) / Double(limit)))
  }
}

/// Результат `youtube_login`.
public nonisolated struct YouTubeLogin: Codable, Sendable, Equatable {
  public var loggedIn: Bool
  public var profile: String
  public var checked: String?

  enum CodingKeys: String, CodingKey {
    case profile, checked
    case loggedIn = "logged_in"
  }
}

/// Профиль Chrome из `chrome_profiles`: папка, имя и (если есть) почта аккаунта.
public nonisolated struct ChromeProfile: Codable, Sendable, Equatable, Identifiable {
  public var dir: String
  public var name: String
  public var userName: String?
  public var id: String { dir }

  enum CodingKeys: String, CodingKey {
    case dir, name
    case userName = "user_name"
  }

  public init(dir: String, name: String, userName: String? = nil) {
    self.dir = dir
    self.name = name
    self.userName = userName
  }
}

/// Результат `chrome_profiles`.
public nonisolated struct ChromeProfiles: Codable, Sendable, Equatable {
  public var profiles: [ChromeProfile]
  public var selected: String
}

/// Результат `open`.
public nonisolated struct OpenResult: Codable, Sendable, Equatable {
  public var path: String
}

public nonisolated enum FramesMode: String, CaseIterable, Sendable, Identifiable {
  case slides, screen, interval, describe, none
  public var id: String { rawValue }
}
