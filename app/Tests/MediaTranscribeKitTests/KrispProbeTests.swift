import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("Проба Krisp")
struct KrispProbeLogicTests {
  private let t0 = Date(timeIntervalSince1970: 1_800_000_000)

  @Test func allowedNoOftenerThanFiveMinutes() {
    #expect(krispProbeAllowed(last: nil, now: t0))
    #expect(!krispProbeAllowed(last: t0, now: t0.addingTimeInterval(299)))
    #expect(krispProbeAllowed(last: t0, now: t0.addingTimeInterval(300)))
    #expect(krispProbeInterval == 300)
  }

  @Test func notConfiguredLine() {
    let skipped = KrispStatus(ok: true, skipped: "нет адаптера или тестовой встречи")
    #expect(skipped.notConfigured)
    #expect(krispStatusLine(skipped, now: t0) == "Krisp: проверка не настроена")
    #expect(krispNotConfiguredHelp.contains("krisp probe --create"))
    let fine = KrispStatus(ok: true, lastProbe: "2026-12-09T10:00:00Z")
    #expect(!fine.notConfigured)
    #expect(krispStatusLine(fine, now: t0).hasPrefix("Krisp работает"))
    #expect(
      krispStatusLine(KrispStatus(ok: false), now: t0) == "Krisp не отвечает")
  }

  @Test func skippedDecodedFromWire() throws {
    let json = #"{"ok":true,"last_probe":null,"skipped":"нет адаптера или тестовой встречи"}"#
    let status = try JSONDecoder().decode(KrispStatus.self, from: Data(json.utf8))
    #expect(status.notConfigured)
    let plain = try JSONDecoder().decode(
      KrispStatus.self, from: Data(#"{"ok":true,"last_probe":null}"#.utf8))
    #expect(!plain.notConfigured)
  }
}

private nonisolated final class ProbeClock: @unchecked Sendable {
  private let lock = NSLock()
  private var value = Date(timeIntervalSince1970: 1_800_000_000)
  var now: Date { lock.withLock { value } }
  func advance(_ seconds: TimeInterval) { lock.withLock { value.addTimeInterval(seconds) } }
}

@Suite("Проба Krisp: модель", .serialized)
struct KrispProbeModelTests {
  private func probeCount(_ server: FakeServer) -> Int {
    server.receivedRequests.filter { $0.op == "krisp_probe" }.count
  }

  @Test func probeOnceThenThrottled() async {
    let server = FakeServer { r in
      r.op == "krisp_probe"
        ? [FakeServer.ok(r.id, #"{"ok":true,"last_probe":"2026-12-09T10:00:00Z"}"#)]
        : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let clock = ProbeClock()
    let model = AppModel(client: makeClient(server), now: { clock.now })
    model.start()
    defer { model.stop() }
    // Ждём конца начального снимка: иначе `status` придёт после пробы и вернёт прежнее `krisp.last_probe`.
    #expect(await waitUntil { model.connection == .connected && model.jobs.count == 1 })
    #expect(await model.probeKrispNow())
    #expect(model.queue?.krisp.lastProbe == "2026-12-09T10:00:00Z")
    #expect(probeCount(server) == 1)
    #expect(await model.probeKrispNow() == false)  // рано
    clock.advance(299)
    #expect(await model.probeKrispNow() == false)
    #expect(probeCount(server) == 1)
    clock.advance(1)
    #expect(await model.probeKrispNow())
    #expect(probeCount(server) == 2)
  }

  @Test func notConfiguredDoesNotProbe() async {
    let server = FakeServer { r in
      if r.op == "status" {
        return [
          FakeServer.ok(
            r.id,
            #"{"queue":\#(Fixtures.queue(krispSkipped: true)),"jobs":[]}"#)
        ]
      }
      return FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.queue?.krisp.notConfigured == true })
    #expect(await model.probeKrispNow() == false)
    #expect(probeCount(server) == 0)
  }

  @Test func errorShownAndStillThrottled() async {
    let server = FakeServer { r in
      r.op == "krisp_probe"
        ? [FakeServer.fail(r.id, code: "NO_BRIDGE", message: "нет моста")]
        : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    #expect(await model.probeKrispNow() == false)
    #expect(model.lastError != nil)
    #expect(await model.probeKrispNow() == false)
    #expect(probeCount(server) == 1)  // повторное нажатие не будит мост
  }
}
