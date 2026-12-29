import Foundation
import OSLog

private nonisolated let decodeLog = Logger(
  subsystem: "com.latark.media-transcribe.bar", category: "decode")

nonisolated extension KeyedDecodingContainer {
  /// Необязательное поле: нет, `null` или не того типа — `nil`; служба может добавить и поменять поля,
  /// одно странное поле не должно ронять всё задание.
  fileprivate func lenient<T: Decodable>(_ type: T.Type, _ key: Key) -> T? {
    (try? decodeIfPresent(type, forKey: key)) ?? nil
  }
}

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
    "words", "transcribing_local", "verifying", "cleaning",
  ]
}

/// Расшифровка на Mac вместо Krisp (`engine_fallback` задания, ADR 0009): Krisp отказал, и задание расшифровано
/// локально. Пометка, почему, — в строке задания и уведомлении.
public nonisolated struct EngineFallback: Codable, Sendable, Equatable {
  /// Код отказа Krisp (`NOT_LOGGED_IN`, `NO_BRIDGE`…).
  public var reason: String
  public var message: String
  /// Что заменено: `krisp` или модель (`parakeet`, `tinyasr`); у старой службы может не быть.
  public var from: String?

  public init(reason: String, message: String = "", from: String? = nil) {
    self.reason = reason
    self.message = message
    self.from = from
  }

  public init(from decoder: any Decoder) throws {
    let c = try decoder.container(keyedBy: CodingKeys.self)
    reason = c.lenient(String.self, .reason) ?? ""
    message = c.lenient(String.self, .message) ?? ""
    from = c.lenient(String.self, .from)
  }
}

public nonisolated struct JobError: Codable, Sendable, Equatable {
  public var code: String
  public var message: String

  public init(code: String, message: String) {
    self.code = code
    self.message = message
  }
}

/// Предупреждение готового задания (`warnings`): в этом месте слышна речь, а слов нет.
public nonisolated struct JobWarning: Codable, Sendable, Equatable {
  public var code: String
  /// «пропуск 0:20–0:45» — текст службы.
  public var message: String

  public init(code: String = "missing_speech", message: String) {
    self.code = code
    self.message = message
  }

  public init(from decoder: any Decoder) throws {
    let c = try decoder.container(keyedBy: CodingKeys.self)
    code = c.lenient(String.self, .code) ?? ""
    message = c.lenient(String.self, .message) ?? ""
  }
}

/// Запись, которую уже расшифровывали (реестр службы): ответ `add` с `check` и поле `duplicate` задания.
public nonisolated struct RegistryMatch: Codable, Sendable, Equatable {
  public var key: String
  public var title: String
  /// Когда расшифровали (ISO 8601).
  public var doneAt: String
  /// Папка с расшифровкой.
  public var outDir: String?
  /// `key` — та же запись по ссылке, `title` — похожее название и длительность.
  public var match: String
  /// Сколько похожих записей нашлось (у `title`).
  public var count: Int?

  enum CodingKeys: String, CodingKey {
    case key, title, match, count
    case doneAt = "done_at"
    case outDir = "out_dir"
  }

  public init(
    key: String, title: String, doneAt: String, outDir: String? = nil, match: String = "key",
    count: Int? = nil
  ) {
    self.key = key
    self.title = title
    self.doneAt = doneAt
    self.outDir = outDir
    self.match = match
    self.count = count
  }
}

