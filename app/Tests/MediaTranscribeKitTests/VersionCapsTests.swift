import Foundation
import Testing

@testable import MediaTranscribeKit

private func count(_ server: FakeServer, _ op: String) -> Int {
  server.receivedRequests.filter { $0.op == op }.count
}

@Suite("Версии и возможности: приложение старее службы", .serialized)
struct AppTooOldTests {
  @Test func minVAboveAppVersionShowsUpdateAppAndNeverConnects() async {
    let server = FakeServer(handler: FakeServer.handler(caps: FakeServer.allCaps, minV: 2))
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    let message = appTooOldMessage(minVersion: 2)
    #expect(await waitUntil { model.connection == .versionMismatch(message) })
    #expect(message.contains("обновите приложение"))
    #expect(count(server, "subscribe") == 0 && count(server, "status") == 0)
    #expect(model.serviceCaps.isEmpty)
    #expect(model.iconState == .needsHelp)
  }

  @Test func retriesStopAfterLimitUntilReconnectNow() async {
    let server = FakeServer { r in [FakeServer.fail(r.id, code: "VERSION", message: "v")] }
    server.start()
    defer { server.stop() }
    let client = ServiceClient(
      socketPath: server.path, backoff: Backoff(initial: 0.05, maximum: 0.05),
      requestTimeout: .seconds(2), versionRetry: .milliseconds(30), versionRetryLimit: 3)
    let model = AppModel(client: client)
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { count(server, "hello") == 3 })
    // Предел исчерпан: четвёртого стука нет, сколько ни ждать (проверка отсутствия — нужна пауза).
    try? await Task.sleep(for: .milliseconds(400))
    #expect(count(server, "hello") == 3)
    #expect(model.connection == .versionMismatch("v"))
    // Окно открыли — одна попытка, отсчёт заново.
    model.reconnectNow()
    #expect(await waitUntil { count(server, "hello") >= 4 })
  }

  @Test func equalMinVConnects() async {
    let server = FakeServer(handler: FakeServer.handler(caps: FakeServer.allCaps, minV: 1))
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
  }
}

@Suite("Hello: разбор", .serialized)
struct HelloDecodeTests {
  @Test func oldServiceWithoutMinVAndCaps() throws {
    let hello = try JSONDecoder().decode(Hello.self, from: Data(#"{"v":1,"server":"0.1"}"#.utf8))
    #expect(hello == Hello(v: 1, minV: 1, caps: [], server: "0.1"))
  }

  @Test func nonStringCapsAreSkipped() throws {
    let json = #"{"v":1,"min_v":1,"caps":["check",5,null,"lang"],"server":"s"}"#
    let hello = try JSONDecoder().decode(Hello.self, from: Data(json.utf8))
    #expect(hello.caps == ["check", "lang"])
  }
}

@Suite("Возможности службы: скрытые функции", .serialized)
struct CapsGatingTests {
  private let options = AddOptions(lang: .english, keepMedia: true, now: true, again: true)

  @Test func optionalArgsGoOnlyWithCaps() {
    let none = addArgs(target: "x", options: options, caps: [])
    #expect(none["lang"] == nil && none["keep_media"] == nil && none["again"] == nil)
    #expect(none["check"] == nil && none["now"] == .bool(true))
    for (cap, key) in [("lang", "lang"), ("keep_media", "keep_media"), ("again", "again")] {
      let one = addArgs(target: "x", options: options, caps: [cap])
      #expect(one[key] != nil, "\(cap) назван — аргумент идёт")
      let others = ["lang", "keep_media", "again"].filter { $0 != key }
      for other in others { #expect(one[other] == nil, "\(other) не назван — аргумента нет") }
    }
  }

  @Test func modelSupportsFollowsHello() async {
    let server = FakeServer(handler: FakeServer.handler(caps: #"["decide","lang"]"#))
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    #expect(model.supports(ServiceCap.lang) == false)  // до hello — нет
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    #expect(model.supports(ServiceCap.lang) && model.supports(ServiceCap.decide))
    #expect(!model.supports(ServiceCap.keepMedia) && !model.supports(ServiceCap.again))
    #expect(await model.add(target: "https://example.com/v", options: options))
    let add = server.receivedRequests.last { $0.op == "add" }
    #expect(add?.args["lang"]?.stringValue == "en")
    #expect(add?.args["keep_media"] == nil && add?.args["again"] == nil)
  }

  @Test func unsupportedOperationExplainsWithoutReconnectLoop() async {
    let server = FakeServer { r in
      r.op == "decide"
        ? [FakeServer.fail(r.id, code: "UNSUPPORTED", message: "операции нет")]
        : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected && model.jobs.count == 1 })
    await model.decide(job: Job(id: 1), proceed: true)
    #expect(model.lastError?.contains("Обновите") == true)
    #expect(model.connection == .connected)  // соединение живо, повторных hello нет
    #expect(count(server, "hello") == 1)
  }
}
