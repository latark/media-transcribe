import Foundation
import Testing

@testable import MediaTranscribeKit

private nonisolated final class Flag: @unchecked Sendable {
  private let lock = NSLock()
  private var flag = false
  var value: Bool {
    get { lock.withLock { flag } }
    set { lock.withLock { flag = newValue } }
  }
}

private func count(_ server: FakeServer, _ op: String) -> Int {
  server.receivedRequests.filter { $0.op == op }.count
}

/// `hello` с возможностями службы.
private func helloWithCaps(_ caps: String) -> @Sendable (FakeServer.Request) -> [String] {
  { r in
    r.op == "hello"
      ? [FakeServer.ok(r.id, #"{"v":1,"min_v":1,"server":"0.2.0-test","caps":\#(caps)}"#)]
      : FakeServer.defaultHandler(r)
  }
}

// MARK: - 1. Несовпадение версий

@Suite("Версии не совпадают", .serialized)
struct VersionMismatchTests {
  @Test func mismatchStaysOnScreenAndRetriesRarely() async {
    let fixed = Flag()
    let server = FakeServer { r in
      if r.op == "hello", !fixed.value {
        return [FakeServer.fail(r.id, code: "VERSION", message: "нужна версия 2")]
      }
      return FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .versionMismatch("нужна версия 2") })
    // Служба уже спрашивалась второй раз, а экран прежний: «отключено» его не затёрло.
    #expect(await waitUntil { count(server, "hello") >= 3 })
    #expect(model.connection == .versionMismatch("нужна версия 2"))
    #expect(model.iconState == .needsHelp)
    // Службу обновили — приложение само переподключается.
    fixed.value = true
    #expect(await waitUntil { model.connection == .connected })
  }

  @Test func mismatchRetryIsSlowNotBackoff() async {
    let server = FakeServer { r in
      [FakeServer.fail(r.id, code: "VERSION", message: "v")]
    }
    server.start()
    defer { server.stop() }
    // Обычная пауза 50 мс, а при несовпадении — 600 мс: за секунду попыток немного.
    let client = ServiceClient(
      socketPath: server.path, backoff: Backoff(initial: 0.05, maximum: 0.05),
      requestTimeout: .seconds(2), versionRetry: .milliseconds(600))
    let model = AppModel(client: client)
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { count(server, "hello") >= 1 })
    try? await Task.sleep(for: .milliseconds(900))
    #expect(count(server, "hello") <= 3)
  }

  @Test func serviceGoneAfterMismatchShowsDisconnected() async {
    let server = FakeServer { r in [FakeServer.fail(r.id, code: "VERSION", message: "v")] }
    server.start()
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .versionMismatch("v") })
    server.stop()  // сокета больше нет
    #expect(await waitUntil { model.connection == .disconnected })
  }
}

// MARK: - 2. Разбор

