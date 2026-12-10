import Foundation
import Testing

@testable import MediaTranscribeKit

private nonisolated final class TestClock: @unchecked Sendable {
  private let lock = NSLock()
  private var value = Date(timeIntervalSince1970: 1_000_000)
  var now: Date { lock.withLock { value } }
  func advance(_ seconds: TimeInterval) { lock.withLock { value.addTimeInterval(seconds) } }
}

private nonisolated final class TestFlag: @unchecked Sendable {
  private let lock = NSLock()
  private var flag = false
  var value: Bool {
    get { lock.withLock { flag } }
    set { lock.withLock { flag = newValue } }
  }
}

@Suite("Место в Krisp: модель", .serialized)
struct ModelSpaceTests {
  private func spaceCalls(_ server: FakeServer) -> Int {
    server.receivedRequests.filter { $0.op == "krisp_space" }.count
  }

  @Test func refreshIsThrottled() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let clock = TestClock()
    let model = AppModel(client: makeClient(server), now: { clock.now })
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.krispSpace != nil })
    #expect(spaceCalls(server) == 1)
    #expect(model.krispSpace?.checked == "2026-12-09T10:00:00+00:00")
    await model.refreshKrispSpaceIfStale()  // сразу после первого: не спрашиваем
    #expect(spaceCalls(server) == 1)
    clock.advance(299)
    await model.refreshKrispSpaceIfStale()  // меньше 5 минут
    #expect(spaceCalls(server) == 1)
    clock.advance(2)
    await model.refreshKrispSpaceIfStale()
    #expect(spaceCalls(server) == 2)
  }

  @Test func failureKeepsOldSpaceAndSetsError() async {
    let fail = TestFlag()
    let server = FakeServer { r in
      if r.op == "krisp_space", fail.value {
        return [FakeServer.fail(r.id, code: "NO_BRIDGE", message: "нет моста")]
      }
      return FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.krispSpace != nil })
    fail.value = true
    await model.refreshKrispSpace()
    #expect(model.krispSpaceError?.code == "NO_BRIDGE")
    #expect(model.krispSpace != nil)
    fail.value = false
    await model.refreshKrispSpace()
    #expect(model.krispSpaceError == nil)
  }
}
