import Foundation
import OSLog
import Observation

public enum ConnectionState: Sendable, Equatable {
  case connecting
  case connected
  /// Службы нет или связь оборвалась; клиент переподключается сам.
  case disconnected
  case versionMismatch(String)
}

public enum OpenTarget: String, Sendable {
  case transcript
  case folder
  /// Общая папка со всеми расшифровками.
  case results
}

/// Состояние приложения: очередь, задания и действия пользователя. Своей логики очереди нет —
/// всё, что умеет приложение, есть в CLI (docs/architecture.md, «Связь: сокет»).
@Observable
public final class AppModel {
  /// Сколько ждать ответа `krisp_space` и когда повторять после сбоя.
  public var krispSpaceTimeout: Duration = .seconds(60)
  public var krispSpaceRetryDelay: Duration = .seconds(60)
  @ObservationIgnored private var spaceRetry: Task<Void, Never>?
  private static let log = Logger(
    subsystem: "com.latark.media-transcribe.bar", category: "krisp-space")
  public private(set) var connection: ConnectionState = .connecting
  public private(set) var queue: Queue?
  public private(set) var jobs: [Job] = []
  public private(set) var krispSpace: KrispSpace?
  /// Последний запрос места не удался (место при этом может быть старым).
  public private(set) var krispSpaceError: ServiceError?
  /// Последняя ошибка действия пользователя — показывается в окне.
  public var lastError: String?
  /// Сырой код и сообщение к `lastError` — для всплывающей подсказки.
  public var lastErrorDetail: String?
  /// Сообщение после успешного `add` (например, «Уже в очереди»).
  public var lastNotice: String?

  /// Уведомление службы `alert`.
  @ObservationIgnored public var onAlert: ((Alert) -> Void)?
  /// Пачка готовых заданий: одно сводное уведомление.
  @ObservationIgnored public var onJobsDone: (([Job]) -> Void)?
  /// Открыть путь на стороне клиента (`open` возвращает путь, открывает приложение).
  @ObservationIgnored public var opener: ((String, OpenTarget) -> Void)?

  @ObservationIgnored private let client: ServiceClient
  @ObservationIgnored private let doneBatchDelay: Duration
  @ObservationIgnored private var pump: Task<Void, Never>?
  @ObservationIgnored private var pendingDone: [Job] = []
  @ObservationIgnored private var flushTask: Task<Void, Never>?
  @ObservationIgnored private var lastProbe: String?
  @ObservationIgnored private let now: @Sendable () -> Date
  @ObservationIgnored private var spaceAskedAt: Date?
  @ObservationIgnored private var spaceInFlight = false
  /// Что мы сами поставили из-за энергии: на переподключении сверяем с очередью.
  @ObservationIgnored private var energyApplied: PauseReason?
  @ObservationIgnored private var energyDesired: PauseReason?

  public init(
    client: ServiceClient, doneBatchDelay: Duration = .seconds(3),
    now: @escaping @Sendable () -> Date = { Date() }
  ) {
    self.client = client
    self.doneBatchDelay = doneBatchDelay
    self.now = now
  }

  public var iconState: IconState {
    iconState(connected: connection == .connected, queue: queue, jobs: jobs)
  }

  private func iconState(connected: Bool, queue: Queue?, jobs: [Job]) -> IconState {
    MediaTranscribeKit.iconState(connected: connected, queue: queue, jobs: jobs)
  }

  /// Задания для списка: отменённые не показываем.
  public var visibleJobs: [Job] { jobs.filter { $0.state != JobState.cancelled } }

  public func start() {
    guard pump == nil else { return }
    client.start()
    pump = Task {
      for await event in client.events { self.handle(event) }
    }
  }

  public func stop() {
    client.stop()
    pump?.cancel()
    pump = nil
  }

  // MARK: События

  private func handle(_ event: ClientEvent) {
    switch event {
    case .connected:
      connection = .connected
      Task { await self.bootstrap() }
    case .disconnected:
      if connection != .disconnected {
        connection = .disconnected
      }
      energyApplied = nil
    case .versionMismatch(let message):
      connection = .versionMismatch(message)
    case .server(let event):
      handle(server: event)
    }
  }

  private func handle(server event: ServerEvent) {
    switch event {
    case .jobUpdated(let job): upsert(job)
    case .queueUpdated(let queue): apply(queue: queue)
    case .alert(let alert): onAlert?(alert)
    case .unknown: break
    }
  }

