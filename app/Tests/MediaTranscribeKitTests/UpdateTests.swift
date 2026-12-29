import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("Обновление")
struct UpdateTextTests {
  @Test func textFollowsStateAndVersion() {
    #expect(updateText(UpdateStatus(current: "0.2.0")) == nil)
    let newer = UpdateStatus(current: "0.2.0", latest: "0.3.0", available: true)
    #expect(updateText(newer) == "Вышла версия 0.3.0")
    var running = newer
    running.state = "running"
    #expect(updateText(running)?.hasPrefix("Обновляю") == true)
    var failed = newer
    failed.state = "failed"
    #expect(updateText(failed) == "Обновление не получилось")
  }

  @Test func queueWithoutUpdateStillDecodes() throws {
    let old = try JSONDecoder().decode(Queue.self, from: Data(Fixtures.queue().utf8))
    #expect(old.update == nil)
    let json = #"{"current":"0.2.0","latest":null,"available":false,"state":"idle","message":null}"#
    let update = try JSONDecoder().decode(UpdateStatus.self, from: Data(json.utf8))
    #expect(update.current == "0.2.0" && !update.running && update.latest == nil)
  }

  @Test func pauseReasonIsExplained() {
    #expect(pauseReasonText("update").contains("обновляется программа"))
    #expect(pauseReasonDetail("update") == nil)
  }
}

@Suite("Обновление: кнопка", .serialized)
struct UpdateButtonTests {
  private static let caps = #"["update"]"#

  @Test func buttonAsksServiceAndAlertStaysOutOfFeed() async {
    let server = FakeServer(handler: FakeServer.handler(caps: Self.caps))
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    var alerts: [String] = []
    model.onAlert = { alerts.append($0.code) }
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected && model.queue != nil })
    await model.startUpdate()
    #expect(server.receivedRequests.contains { $0.op == "update" })
    server.push(
      #"{"event":"alert","data":{"level":"info","code":"UPDATE","title":"Вышла версия 0.3.0","body":"b"}}"#
    )
    #expect(await waitUntil { alerts == ["UPDATE"] })
    #expect(model.alertFeed.items.isEmpty)
  }
}