@Suite("Нестрогий разбор")
struct LenientDecodingTests {
  @Test func jobNeedsOnlyId() throws {
    let job = try JSONDecoder().decode(Job.self, from: Data(#"{"id":5}"#.utf8))
    #expect(job == Job(id: 5))
  }

  @Test func wrongTypedOptionalFieldsFallBackToDefaults() throws {
    let json = #"{"id":5,"title":"Л","attempt":"два","step_progress":"x","error":{"code":1}}"#
    let job = try JSONDecoder().decode(Job.self, from: Data(json.utf8))
    #expect(job.title == "Л" && job.attempt == 0 && job.stepProgress == nil && job.error == nil)
  }

  @Test func jobWithoutIdIsRejected() {
    #expect(throws: DecodingError.self) {
      try JSONDecoder().decode(Job.self, from: Data(#"{"title":"Л"}"#.utf8))
    }
  }

  @Test func brokenJobIsSkippedOthersStay() throws {
    let json = """
      {"queue":\(Fixtures.queue()),"jobs":[\(Fixtures.job(id: 1, state: "done")),\
      {"title":"без номера"},"строка",null,\(Fixtures.job(id: 2, state: "queued"))]}
      """
    let status = try JSONDecoder().decode(StatusResult.self, from: Data(json.utf8))
    #expect(status.jobs.map(\.id) == [1, 2])
  }

  @Test func statusWithoutJobsIsEmptyList() throws {
    let json = #"{"queue":\#(Fixtures.queue())}"#
    #expect(try JSONDecoder().decode(StatusResult.self, from: Data(json.utf8)).jobs.isEmpty)
  }

  @Test func garbageLineIsSkippedAndConnectionLives() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.count == 1 })
    server.push("{это не json")
    server.push(#"{"event":"job.updated","data":{"title":"без номера"}}"#)  // битое событие
    server.push(#"{"event":"job.updated","data":\#(Fixtures.job(id: 9, state: "queued"))}"#)
    #expect(await waitUntil { model.jobs.contains { $0.id == 9 } })
    #expect(model.connection == .connected)
  }

  @Test func brokenJobInStatusDoesNotBreakBootstrap() async {
    let server = FakeServer { r in
      r.op == "status"
        ? [
          FakeServer.ok(
            r.id,
            #"{"queue":\#(Fixtures.queue()),"jobs":[{"x":1},\#(Fixtures.job(id: 4, state: "done"))]}"#
          )
        ] : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.map(\.id) == [4] })
    #expect(model.lastError == nil)
  }
}

// MARK: - 3. Возможности службы

@Suite("Возможности службы (caps)", .serialized)
struct CapsTests {
  @Test func capsAndVersionAreStored() async {
    let server = FakeServer(handler: helloWithCaps(#"["check","decide","lang"]"#))
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    #expect(model.serviceCaps == ["check", "decide", "lang"])
    #expect(model.serviceVersion == "0.2.0-test")
  }

  @Test func checkIsSentOnlyWhenServiceCanDoIt() async {
    let server = FakeServer(handler: helloWithCaps(#"["check"]"#))
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    #expect(await model.add(target: "https://example.com/v", frames: .slides))
    #expect(server.receivedRequests.last { $0.op == "add" }?.args["check"] == .bool(true))
  }

  @Test func oldServiceWithoutCapsWorksAsBefore() async {
    let server = FakeServer()  // hello без caps
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    #expect(model.serviceCaps.isEmpty)
    #expect(await model.add(target: "https://example.com/v", frames: .slides))
    #expect(server.receivedRequests.last { $0.op == "add" }?.args["check"] == nil)
    #expect(model.alreadyDone == nil && model.lastError == nil)
  }

  @Test func capsOfNonStringsAreIgnored() async {
    let server = FakeServer(handler: helloWithCaps(#"["check",5,null]"#))
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    #expect(model.serviceCaps == ["check"])
  }
}

// MARK: - 4. Место в Krisp без повторов

@Suite("Место в Krisp: без вечного повтора", .serialized)
struct SpaceNoRetryTests {
  private nonisolated final class Clock: @unchecked Sendable {
    private let lock = NSLock()
    private var value = Date(timeIntervalSince1970: 1_000_000)
    var now: Date { lock.withLock { value } }
    func advance(_ s: TimeInterval) { lock.withLock { value.addTimeInterval(s) } }
  }

  private func failingServer(code: String, failing: Flag) -> FakeServer {
    FakeServer { r in
      if r.op == "krisp_space", failing.value {
        return [FakeServer.fail(r.id, code: code, message: "m")]
      }
      return FakeServer.defaultHandler(r)
    }
  }

  @Test func transientFailureIsNotRepeatedByItself() async {
    let failing = Flag()
    failing.value = true
    let server = failingServer(code: "INTERNAL", failing: failing)
    server.start()
    defer { server.stop() }
    let clock = Clock()
    let model = AppModel(client: makeClient(server), now: { clock.now })
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.krispSpaceError?.code == "INTERNAL" })
    try? await Task.sleep(for: .milliseconds(400))
    #expect(count(server, "krisp_space") == 1)  // сам не повторяет
    // Окно открыли сразу — рано (меньше минуты), позже — спрашиваем.
    await model.refreshKrispSpaceIfStale()
    #expect(count(server, "krisp_space") == 1)
    clock.advance(61)
    failing.value = false
    await model.refreshKrispSpaceIfStale()
    #expect(count(server, "krisp_space") == 2)
    #expect(model.krispSpace != nil && model.krispSpaceError == nil)
  }

  @Test func unsupportedAndNoBridgeAreNeverRepeated() async {
    for code in ["UNSUPPORTED", "NO_BRIDGE"] {
      let failing = Flag()
      failing.value = true
      let server = failingServer(code: code, failing: failing)
      server.start()
      let clock = Clock()
      let model = AppModel(client: makeClient(server), now: { clock.now })
      model.start()
      #expect(await waitUntil { model.krispSpaceError?.code == code }, "\(code)")
      clock.advance(3600)
      await model.refreshKrispSpaceIfStale()
      await model.refreshKrispSpaceIfStale()
      #expect(count(server, "krisp_space") == 1, "\(code)")
      model.stop()
      server.stop()
    }
  }

  @Test func reconnectAsksAgainAfterFinalFailure() async {
    let failing = Flag()
    failing.value = true
    let server = failingServer(code: "UNSUPPORTED", failing: failing)
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.krispSpaceError?.code == "UNSUPPORTED" })
    failing.value = false  // службу обновили и перезапустили
    server.dropConnections()
    #expect(await waitUntil { model.krispSpace != nil })
  }

  @Test func refreshDueAfterFailureIsMinute() {
    let t0 = Date(timeIntervalSince1970: 1000)
    #expect(!krispSpaceRefreshDue(last: t0, failed: true, now: t0.addingTimeInterval(59)))
    #expect(krispSpaceRefreshDue(last: t0, failed: true, now: t0.addingTimeInterval(60)))
    #expect(krispSpaceFailureIsFinal(code: "UNSUPPORTED"))
    #expect(krispSpaceFailureIsFinal(code: "NO_BRIDGE"))
    #expect(!krispSpaceFailureIsFinal(code: "INTERNAL"))
  }
}

// MARK: - 5, 6, 8, 11. Значок, переподключение, ошибки, bootstrap

@Suite("Модель: значок, переподключение, ошибки", .serialized)
struct ModelBehaviourTests {
  @Test func iconStateFollowsQueueAndConnection() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    #expect(model.iconState == .needsHelp)  // ещё не подключились
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.iconState == .working })
    server.push(
      #"{"event":"queue.updated","data":\#(Fixtures.queue(running: 0, queued: 0))}"#)
    #expect(await waitUntil { model.iconState == .idle })
    server.push(#"{"event":"job.updated","data":\#(Fixtures.job(id: 1, state: "dead"))}"#)
    #expect(await waitUntil { model.iconState == .needsHelp })
  }

  @Test func reconnectNowInterruptsLongPause() async {
    let server = FakeServer()  // сокета ещё нет
    let client = ServiceClient(
      socketPath: server.path, backoff: Backoff(initial: 30, maximum: 30),
      requestTimeout: .seconds(2))
    let model = AppModel(client: client)
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .disconnected })
    server.start()
    defer { server.stop() }
    try? await Task.sleep(for: .milliseconds(300))
    #expect(model.connection == .disconnected)  // ждёт 30 с
    model.reconnectNow()
    #expect(await waitUntil { model.connection == .connected })
  }