  /// После `hello`: подписка, затем снимок. Подписка первой — между снимком и событиями нет дыры.
  private func bootstrap() async {
    do {
      try await client.request("subscribe")
      let status: StatusResult = try await client.request("status").decoded()
      apply(queue: status.queue)
      apply(snapshot: status.jobs)
      await refreshKrispSpace()
    } catch {
      report(error)
    }
  }

  private func apply(queue: Queue) {
    let probeChanged = queue.krisp.lastProbe != lastProbe
    lastProbe = queue.krisp.lastProbe
    self.queue = queue
    syncEnergy()
    if probeChanged && connection == .connected {
      Task { await self.refreshKrispSpace() }
    }
  }

  private func apply(snapshot: [Job]) {
    let old = Dictionary(uniqueKeysWithValues: jobs.map { ($0.id, $0) })
    for job in snapshot { noteDone(old: old[job.id], new: job) }
    jobs = Array(snapshot.sorted { $0.id > $1.id }.prefix(50))
  }

  private func upsert(_ job: Job) {
    let old = jobs.first { $0.id == job.id }
    noteDone(old: old, new: job)
    if let index = jobs.firstIndex(where: { $0.id == job.id }) {
      jobs[index] = job
    } else {
      jobs.append(job)
      jobs.sort { $0.id > $1.id }
      if jobs.count > 50 { jobs.removeLast(jobs.count - 50) }
    }
  }

  /// Задание стало `done` на наших глазах — в пачку для сводного уведомления.
  private func noteDone(old: Job?, new: Job) {
    guard let old, old.state != JobState.done, new.state == JobState.done else { return }
    pendingDone.append(new)
    flushTask?.cancel()
    flushTask = Task { [doneBatchDelay] in
      try? await Task.sleep(for: doneBatchDelay)
      if Task.isCancelled { return }
      self.flushDone()
    }
  }

  private func flushDone() {
    let batch = pendingDone
    pendingDone = []
    if !batch.isEmpty { onJobsDone?(batch) }
  }

  private func report(_ error: any Error) {
    if let e = error as? ServiceError {
      lastError = humanError(code: e.code, message: e.message)
      lastErrorDetail = errorDetail(code: e.code, message: e.message)
    } else if let e = error as? ClientError {
      lastError = clientErrorText(e)
      lastErrorDetail = String(describing: e)
    } else {
      lastError = "Не удалось выполнить действие"
      lastErrorDetail = error.localizedDescription
    }
  }

  // MARK: Действия пользователя

