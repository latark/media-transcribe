import Foundation
import Testing

@testable import MediaTranscribeKit

/// Ждёт условия до `seconds`; тест падает по таймауту, а не висит.
func waitUntil(
  _ seconds: Double = 5, _ what: String = "условие", _ condition: () -> Bool
) async -> Bool {
  let deadline = Date().addingTimeInterval(seconds)
  while Date() < deadline {
    if condition() { return true }
    try? await Task.sleep(for: .milliseconds(20))
  }
  return condition()
}

@MainActor func makeClient(_ server: FakeServer) -> ServiceClient {
  ServiceClient(
    socketPath: server.path, backoff: Backoff(initial: 0.05, maximum: 0.2),
    requestTimeout: .seconds(2), versionRetry: .milliseconds(150))
}

@Suite("Клиент против поддельного сервера", .serialized)
struct ClientTests {
  @Test func helloThenRequestResponse() async throws {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let client = makeClient(server)
    client.start()
    defer { client.stop() }

    var it = client.events.makeAsyncIterator()
    let first = await it.next()
    #expect(first == .connected(serverVersion: "0.1.0-test"))

    let result = try await client.request("add", ["target": .string("https://example.com/v7")])
    let add: AddResult = try result.decoded()
    #expect(add.job?.id == 7 && !add.existing)

    let ops = server.receivedRequests.map(\.op)
    #expect(ops == ["hello", "add"])  // hello — первым
    #expect(server.receivedRequests[0].args["v"] == .int(1))
    #expect(server.receivedRequests[0].args["client"]?.stringValue == "bar")
    #expect(server.receivedRequests[1].args["target"]?.stringValue == "https://example.com/v7")
  }

  @Test func errorResponseThrowsServiceError() async throws {
    let server = FakeServer { r in
      r.op == "hello"
        ? FakeServer.defaultHandler(r)
        : [FakeServer.fail(r.id, code: "NOT_ALLOWED", message: "площадка не в списке")]
    }
    server.start()
    defer { server.stop() }
    let client = makeClient(server)
    client.start()
    defer { client.stop() }
    var it = client.events.makeAsyncIterator()
    _ = await it.next()
    await #expect(throws: ServiceError(code: "NOT_ALLOWED", message: "площадка не в списке")) {
      try await client.request("add", ["target": .string("https://bad.example")])
    }
  }

  @Test func requestBeforeConnectionFails() async {
    let server = FakeServer()  // не запущен
    let client = makeClient(server)
    await #expect(throws: ClientError.notConnected) { try await client.request("status") }
    server.stop()
  }

  @Test func timeoutWhenServerIsSilent() async throws {
    let server = FakeServer { r in r.op == "hello" ? FakeServer.defaultHandler(r) : [] }
    server.start()
    defer { server.stop() }
    let client = ServiceClient(
      socketPath: server.path, backoff: Backoff(initial: 0.05, maximum: 0.2),
      requestTimeout: .milliseconds(200))
    client.start()
    defer { client.stop() }
    var it = client.events.makeAsyncIterator()
    _ = await it.next()
    await #expect(throws: ClientError.timeout) { try await client.request("status") }
  }

  @Test func versionMismatchReported() async {
    let server = FakeServer { r in
      [FakeServer.fail(r.id, code: "VERSION", message: "нужна версия 2")]
    }
    server.start()
    defer { server.stop() }
    let client = makeClient(server)
    client.start()
    defer { client.stop() }
    var it = client.events.makeAsyncIterator()
    var got: ClientEvent?
    for _ in 0..<5 {
      let e = await it.next()
      if case .versionMismatch = e {
        got = e
        break
      }
    }
    #expect(got == .versionMismatch("нужна версия 2"))
  }

  @Test func serviceAppearsLaterThenConnects() async {
    let server = FakeServer()
    let client = makeClient(server)
    client.start()
    defer { client.stop() }
    var it = client.events.makeAsyncIterator()
    #expect(await it.next() == .disconnected)  // сокета ещё нет
    server.start()
    defer { server.stop() }
    var connected = false
    for _ in 0..<20 {
      if case .connected = await it.next() {
        connected = true
        break
      }
    }
    #expect(connected)
  }

  @Test func dropTriggersReconnect() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let client = makeClient(server)
    client.start()
    defer { client.stop() }
    var it = client.events.makeAsyncIterator()
    #expect(await it.next() == .connected(serverVersion: "0.1.0-test"))
    server.dropConnections()
    #expect(await it.next() == .disconnected)
    #expect(await it.next() == .connected(serverVersion: "0.1.0-test"))
    #expect(server.receivedRequests.filter { $0.op == "hello" }.count == 2)
  }

  @Test func eventsArriveAfterSubscribeAndPartialLinesAreJoined() async throws {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let client = makeClient(server)
    client.start()
    defer { client.stop() }
    var it = client.events.makeAsyncIterator()
    _ = await it.next()
    try await client.request("subscribe")
    server.push(#"{"event":"job.updated","data":\#(Fixtures.job(id: 1, state: "audio"))}"#)
    guard case .server(.jobUpdated(let job))? = await it.next() else {
      Issue.record("нет job.updated")
      return
    }
    #expect(job.state == "audio")
  }
}

