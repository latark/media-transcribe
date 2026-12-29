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
  /// Сколько ждать ответа `krisp_space`.
  public var krispSpaceTimeout: Duration = .seconds(60)
  private static let log = Logger(
    subsystem: "com.latark.media-transcribe.bar", category: "krisp-space")
  public private(set) var connection: ConnectionState = .connecting {
    didSet { updateIconState() }
  }
  public private(set) var queue: Queue? {
    didSet { updateIconState() }
  }
  public private(set) var jobs: [Job] = [] {
    didSet { updateIconState() }
  }
  /// Состояние значка строки меню: хранится, а не считается на лету, чтобы значок перерисовывался
  /// только при смене пометки, а не на каждое `job.updated`.
  public private(set) var iconState: IconState = .needsHelp
  /// Версия службы из `hello`; `nil` — ещё не подключались.
  public private(set) var serviceVersion: String?
  /// Возможности службы из `hello`; у старой службы пусто (приложение работает как раньше).
  public private(set) var serviceCaps: Set<String> = []
  /// Служба умеет эту необязательную возможность (`ServiceCap`); пока `hello` не пришёл — нет.
  public func supports(_ cap: String) -> Bool { serviceCaps.contains(cap) }
  /// Последние тревоги без задания — строка в окне меню (хранится только в памяти).
  public private(set) var alertFeed = AlertFeed()
  public private(set) var krispSpace: KrispSpace?
  /// Последний запрос места не удался (место при этом может быть старым).
  public private(set) var krispSpaceError: ServiceError?
  /// Последняя ошибка действия пользователя — показывается в окне.
  public var lastError: String?
  /// Сырой код и сообщение к `lastError` — для всплывающей подсказки.
  public var lastErrorDetail: String?
  /// Сообщение после успешного `add` (например, «Уже в очереди»).
  public var lastNotice: String?
  /// Последняя добавленная запись уже расшифрована: строка под полем с «Открыть» и «Заново».
  public private(set) var alreadyDone: AlreadyDoneNotice?
  /// Настройки службы для окна «Настройки»; `nil` — ещё не получены.
  public private(set) var serviceSettings: ServiceSettings?
  /// Задание, у которого открыто окно «Имена спикеров».
  public var speakersJob: Job?

  /// Уведомление службы `alert`.
  @ObservationIgnored public var onAlert: ((Alert) -> Void)?
  /// Пачка готовых заданий: одно сводное уведомление.
  @ObservationIgnored public var onJobsDone: (([Job]) -> Void)?
  /// Открыть путь на стороне клиента (`open` возвращает путь, открывает приложение).
  @ObservationIgnored public var opener: ((String, OpenTarget) -> Void)?
  /// Положить текст в буфер обмена (путь к папке задания — отдать агенту).
  @ObservationIgnored public var copier: ((String) -> Void)?

  @ObservationIgnored private let client: ServiceClient
  @ObservationIgnored private let doneBatchDelay: Duration
  @ObservationIgnored private var pump: Task<Void, Never>?
  @ObservationIgnored private var pendingDone: [Job] = []
  @ObservationIgnored private var flushTask: Task<Void, Never>?
  @ObservationIgnored private var lastProbe: String?
  @ObservationIgnored private let now: @Sendable () -> Date
  @ObservationIgnored private var spaceAskedAt: Date?
  @ObservationIgnored private var spaceInFlight = false
  /// Служба не умеет `krisp_space` или у неё нет моста: не спрашиваем, пока она не переподключится.
  @ObservationIgnored private var spaceUnavailable = false
  @ObservationIgnored private var bootstrapTask: Task<Void, Never>?
  /// Когда пользователь в последний раз нажал «Проверить сейчас» (для ограничения частоты).
  public private(set) var krispProbeAskedAt: Date?
  public private(set) var krispProbing = false
  /// Идёт «Проверить вход» в YouTube.
  public private(set) var youtubeChecking = false
  /// Что мы сами поставили из-за энергии: на переподключении сверяем с очередью.
  @ObservationIgnored private var energyApplied: PauseReason?
  @ObservationIgnored private var energy = EnergyPolicy()

  public init(
    client: ServiceClient, doneBatchDelay: Duration = .seconds(3),
    now: @escaping @Sendable () -> Date = { Date() }
  ) {
    self.client = client
    self.doneBatchDelay = doneBatchDelay
    self.now = now
  }

  private func updateIconState() {
    let new = MediaTranscribeKit.iconState(
      connected: connection == .connected, queue: queue, jobs: jobs)
    if new != iconState { iconState = new }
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
    bootstrapTask?.cancel()
    pump?.cancel()
    pump = nil
  }

  /// Окно открыли или Mac проснулся: не ждём очередной паузы, переподключаемся сразу.
  public func reconnectNow() { client.reconnectNow() }

  // MARK: События

  private func handle(_ event: ClientEvent) {
    switch event {
    case .connected(let version, let caps):
      connection = .connected
      serviceVersion = version
      serviceCaps = Set(caps)
      spaceUnavailable = false
      spaceAskedAt = nil  // подключение — повод спросить место заново, даже если недавно был сбой
      lastError = nil
      lastErrorDetail = nil
      // Быстрый повторный `connected`: прежний bootstrap уже не нужен.
      bootstrapTask?.cancel()
      bootstrapTask = Task { await self.bootstrap() }
    case .disconnected:
      if connection != .disconnected {
        connection = .disconnected
      }
      bootstrapTask?.cancel()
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
    case .jobRemoved(let id): jobs.removeAll { $0.id == id }
    case .queueUpdated(let queue): apply(queue: queue)
    case .alert(let alert):
      let title = alert.job.flatMap { id in jobs.first { $0.id == id }?.title }
      // О новой версии окно говорит своей строкой с кнопкой «Обновить» — в ленте тревог она не нужна.
      if alert.code != "UPDATE" {
        alertFeed.add(alert, jobTitle: title, visibleJobIDs: Set(visibleJobs.map(\.id)))
      }
      onAlert?(alert)
    case .unknown: break
    }
  }

  /// После `hello`: подписка, затем снимок. Подписка первой — между снимком и событиями нет дыры.
  private func bootstrap() async {
    do {
      try await client.request("subscribe")
      let status: StatusResult = try await client.request("status").decoded()
      try Task.checkCancellation()
      apply(queue: status.queue)
      apply(snapshot: status.jobs)
      lastError = nil
      lastErrorDetail = nil
      await refreshKrispSpaceIfStale()
    } catch is CancellationError {
      return
    } catch {
      if !Task.isCancelled { report(error) }
    }
  }

  private func apply(queue: Queue) {
    let probeChanged = queue.krisp.lastProbe != lastProbe
    lastProbe = queue.krisp.lastProbe
    self.queue = queue
    alertFeed.resolve(activePauseReasons: queue.pauseReasons)
    syncEnergy()
    if probeChanged && connection == .connected && !spaceUnavailable {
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
    await add(target: target, options: AddOptions(frames: frames, every: every))
  }

  /// Добавить ссылку или файл с настройками из формы.
  public func add(target: String, options: AddOptions) async -> Bool {
    let trimmed = normalizedTarget(target)
    guard !trimmed.isEmpty else { return false }
    do {
      let result: AddResult = try await client.request(
        "add", addArgs(target: trimmed, options: options, caps: serviceCaps)
      ).decoded()
      lastError = nil
      lastErrorDetail = nil
      alreadyDone = nil
      if let already = result.already {
        // Задание не поставлено: служба нашла запись в реестре. Решение — за человеком («Заново»).
        lastNotice = nil
        alreadyDone = AlreadyDoneNotice(target: trimmed, options: options, match: already)
        return true
      }
      guard let job = result.job else { return false }
      lastNotice = result.existing ? "Уже в списке: \(job.title)" : nil
      upsert(job)
      return true
    } catch ClientError.timeout {
      // Запись могла успеть встать в список: не говорим «не вышло», а просим посмотреть.
      lastError = addTimeoutText
      lastErrorDetail = String(describing: ClientError.timeout)
      return false
    } catch {
      report(error)
      return false
    }
  }

  /// «Расшифровать заново»: та же запись ещё раз, прежняя расшифровка остаётся в папке.
  public func transcribeAgain(job: Job) async -> Bool {
    let target = job.source ?? job.url ?? ""
    guard !target.isEmpty else { return false }
    return await add(
      target: target,
      options: AddOptions(frames: FramesMode(rawValue: job.frames) ?? .slides, again: true))
  }

  /// «Открыть» у строки «Уже расшифровано»: папка с прежней расшифровкой.
  public func openAlreadyDone() {
    guard let dir = alreadyDone?.match.outDir else { return }
    opener?(dir, .folder)
  }

  /// «Заново» у строки «Уже расшифровано»: та же запись с `again`, прежняя расшифровка остаётся в папке.
  @discardableResult
  public func addAlreadyDoneAgain() async -> Bool {
    guard let notice = alreadyDone else { return false }
    var options = notice.options
    options.again = true
    return await add(target: notice.target, options: options)
  }

  /// Убрать строку «Уже расшифровано».
  public func dismissAlreadyDone() { alreadyDone = nil }

  /// Решение по заданию, которое ждёт из-за похожей записи: `proceed` — всё равно расшифровать, иначе отменить.
  public func decide(job: Job, proceed: Bool) async {
    await simple(
      "decide", ["job": .int(job.id), "action": .string(proceed ? "continue" : "cancel")])
  }

  // MARK: Проба Krisp

  /// «Проверить сейчас»: проба моста на тестовой встрече, не чаще раза в 5 минут.
  /// Возвращает `false`, если пропущена (рано, уже идёт, нет связи) или служба вернула ошибку.
  @discardableResult
  public func probeKrispNow() async -> Bool {
    guard connection == .connected, !krispProbing, !(queue?.krisp.notConfigured ?? false),
      krispProbeAllowed(last: krispProbeAskedAt, now: now())
    else { return false }
    krispProbing = true
    krispProbeAskedAt = now()
    defer { krispProbing = false }
    do {
      let status: KrispStatus = try await client.request("krisp_probe").decoded()
      queue?.krisp = status
      lastError = nil
      lastErrorDetail = nil
      spaceUnavailable = false
      await refreshKrispSpace()
      return status.ok
    } catch {
      report(error)
      return false
    }
  }

  // MARK: Вход в YouTube

  /// «Проверить вход»: служба спрашивает мост сразу, не ждёт получасового срока.
  /// Сбой моста — не ошибка действия: служба отвечает `logged_in: null` и причиной, они попадают в строку меню.
  /// Профиль youtube закрыт — служба сама открывает его (до ~25 с); ход виден по `queue.youtube.busy`.
  /// Итог всегда со временем проверки: и когда служба не ответила, строка меняется.
  public func checkYouTubeLogin() async {
    guard connection == .connected, !youtubeChecking else { return }
    youtubeChecking = true
    defer { youtubeChecking = false }
    do {
      var status: YouTubeStatus = try await client.request("youtube_login", timeout: .seconds(60))
        .decoded()
      status.checked = ISO8601DateFormatter().string(from: now())
      status.busy = nil
      queue?.youtube = status
    } catch {
      report(error)
      queue?.youtube = YouTubeStatus(
        loggedIn: nil, reason: youtubeNoAnswerReason,
        checked: ISO8601DateFormatter().string(from: now()))
    }
  }

  // MARK: Настройки службы

  /// Прочитать настройки службы; при сбое `serviceSettings` не меняется.
  public func loadServiceSettings() async {
    guard connection == .connected else { return }
    if let loaded: ServiceSettings = try? await client.request("settings_get").decoded() {
      serviceSettings = loaded
    }
  }

  /// Сохранить дополнительные сайты. Возвращает текст ошибки для окна или `nil`, если всё записано.
  public func saveExtraHosts(_ hosts: [String]) async -> String? {
    await saveSetting("extra_hosts", .array(hosts.map { JSONValue.string($0) }))
  }

  /// Сохранить общие термины (`hotwords`); пустой список убирает их. Ошибка — текст для окна.
  public func saveHotwords(_ terms: [String]) async -> String? {
    await saveSetting(
      "hotwords", terms.isEmpty ? .null : .array(terms.map { JSONValue.string($0) }))
  }

  /// Сохранить предел места в Krisp; `nil` — вернуть значение по умолчанию.
  public func saveKrispLimit(bytes: Int?) async -> String? {
    let error = await saveSetting("krisp_limit_bytes", bytes.map { JSONValue.int($0) } ?? .null)
    if error == nil {
      spaceUnavailable = false
      await refreshKrispSpace()
    }
    return error
  }

  /// Сохранить настройку движка (`engine`, `krisp_failure`, `local_model`; ADR 0009). Ошибка — текст для окна.
  public func saveEngineSetting(_ key: String, _ value: String) async -> String? {
    await saveSetting(key, .string(value))
  }

  /// Проверять ли новые версии раз в сутки (`update_check`).
  public func saveUpdateCheck(_ on: Bool) async -> String? {
    await saveSetting("update_check", .bool(on))
  }

  private func saveSetting(_ key: String, _ value: JSONValue) async -> String? {
    do {
      _ = try await client.request("settings_set", ["key": .string(key), "value": value])
      await loadServiceSettings()
      return nil
    } catch let e as ServiceError {
      return e.code == "BAD_REQUEST" && !e.message.isEmpty
        ? e.message : humanError(code: e.code, message: e.message)
    } catch let e as ClientError {
      return clientErrorText(e)
    } catch {
      return "Не удалось сохранить настройку"
    }
  }

  // MARK: Спикеры

  /// Список спикеров готового задания; `nil` — служба не ответила (причина в `lastError`).
  public func loadSpeakers(job: Job) async -> [SpeakerEntry]? {
    await speakersCall(["job": .int(job.id)])
  }

  /// Записать имена; `nil` — не вышло. В ответе — новые подписи.
  public func saveSpeakers(job: Job, names: [String: String]) async -> [SpeakerEntry]? {
    guard !names.isEmpty else { return await loadSpeakers(job: job) }
    return await speakersCall([
      "job": .int(job.id), "names": .object(names.mapValues { JSONValue.string($0) }),
    ])
  }

  private func speakersCall(_ args: [String: JSONValue]) async -> [SpeakerEntry]? {
    do {
      let result: SpeakersResult = try await client.request("speakers", .object(args)).decoded()
      lastError = nil
      lastErrorDetail = nil
      return speakerEntries(result.speakers)
    } catch {
      report(error)
      return nil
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

  /// Кнопка «Обновить»: служба запускает `media-transcribe update` отдельной задачей; приложение в конце
  /// перезапустится.
  public func startUpdate() async {
    guard supports(ServiceCap.update) else { return }
    await simple("update", .object([:]))
  }

  /// Кнопка «Скрыть» у тревоги в окне меню.
  public func dismissAlert(id: Int) { alertFeed.dismiss(id: id) }

  public func pauseQueue() async { await simple("pause", ["reason": .string("user")]) }

  /// Кнопка «Продолжить» у очереди: без `reason` служба снимает все причины (ручное решение).
  /// Энергопаузу, которую человек снял сам, приложение снова не ставит, пока энергосостояние не сменится.
  public func resumeQueue() async {
    energy.manualResume()  // до запроса: служба пришлёт queue.updated раньше ответа
    await simple("resume", [:])
  }

  /// «Продолжить всё равно» у паузы из-за энергосбережения: снимает только её, остальные причины остаются.
  public func resumeDespiteEnergy() async {
    energy.manualResume()
    await simple("resume", ["reason": .string(PauseReason.power.rawValue)])
  }

  public func pause(job: Job) async { await simple("pause", ["job": .int(job.id)]) }
  public func resume(job: Job) async { await simple("resume", ["job": .int(job.id)]) }
  public func retry(job: Job) async { await simple("retry", ["job": .int(job.id)]) }

  /// Отмена: файлы шагов удаляются (пользователя об этом предупреждает окно до вызова).
  public func cancel(job: Job) async {
    await simple("cancel", ["job": .int(job.id), "delete_files": .bool(true)])
  }

  /// «Убрать из списка»: задание и его запись в службе уходят, папка с расшифровкой остаётся.
  public func forget(job: Job) async {
    do {
      try await client.request("forget", ["job": .int(job.id)])
      jobs.removeAll { $0.id == job.id }
      lastError = nil
      lastErrorDetail = nil
    } catch let error as ServiceError where error.code == "BAD_REQUEST" {
      lastError = forgetRefusedText
      lastErrorDetail = errorDetail(code: error.code, message: error.message)
    } catch {
      report(error)
    }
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

  /// Путь к папке задания — в буфер обмена (тот же `open` службы, без Finder). `true` — скопировано.
  @discardableResult
  public func copyFolderPath(job: Job) async -> Bool {
    do {
      let result: OpenResult = try await client.request(
        "open", ["job": .int(job.id), "what": .string("folder")]
      ).decoded()
      lastError = nil
      lastErrorDetail = nil
      copier?(result.path)
      return true
    } catch {
      report(error)
      return false
    }
  }

  /// «Все расшифровки»: открыть папку с результатами; путь — от службы.
  public func openResultsFolder(home: String = NSHomeDirectory()) {
    opener?(resultsFolderPath(serviceOutDir: queue?.outDir, home: home), .results)
  }

  /// Подключились или открыли окно меню: место (кэш службы) спрашиваем не чаще раза в 5 минут.
  /// После сбоя не повторяем сами — только при следующем открытии; `UNSUPPORTED` и `NO_BRIDGE` — вовсе нет.
  public func refreshKrispSpaceIfStale() async {
    guard connection == .connected, !spaceUnavailable else { return }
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
      Self.log.info(
        "krisp_space: ответ за \(self.now().timeIntervalSince(started), format: .fixed(precision: 1)) с"
      )
    } catch {
      let failure = serviceError(from: error)
      Self.log.error(
        "krisp_space не получилось: \(errorDetail(code: failure.code, message: failure.message), privacy: .public) [\(String(describing: error), privacy: .public)]"
      )
      krispSpaceError = failure
      if krispSpaceFailureIsFinal(code: failure.code) { spaceUnavailable = true }
    }
  }

  // MARK: Энергия

  /// Приложение сообщило, какая энергетическая пауза нужна сейчас (`desiredEnergyPause`).
  public func setEnergy(desired: PauseReason?) {
    energy.setDesired(desired)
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
    let actions = energyActions(applied: energyApplied, desired: energy.effective)
    guard !actions.isEmpty else { return }
    energyApplied = energy.effective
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