  @Test func lastErrorClearsOnConnectAndBootstrap() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    model.lastError = "старая ошибка"
    model.lastErrorDetail = "x"
    server.dropConnections()
    #expect(await waitUntil { server.receivedRequests.filter { $0.op == "status" }.count == 2 })
    #expect(await waitUntil { model.lastError == nil })
    #expect(model.lastErrorDetail == nil)
  }

  @Test func addTimeoutSaysCheckTheList() async {
    let server = FakeServer { r in r.op == "add" ? [] : FakeServer.defaultHandler(r) }
    server.start()
    defer { server.stop() }
    let client = ServiceClient(
      socketPath: server.path, backoff: Backoff(initial: 0.05, maximum: 0.2),
      requestTimeout: .milliseconds(300))
    let model = AppModel(client: client)
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    #expect(await model.add(target: "https://example.com/v", frames: .slides) == false)
    #expect(model.lastError == "Служба не ответила — проверьте список")
  }

  @Test func quickSecondConnectedRunsOneBootstrapAtATime() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected && model.jobs.count == 1 })
    server.dropConnections()
    #expect(await waitUntil { count(server, "status") == 2 })
    // Снимок не задвоился и список не испорчен.
    #expect(model.jobs.map(\.id) == [1])
  }
}

// MARK: - Тексты и уведомления

@Suite("Тексты для VoiceOver, версия, уведомления")
struct SmallTextsTests {
  @Test func actionLabelHasJobName() {
    let job = Job(id: 1, title: "Лекция 1")
    #expect(jobActionLabel("Открыть расшифровку", job: job) == "Открыть расшифровку: Лекция 1")
    let byUrl = Job(id: 2, url: "https://example.com/v")
    #expect(jobActionLabel("Отменить задание", job: byUrl).hasSuffix("https://example.com/v"))
    #expect(jobActionLabel("Отменить задание", job: Job(id: 3)) == "Отменить задание")
  }

  @Test func serviceVersionLine() {
    #expect(serviceVersionText("0.2.0") == "Версия службы: 0.2.0")
    #expect(serviceVersionText(nil) == "Версия службы: неизвестна")
    #expect(serviceVersionText("") == "Версия службы: неизвестна")
  }

  @Test func doneNotificationOpensResultFolder() {
    let one = doneSummary([Job(id: 1, title: "Л", outDir: "/r/Лекция")])
    #expect(one?.openPath == "/r/Лекция")
    let same = doneSummary([Job(id: 1, outDir: "/r/a"), Job(id: 2, outDir: "/r/b")])
    #expect(same?.openPath == "/r")
    let apart = doneSummary([Job(id: 1, outDir: "/r/a"), Job(id: 2, outDir: "/x/b")])
    #expect(apart?.openPath == nil)
    #expect(doneSummary([Job(id: 1)])?.openPath == nil)
    #expect(
      doneSummary([Job(id: 1, outDir: "/r/a"), Job(id: 2)])?.openPath == nil)
  }

  @Test func addTimeoutTextIsExact() {
    #expect(addTimeoutText == "Служба не ответила — проверьте список")
  }
}