@Suite("Модель приложения против поддельного сервера", .serialized)
struct ModelTests {
  @Test func bootstrapSubscribesThenLoadsStatus() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(
      await waitUntil {
        model.connection == .connected && model.jobs.count == 1 && model.krispSpace != nil
      })
    let ops = server.receivedRequests.map(\.op)
    #expect(Array(ops.prefix(3)) == ["hello", "subscribe", "status"])  // подписка до снимка
    #expect(model.queue?.running == 1)
    #expect(model.iconState == .working)
  }

  @Test func jobUpdatedChangesModel() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.count == 1 })
    server.push(
      #"{"event":"job.updated","data":\#(Fixtures.job(id: 1, state: "words", progress: "0.5", label: "Слова"))}"#
    )
    #expect(await waitUntil { model.jobs.first?.state == "words" })
    #expect(model.jobs.first?.stepProgress == 0.5)
    server.push(#"{"event":"job.updated","data":\#(Fixtures.job(id: 2, state: "queued"))}"#)
    #expect(await waitUntil { model.jobs.count == 2 })
    #expect(model.jobs.map(\.id) == [2, 1])  // новые сверху
    server.push(
      #"{"event":"queue.updated","data":\#(Fixtures.queue(paused: true, reasons: #"["user"]"#, running: 0))}"#
    )
    #expect(await waitUntil { model.iconState == .paused })
  }

  @Test func addSendsFramesAndEvery() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    let ok = await model.add(target: " https://example.com/v ", frames: .interval, every: 20)
    #expect(ok)
    let add = server.receivedRequests.last { $0.op == "add" }
    #expect(add?.args["target"]?.stringValue == "https://example.com/v")
    #expect(add?.args["frames"]?.stringValue == "interval")
    #expect(add?.args["every"] == .int(20))
    #expect(model.jobs.contains { $0.id == 7 })
    let none = await model.add(target: "https://example.com/w", frames: .none, every: 20)
    #expect(none)
    #expect(server.receivedRequests.last { $0.op == "add" }?.args["every"] == nil)
  }

  @Test func addErrorShownNotThrown() async {
    let server = FakeServer { r in
      r.op == "add"
        ? [FakeServer.fail(r.id, code: "NOT_ALLOWED", message: "Эта площадка не поддерживается")]
        : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    #expect(await model.add(target: "https://bad.example", frames: .slides) == false)
    #expect(model.lastError == humanError(code: "NOT_ALLOWED"))
    #expect(model.lastErrorDetail == "NOT_ALLOWED: Эта площадка не поддерживается")
  }

  @Test func dropMarksDisconnectedThenRecovers() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected && model.jobs.count == 1 })
    server.dropConnections()
    #expect(await waitUntil { model.iconState == .needsHelp || model.connection == .connected })
    #expect(await waitUntil { model.connection == .connected })
    #expect(await waitUntil { server.receivedRequests.filter { $0.op == "subscribe" }.count == 2 })
  }

  @Test func serviceAbsentShowsDisconnected() async {
    let server = FakeServer()  // сокета нет
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .disconnected })
    #expect(model.iconState == .needsHelp)
    server.stop()
  }

  @Test func alertIsForwarded() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    var got: [Alert] = []
    model.onAlert = { got.append($0) }
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.count == 1 })
    server.push(
      #"{"event":"alert","data":{"level":"critical","code":"SHAPE","title":"Krisp","body":"форма"}}"#
    )
    #expect(await waitUntil { got.count == 1 })
    #expect(got.first?.code == "SHAPE")
    #expect(model.alertFeed.items.map(\.code) == ["SHAPE"])  // без задания — ещё и строкой в окне
    let id = model.alertFeed.items[0].id
    model.dismissAlert(id: id)
    #expect(model.alertFeed.items.isEmpty)
  }

  @Test func alertOfVisibleJobIsNotInFeed() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.count == 1 })
    server.push(
      #"{"event":"alert","data":{"level":"warning","code":"UNAVAILABLE","title":"Не получилось","body":"x","job":1}}"#
    )
    server.push(
      #"{"event":"alert","data":{"level":"warning","code":"NO_BRIDGE","title":"Не убрал встречи старого задания из Krisp","body":"x","job":77}}"#
    )
    #expect(await waitUntil { model.alertFeed.items.count == 1 })
    #expect(model.alertFeed.items[0].job == 77)
  }

  @Test func pauseAlertDisappearsWhenPauseIsLifted() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.queue != nil })
    server.push(
      #"{"event":"alert","data":{"level":"critical","code":"NO_BRIDGE","title":"Расшифровка на паузе: проба Krisp","body":"x"}}"#
    )
    #expect(await waitUntil { model.alertFeed.items.count == 1 })
    server.push(
      #"{"event":"queue.updated","data":\#(Fixtures.queue(paused: true, reasons: #"["NO_BRIDGE"]"#))}"#
    )
    #expect(await waitUntil { model.queue?.pauseReasons == ["NO_BRIDGE"] })
    #expect(model.alertFeed.items.count == 1)
    server.push(#"{"event":"queue.updated","data":\#(Fixtures.queue())}"#)
    #expect(await waitUntil { model.alertFeed.items.isEmpty })
  }

  @Test func doneJobsBatchIntoOneSummary() async {
    let server = FakeServer { r in
      r.op == "status"
        ? [
          FakeServer.ok(
            r.id,
            #"{"queue":\#(Fixtures.queue()),"jobs":[\#(Fixtures.job(id: 1, state: "words")),\#(Fixtures.job(id: 2, state: "words")),\#(Fixtures.job(id: 3, state: "done"))]}"#
          )
        ]
        : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server), doneBatchDelay: .milliseconds(150))
    var batches: [[Job]] = []
    model.onJobsDone = { batches.append($0) }
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.count == 3 })
    // Уже готовое задание из первого снимка не считается новым.
    server.push(#"{"event":"job.updated","data":\#(Fixtures.job(id: 1, state: "done"))}"#)
    server.push(#"{"event":"job.updated","data":\#(Fixtures.job(id: 2, state: "done"))}"#)
    #expect(await waitUntil { !batches.isEmpty })
    try? await Task.sleep(for: .milliseconds(400))
    #expect(batches.count == 1)
    #expect(batches.first?.map(\.id) == [1, 2])
  }

  @Test func energyPausesAndResumesWithSameReason() async {
    // Служба как настоящая: после pause/resume присылает queue.updated с причинами.
    let server = FakeServer { r in
      func queueEvent(_ reasons: String) -> String {
        #"{"event":"queue.updated","data":\#(Fixtures.queue(paused: reasons != "[]", reasons: reasons))}"#
      }
      switch r.op {
      case "pause":
        let reason = r.args["reason"]?.stringValue ?? "user"
        return [FakeServer.ok(r.id), queueEvent(#"["\#(reason)"]"#)]
      case "resume": return [FakeServer.ok(r.id), queueEvent("[]")]
      default: return FakeServer.defaultHandler(r)
      }
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.queue != nil })
    model.setEnergy(desired: .power)
    #expect(await waitUntil { server.receivedRequests.contains { $0.op == "pause" } })
    let pause = server.receivedRequests.last { $0.op == "pause" }
    #expect(pause?.args["reason"]?.stringValue == "power")
    #expect(pause?.args["job"] == nil)
    model.setEnergy(desired: nil)
    #expect(await waitUntil { server.receivedRequests.contains { $0.op == "resume" } })
    #expect(
      server.receivedRequests.last { $0.op == "resume" }?.args["reason"]?.stringValue == "power")
  }

  private func energyServer() -> FakeServer {
    FakeServer { r in
      func queueEvent(_ reasons: String) -> String {
        #"{"event":"queue.updated","data":\#(Fixtures.queue(paused: reasons != "[]", reasons: reasons))}"#
      }
      switch r.op {
      case "pause":
        let reason = r.args["reason"]?.stringValue ?? "user"
        return [FakeServer.ok(r.id), queueEvent(#"["\#(reason)"]"#)]
      case "resume": return [FakeServer.ok(r.id), queueEvent("[]")]
      default: return FakeServer.defaultHandler(r)
      }
    }
  }

  private func pauses(_ server: FakeServer) -> Int {
    server.receivedRequests.filter { $0.op == "pause" }.count
  }

  @Test func manualResumeKeepsPowerPauseOff() async {
    let server = energyServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.queue != nil })
    model.setEnergy(desired: .power)
    #expect(await waitUntil { pauses(server) == 1 })
    #expect(await waitUntil { model.queue?.pauseReasons == ["power"] })
    await model.resumeQueue()
    #expect(await waitUntil { model.queue?.pauseReasons == [] })
    try? await Task.sleep(for: .milliseconds(300))
    #expect(pauses(server) == 1)  // сняли вручную — энергия паузу не возвращает
    model.setEnergy(desired: .power)  // то же состояние ещё раз
    try? await Task.sleep(for: .milliseconds(200))
    #expect(pauses(server) == 1)
    model.setEnergy(desired: nil)
    model.setEnergy(desired: .power)  // энергосостояние сменилось и вернулось
    #expect(await waitUntil { pauses(server) == 2 })
  }

  @Test func thermalPauseIsAlwaysReapplied() async {
    let server = energyServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.queue != nil })
    model.setEnergy(desired: .thermal)
    #expect(await waitUntil { model.queue?.pauseReasons == ["thermal"] })
    await model.resumeQueue()
    #expect(await waitUntil { pauses(server) == 2 })
    #expect(
      server.receivedRequests.last { $0.op == "pause" }?.args["reason"]?.stringValue == "thermal")
  }

  @Test func resumeDespiteEnergySendsOnlyThatReason() async {
    let server = energyServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.queue != nil })
    model.setEnergy(desired: .power)
    #expect(await waitUntil { model.queue?.pauseReasons == ["power"] })
    await model.resumeDespiteEnergy()
    let resume = server.receivedRequests.last { $0.op == "resume" }
    #expect(resume?.args["reason"]?.stringValue == "power")
    try? await Task.sleep(for: .milliseconds(300))
    #expect(pauses(server) == 1)
  }

  @Test func energyPauseIsReappliedAfterServiceRestart() async {
    // Служба перезапустилась и забыла нашу паузу: после переподключения ставим снова.
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.queue != nil })
    model.setEnergy(desired: .thermal)
    #expect(await waitUntil { server.receivedRequests.filter { $0.op == "pause" }.count == 1 })
    server.dropConnections()
    #expect(await waitUntil { server.receivedRequests.filter { $0.op == "pause" }.count == 2 })
    #expect(
      server.receivedRequests.last { $0.op == "pause" }?.args["reason"]?.stringValue == "thermal")
  }

  @Test func userActionsSendExpectedOps() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    var opened: [(String, OpenTarget)] = []
    model.opener = { opened.append(($0, $1)) }
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.count == 1 })
    let job = model.jobs[0]
    await model.cancel(job: job)
    await model.retry(job: job)
    await model.pauseQueue()
    await model.pause(job: job)
    let cancel = server.receivedRequests.last { $0.op == "cancel" }
    #expect(cancel?.args["delete_files"] == .bool(true) && cancel?.args["job"] == .int(1))
    #expect(server.receivedRequests.last { $0.op == "retry" }?.args["job"] == .int(1))
    let pauses = server.receivedRequests.filter { $0.op == "pause" }
    #expect(pauses[0].args["reason"]?.stringValue == "user" && pauses[0].args["job"] == nil)
    #expect(pauses[1].args["job"] == .int(1))
  }

  @Test func forgetSendsOpAndDropsJobFromList() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.count == 1 })
    await model.forget(job: model.jobs[0])
    #expect(server.receivedRequests.last { $0.op == "forget" }?.args["job"] == .int(1))
    #expect(model.jobs.isEmpty && model.lastError == nil)
  }

  @Test func jobRemovedEventDropsJob() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.count == 1 })
    server.push(#"{"event":"job.removed","data":{"id":1}}"#)
    #expect(await waitUntil { model.jobs.isEmpty })
  }

  @Test func forgetRefusedKeepsJobAndShowsPlainText() async {
    let server = FakeServer { r in
      r.op == "forget"
        ? [
          FakeServer.fail(r.id, code: "BAD_REQUEST", message: "сначала уборка: встречи ещё в Krisp")
        ]
        : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.count == 1 })
    await model.forget(job: model.jobs[0])
    #expect(model.jobs.count == 1)
    #expect(model.lastError == forgetRefusedText)
    #expect(model.lastErrorDetail?.contains("BAD_REQUEST") == true)
  }

  @Test func openUsesPathFromService() async {
    let server = FakeServer { r in
      r.op == "open"
        ? [FakeServer.ok(r.id, #"{"path":"/tmp/x/transcript.md"}"#)] : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    var opened: [String] = []
    model.opener = { path, _ in opened.append(path) }
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.count == 1 })
    await model.open(job: model.jobs[0], .transcript)
    #expect(opened == ["/tmp/x/transcript.md"])
    #expect(
      server.receivedRequests.last { $0.op == "open" }?.args["what"]?.stringValue == "transcript")
  }

  @Test func copyFolderPathPutsServicePathToClipboard() async {
    let server = FakeServer { r in
      r.op == "open"
        ? [FakeServer.ok(r.id, #"{"path":"/tmp/x/Моя папка"}"#)] : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    var copied: [String] = []
    var opened: [String] = []
    model.copier = { copied.append($0) }
    model.opener = { path, _ in opened.append(path) }
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.jobs.count == 1 })
    #expect(await model.copyFolderPath(job: model.jobs[0]))
    #expect(copied == ["/tmp/x/Моя папка"])
    #expect(opened.isEmpty)
    #expect(server.receivedRequests.last { $0.op == "open" }?.args["what"]?.stringValue == "folder")
  }
}
