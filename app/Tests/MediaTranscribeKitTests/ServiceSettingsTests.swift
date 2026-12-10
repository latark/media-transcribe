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

  @Test func hostsCleaning() {
    #expect(
      parseHosts("https://Example.org/путь?q=1, http://a.b:8080/x#y") == ["example.org", "a.b"])
    #expect(parseHosts("Example.ORG. https://") == ["example.org"])
    #expect(cleanHost("user@site.ru/") == "site.ru")
    #expect(cleanHost("///") == nil)
  }

  private static let known = [
    KnownSite(site: "youtube", title: "YouTube", domains: ["youtube.com", "youtu.be"]),
    KnownSite(site: "rutube", title: "Rutube", domains: ["rutube.ru"]),
  ]

  @Test func addHostLogic() {
    let k = Self.known
    #expect(addHost("  ", known: k, mine: []) == .empty)
    #expect(addHost("https://Example.org/a", known: k, mine: []) == .add(["example.org"]))
    #expect(addHost("b.org", known: k, mine: ["a.org"]) == .add(["a.org", "b.org"]))
    #expect(addHost("a.org", known: k, mine: ["a.org"]) == .alreadyListed)
    #expect(addHost("rutube.ru", known: k, mine: []) == .alreadyListed)
    #expect(addHost("m.youtube.com", known: k, mine: []) == .alreadyListed)
    #expect(addHost("notyoutube.com", known: k, mine: []) == .add(["notyoutube.com"]))
    #expect(
      addHost("a.org, rutube.ru, c.org", known: k, mine: ["a.org"]) == .add(["a.org", "c.org"]))
    #expect(addHost("a.org", known: [], mine: []) == .add(["a.org"]))
  }

  @Test func removeHostLogic() {
    #expect(removeHost("a.org", from: ["a.org", "b.org"]) == ["b.org"])
    #expect(removeHost("x.org", from: ["a.org"]) == ["a.org"])
    #expect(removeHost("a.org", from: []).isEmpty)
  }

  @Test func decodeKnownSites() throws {
    let with = Data(
      #"{"extra_hosts":[],"krisp_limit_bytes":1,"krisp_limit_default_bytes":2,"known_sites":[{"site":"vk","title":"VK Видео","domains":["vk.com","vk.ru"]}]}"#
        .utf8)
    let decoded = try JSONDecoder().decode(ServiceSettings.self, from: with)
    #expect(
      decoded.knownSites == [
        KnownSite(site: "vk", title: "VK Видео", domains: ["vk.com", "vk.ru"])
      ])
    // Старая служба без поля.
    let without = Data(
      #"{"extra_hosts":["a.org"],"krisp_limit_bytes":1,"krisp_limit_default_bytes":2}"#.utf8)
    let old = try JSONDecoder().decode(ServiceSettings.self, from: without)
    #expect(old.knownSites.isEmpty && old.extraHosts == ["a.org"])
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
    #"{"extra_hosts":["example.org"],"krisp_limit_bytes":5000000000,"krisp_limit_default_bytes":10000000000}"#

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