  /// Добавить ссылку или файл. `every` — шаг в секундах для режима `interval`.
  public func add(target: String, frames: FramesMode, every: Int? = nil) async -> Bool {
    let trimmed = target.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return false }
    var args: JSONValue = ["target": .string(trimmed), "frames": .string(frames.rawValue)]
    if frames == .interval, let every, case .object(var o) = args {
      o["every"] = .int(every)
      args = .object(o)
    }
    do {
      let result: AddResult = try await client.request("add", args).decoded()
      lastError = nil
      lastErrorDetail = nil
      lastNotice = result.existing ? "Уже в списке: \(result.job.title)" : nil
      upsert(result.job)
      return true
    } catch {
      report(error)
      return false
    }
  }

  private func simple(_ op: String, _ args: JSONValue) async {
    do {
      try await client.request(op, args)
      lastError = nil
      lastErrorDetail = nil
    } catch {
      report(error)
    }
  }

  public func pauseQueue() async { await simple("pause", ["reason": .string("user")]) }

  /// Кнопка «Продолжить» у очереди: без `reason` служба снимает все причины (ручное решение).
  public func resumeQueue() async { await simple("resume", [:]) }

  public func pause(job: Job) async { await simple("pause", ["job": .int(job.id)]) }
  public func resume(job: Job) async { await simple("resume", ["job": .int(job.id)]) }
  public func retry(job: Job) async { await simple("retry", ["job": .int(job.id)]) }

  /// Отмена: файлы шагов удаляются (пользователя об этом предупреждает окно до вызова).
  public func cancel(job: Job) async {
    await simple("cancel", ["job": .int(job.id), "delete_files": .bool(true)])
  }

  public func open(job: Job, _ target: OpenTarget) async {
    do {
      let what = target == .transcript ? "transcript" : "folder"
      let result: OpenResult = try await client.request(
        "open", ["job": .int(job.id), "what": .string(what)]
      ).decoded()
      lastError = nil
      lastErrorDetail = nil
      opener?(result.path, target)
    } catch {
      report(error)
    }
  }

  /// «Все расшифровки»: открыть папку с результатами; путь — от службы.
  public func openResultsFolder(home: String = NSHomeDirectory()) {
    opener?(resultsFolderPath(serviceOutDir: queue?.outDir, home: home), .results)
  }

  // MARK: Вход в YouTube

  public private(set) var chromeProfiles: [ChromeProfile] = []
  public private(set) var selectedChromeProfile: String?
  public private(set) var youtubeChecking = false

  /// Кнопка «Проверить»: служба смотрит cookies выбранного профиля Chrome.
  public func checkYoutube() async {
    youtubeChecking = true
    defer { youtubeChecking = false }
    do {
      let r: YouTubeLogin = try await client.request("youtube_login", timeout: .seconds(30))
        .decoded()
      queue?.youtube = YouTubeStatus(loggedIn: r.loggedIn, profile: r.profile, checked: r.checked)
    } catch {
      report(error)
    }
  }

  /// Профили Chrome и выбранный — для списка в настройках.
  public func loadChromeProfiles() async {
    do {
      let r: ChromeProfiles = try await client.request("chrome_profiles").decoded()
      chromeProfiles = r.profiles
      selectedChromeProfile = r.selected
    } catch {
      report(error)
    }
  }

  /// Выбрали профиль: служба запомнит и сразу перепроверит вход (итог придёт в `queue.youtube`).
  public func selectChromeProfile(_ dir: String) async {
    do {
      try await client.request(
        "settings_set", ["key": .string("youtube_chrome_profile"), "value": .string(dir)])
      selectedChromeProfile = dir
      let status: StatusResult = try await client.request("status").decoded()
      apply(queue: status.queue)
    } catch {
      report(error)
    }
  }

  /// Окно меню открыли: место спрашиваем не чаще раза в несколько минут (после сбоя — чаще).
  public func refreshKrispSpaceIfStale() async {
    guard connection == .connected else { return }
    let due = krispSpaceRefreshDue(
      last: spaceAskedAt, failed: krispSpaceError != nil, now: now())
    if due { await refreshKrispSpace() }
  }

  public func refreshKrispSpace() async {
    guard !spaceInFlight else { return }
    spaceInFlight = true
    spaceAskedAt = now()
    defer { spaceInFlight = false }
    let started = now()
    do {
      // Мост ходит в Krisp и бывает медленным: ждём минуту, а не обычные 10 секунд.
      krispSpace = try await client.request("krisp_space", timeout: krispSpaceTimeout).decoded()
      krispSpaceError = nil
      spaceRetry?.cancel()
      Self.log.info(
        "krisp_space: ответ за \(self.now().timeIntervalSince(started), format: .fixed(precision: 1)) с"
      )
    } catch {
      let failure = serviceError(from: error)
      Self.log.error(
        "krisp_space не получилось: \(errorDetail(code: failure.code, message: failure.message), privacy: .public) [\(String(describing: error), privacy: .public)]"
      )
      krispSpaceError = failure
      scheduleSpaceRetry()
    }
  }

  /// После сбоя спрашиваем снова через минуту, даже если меню никто не открывает.
  private func scheduleSpaceRetry() {
    spaceRetry?.cancel()
    spaceRetry = Task { [krispSpaceRetryDelay] in
      try? await Task.sleep(for: krispSpaceRetryDelay)
      if Task.isCancelled { return }
      await self.retrySpace()
    }
  }

  private func retrySpace() async {
    guard connection == .connected, krispSpaceError != nil else { return }
    await refreshKrispSpace()
  }

  // MARK: Энергия

  /// Приложение сообщило, какая энергетическая пауза нужна сейчас (`desiredEnergyPause`).
  public func setEnergy(desired: PauseReason?) {
    energyDesired = desired
    syncEnergy()
  }

  private func syncEnergy() {
    guard connection == .connected else { return }
    // Источник правды — очередь: если служба перезапускалась, наша причина могла пропасть.
    if let queue {
      energyApplied =
        queue.pauseReasons.contains(PauseReason.thermal.rawValue)
        ? .thermal : (queue.pauseReasons.contains(PauseReason.power.rawValue) ? .power : nil)
    }
    let actions = energyActions(applied: energyApplied, desired: energyDesired)
    guard !actions.isEmpty else { return }
    energyApplied = energyDesired
    Task {
      for action in actions {
        switch action {
        case .pause(let r): await self.simple("pause", ["reason": .string(r.rawValue)])
        case .resume(let r): await self.simple("resume", ["reason": .string(r.rawValue)])
        }
      }
    }
  }
}
