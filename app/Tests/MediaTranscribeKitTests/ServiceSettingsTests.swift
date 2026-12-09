import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("Настройки службы")
struct ServiceSettingsLogicTests {
  @Test func hostsParsing() {
    #expect(
      parseHosts("example.org, example.com;  a.b\nc.d") == [
        "example.org", "example.com", "a.b", "c.d",
      ])
    #expect(parseHosts("   ").isEmpty)
    #expect(hostsText(["a.org", "b.org"]) == "a.org, b.org")
  }

  @Test func limitConversion() {
    #expect(limitBytes(fromGB: "10") == 10_000_000_000)
    #expect(limitBytes(fromGB: " 7,5 ") == 7_500_000_000)
    #expect(limitBytes(fromGB: "7.5") == 7_500_000_000)
    #expect(limitBytes(fromGB: "0") == nil)
    #expect(limitBytes(fromGB: "-3") == nil)
    #expect(limitBytes(fromGB: "много") == nil)
    #expect(limitBytes(fromGB: "") == nil)
    #expect(limitGBText(10_000_000_000) == "10")
    #expect(limitGBText(7_500_000_000) == "7,5")
  }
}

@Suite("Настройки службы: модель", .serialized)
struct ServiceSettingsModelTests {
  private nonisolated static let settings =
    #"{"youtube_chrome_profile":null,"extra_hosts":["example.org"],"krisp_limit_bytes":5000000000,"krisp_limit_default_bytes":10000000000}"#

  @Test func loadAndSave() async {
    let server = FakeServer { r in
      switch r.op {
      case "settings_get": [FakeServer.ok(r.id, Self.settings)]
      default: FakeServer.defaultHandler(r)
      }
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    await model.loadServiceSettings()
    #expect(model.serviceSettings?.extraHosts == ["example.org"])
    #expect(model.serviceSettings?.krispLimitBytes == 5_000_000_000)
    #expect(await model.saveExtraHosts(["a.org", "b.org"]) == nil)
    var set = server.receivedRequests.last { $0.op == "settings_set" }
    #expect(set?.args["key"]?.stringValue == "extra_hosts")
    #expect(set?.args["value"] == .array([.string("a.org"), .string("b.org")]))
    let spaceBefore = server.receivedRequests.filter { $0.op == "krisp_space" }.count
    #expect(await model.saveKrispLimit(bytes: nil) == nil)
    set = server.receivedRequests.last { $0.op == "settings_set" }
    #expect(set?.args["key"]?.stringValue == "krisp_limit_bytes")
    #expect(set?.args["value"] == .null)
    // После смены предела место запрашивается заново.
    #expect(
      await waitUntil {
        server.receivedRequests.filter { $0.op == "krisp_space" }.count > spaceBefore
      })
  }

  @Test func serviceMessageShownForBadRequest() async {
    let server = FakeServer { r in
      r.op == "settings_set"
        ? [FakeServer.fail(r.id, code: "BAD_REQUEST", message: "«x» — не домен")]
        : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    #expect(await model.saveExtraHosts(["x"]) == "«x» — не домен")
  }
}