/// Часть задания, которая идёт рядом с основным шагом (`side` задания): кадры, пока Krisp расшифровывает.
public nonisolated struct JobSide: Codable, Sendable, Equatable {
  public var step: String
  /// Доля 0…1 или `nil`, если неизвестна.
  public var progress: Double?
  public var label: String

  public init(step: String = "frames", progress: Double? = nil, label: String = "") {
    self.step = step
    self.progress = progress
    self.label = label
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
  /// Почему задание на паузе: `user` — поставил человек, `duplicate` — похоже на уже расшифрованное.
  public var pauseReason: String?
  /// Похожая запись, из-за которой задание ждёт решения (`decide`).
  public var duplicate: RegistryMatch?
  /// Фоновая часть задания (кадры рядом с Krisp), пока идёт; у старой службы — всегда `nil`.
  public var side: JobSide?
  /// Движок расшифровки (`krisp` или `local`); пока шаг звука не выбрал его или у старой службы — `nil`.
  public var engine: String?
  /// Модель на Mac (`parakeet`, `tinyasr`, `gigaam`, `gigaam-multi`), если движок `local`.
  public var model: String?
  /// Krisp отказал — задание расшифровано на Mac; иначе `nil`.
  public var engineFallback: EngineFallback?
  /// Модель заменена посреди задания (`from` — какая, `reason` — почему); иначе `nil`.
  public var modelFallback: EngineFallback?
  /// Что проверить в готовой расшифровке; у старой службы — пусто.
  public var warnings: [JobWarning] = []

  /// Обязателен только `id`; остальное — с умолчаниями, чтобы лишнее или пропавшее поле не роняло список.
  public init(from decoder: any Decoder) throws {
    let c = try decoder.container(keyedBy: CodingKeys.self)
    id = try c.decode(Int.self, forKey: .id)
    key = c.lenient(String.self, .key) ?? ""
    title = c.lenient(String.self, .title) ?? ""
    url = c.lenient(String.self, .url)
    source = c.lenient(String.self, .source)
    state = c.lenient(String.self, .state) ?? JobState.queued
    stepProgress = c.lenient(Double.self, .stepProgress)
    stepLabel = c.lenient(String.self, .stepLabel) ?? ""
    frames = c.lenient(String.self, .frames) ?? "slides"
    attempt = c.lenient(Int.self, .attempt) ?? 0
    error = c.lenient(JobError.self, .error)
    created = c.lenient(String.self, .created) ?? ""
    updated = c.lenient(String.self, .updated) ?? ""
    outDir = c.lenient(String.self, .outDir)
    duration = c.lenient(Double.self, .duration)
    pauseReason = c.lenient(String.self, .pauseReason)
    duplicate = c.lenient(RegistryMatch.self, .duplicate)
    side = c.lenient(JobSide.self, .side)
    engine = c.lenient(String.self, .engine)
    model = c.lenient(String.self, .model)
    engineFallback = c.lenient(EngineFallback.self, .engineFallback)
    modelFallback = c.lenient(EngineFallback.self, .modelFallback)
    warnings = c.lenient([JobWarning].self, .warnings) ?? []
  }

  enum CodingKeys: String, CodingKey {
    case id, key, title, url, source, state, frames, attempt, error, created, updated, duration
    case duplicate, side, engine, model, warnings
    case engineFallback = "engine_fallback"
    case modelFallback = "model_fallback"
    case pauseReason = "pause_reason"
    case stepProgress = "step_progress"
    case stepLabel = "step_label"
    case outDir = "out_dir"
  }

  public init(
    id: Int, key: String = "", title: String = "", url: String? = nil, source: String? = nil,
    state: String = JobState.queued, stepProgress: Double? = nil, stepLabel: String = "",
    frames: String = "slides", attempt: Int = 0, error: JobError? = nil,
    created: String = "", updated: String = "", outDir: String? = nil, duration: Double? = nil,
    pauseReason: String? = nil, duplicate: RegistryMatch? = nil, side: JobSide? = nil,
    engine: String? = nil, model: String? = nil, engineFallback: EngineFallback? = nil,
    modelFallback: EngineFallback? = nil, warnings: [JobWarning] = []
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
    self.pauseReason = pauseReason
    self.warnings = warnings
    self.duplicate = duplicate
    self.side = side
    self.engine = engine
    self.model = model
    self.engineFallback = engineFallback
    self.modelFallback = modelFallback
  }

  /// Задание закончилось и дальше не двигается само.
  public var isTerminal: Bool {
    state == JobState.done || state == JobState.cancelled || state == JobState.dead
  }
  public var isWorking: Bool { JobState.working.contains(state) }
  public var canPause: Bool { isWorking || state == JobState.queued || state == JobState.failed }
  /// Похоже, запись уже расшифровали: служба ждёт решения «всё равно расшифровать» или «отменить».
  public var waitsDecision: Bool {
    state == JobState.paused && pauseReason == "duplicate" && duplicate != nil
  }
  public var canResume: Bool { state == JobState.paused && !waitsDecision }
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

/// `queue.update`: стоящая версия, последняя вышедшая и ход обновления (`media-transcribe update`).
public nonisolated struct UpdateStatus: Codable, Sendable, Equatable {
  public var current: String
  public var latest: String?
  public var available: Bool
  /// Страница релиза: что изменилось.
  public var url: String?
  /// `idle` | `running` | `done` | `failed` | `rolled_back`.
  public var state: String?
  /// Почему обновление не вышло.
  public var message: String?

  public init(
    current: String, latest: String? = nil, available: Bool = false, url: String? = nil,
    state: String? = "idle", message: String? = nil
  ) {
    self.current = current
    self.latest = latest
    self.available = available
    self.url = url
    self.state = state
    self.message = message
  }

  public var running: Bool { state == "running" }
  public var failed: Bool { state == "failed" }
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
  /// Обновления; у службы без возможности `update` нет.
  public var update: UpdateStatus?

  enum CodingKeys: String, CodingKey {
    case paused, running, queued, krisp, youtube, update
    case pauseReasons = "pause_reasons"
    case outDir = "out_dir"
  }

  public init(
    paused: Bool = false, pauseReasons: [String] = [], running: Int = 0, queued: Int = 0,
    krisp: KrispStatus = KrispStatus(ok: true), youtube: YouTubeStatus = YouTubeStatus(),
    outDir: String? = nil, update: UpdateStatus? = nil
  ) {
    self.outDir = outDir
    self.update = update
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

  enum CodingKeys: String, CodingKey { case queue, jobs }

  public init(queue: Queue, jobs: [Job]) {
    self.queue = queue
    self.jobs = jobs
  }

  /// Задания разбираются по одному: битое пропускаем (с записью в журнал), остальные показываем.
  public init(from decoder: any Decoder) throws {
    let c = try decoder.container(keyedBy: CodingKeys.self)
    queue = try c.decode(Queue.self, forKey: .queue)
    let raw = try c.decodeIfPresent([LossyJob].self, forKey: .jobs) ?? []
    jobs = raw.compactMap(\.job)
    let skipped = raw.count - jobs.count
    if skipped > 0 {
      decodeLog.error("status: пропущено заданий, которые не разобрались: \(skipped)")
    }
  }
}

/// Элемент массива, который не бросает при разборе: так один битый элемент не мешает остальным.
private nonisolated struct LossyJob: Decodable {
  let job: Job?

  init(from decoder: any Decoder) throws {
    do {
      job = try Job(from: decoder)
    } catch {
      decodeLog.error("задание не разобралось: \(String(describing: error), privacy: .public)")
      job = nil
    }
  }
}

/// Результат `add`: задание или, с `check`, запись, которую уже расшифровывали (`already`, задания нет).
public nonisolated struct AddResult: Codable, Sendable, Equatable {
  public var job: Job?
  public var existing: Bool
  public var already: RegistryMatch?

  enum CodingKeys: String, CodingKey {
    case job, existing, already
  }

  public init(job: Job? = nil, existing: Bool = false, already: RegistryMatch? = nil) {
    self.job = job
    self.existing = existing
    self.already = already
  }

  public init(from decoder: any Decoder) throws {
    let c = try decoder.container(keyedBy: CodingKeys.self)
    job = try c.decodeIfPresent(Job.self, forKey: .job)
    existing = try c.decodeIfPresent(Bool.self, forKey: .existing) ?? false
    already = try c.decodeIfPresent(RegistryMatch.self, forKey: .already)
  }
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

/// Строка «Уже расшифровано» под полем добавления: что добавляли и что нашла служба.
public nonisolated struct AlreadyDoneNotice: Sendable, Equatable {
  public var target: String
  public var options: AddOptions
  public var match: RegistryMatch

  public init(target: String, options: AddOptions, match: RegistryMatch) {
    self.target = target
    self.options = options
    self.match = match
  }
}

/// Результат `open`.
public nonisolated struct OpenResult: Codable, Sendable, Equatable {
  public var path: String
}

public nonisolated enum FramesMode: String, CaseIterable, Sendable, Identifiable {
  case slides, screen, interval, describe, none
  public var id: String { rawValue }
}
