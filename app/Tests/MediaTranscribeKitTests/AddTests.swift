import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("Добавление записи")
struct AddLogicTests {
  @Test func linkStaysLink() {
    #expect(normalizedTarget("  https://example.com/v?a=1 \n") == "https://example.com/v?a=1")
  }

  @Test func fileUrlAndQuotesBecomePath() {
    #expect(
      normalizedTarget("file:///Users/u/Movies/%D0%BB%D0%B5%D0%BA.mp4") == "/Users/u/Movies/лек.mp4"
    )
    #expect(normalizedTarget("\"/Users/u/My Movies/a.mp4\"") == "/Users/u/My Movies/a.mp4")
    #expect(normalizedTarget("'~/a.mp4'") == "~/a.mp4")
    #expect(normalizedTarget("~/a.mp4") == "~/a.mp4")  // `~` раскрывает служба
    #expect(normalizedTarget("   ") == "")
  }

  @Test func dropGivesPathForFilesAndLinkForUrls() {
    #expect(dropTarget(URL(fileURLWithPath: "/Users/u/a b.wav")) == "/Users/u/a b.wav")
    #expect(dropTarget(URL(string: "https://example.com/v")!) == "https://example.com/v")
  }

  @Test func argsCarryOnlyNonDefaults() {
    let plain = addArgs(target: "x", options: AddOptions(), caps: ["check"])
    #expect(
      plain
        == .object(["target": .string("x"), "frames": .string("slides"), "check": .bool(true)]))
    // Старая служба `check` не знает: без него.
    #expect(
      addArgs(target: "x", options: AddOptions())
        == .object(["target": .string("x"), "frames": .string("slides")]))
    let full = addArgs(
      target: "x",
      options: AddOptions(
        frames: .interval, every: 20, lang: .russian, keepMedia: true, now: true, again: true),
      caps: ["check", "lang", "keep_media", "again"])
    #expect(
      full
        == .object([
          "target": .string("x"), "frames": .string("interval"), "every": .int(20),
          "lang": .string("ru"), "keep_media": .bool(true), "now": .bool(true),
          "again": .bool(true), "check": .bool(true),
        ]))
    // `every` только у режима interval.
    #expect(
      addArgs(target: "x", options: AddOptions(frames: .slides, every: 20), caps: ["check"])
        == plain)
  }

  @Test func languageChoices() {
    #expect(
      LanguageChoice.allCases.map(\.title) == [
        "Как у площадки", "Русский", "Английский", "Определить автоматически",
      ])
    #expect(LanguageChoice.allCases.map(\.wire) == [nil, "ru", "en", "auto"])
    #expect(LanguageChoice.hint.contains("автоопределение"))
  }
}

@Suite("Добавление записи: модель", .serialized)
struct AddModelTests {
  @Test func addSendsFormOptions() async {
    let server = FakeServer(handler: FakeServer.handler(caps: FakeServer.allCaps))
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    let ok = await model.add(
      target: "file:///Users/u/a.wav",
      options: AddOptions(lang: .english, keepMedia: true, now: true))
    #expect(ok)
    let add = server.receivedRequests.last { $0.op == "add" }
    #expect(add?.args["target"]?.stringValue == "/Users/u/a.wav")
    #expect(add?.args["lang"]?.stringValue == "en")
    #expect(add?.args["keep_media"] == .bool(true))
    #expect(add?.args["now"] == .bool(true))
    #expect(add?.args["again"] == nil)
  }

  @Test func transcribeAgainSendsAgainForUrlAndFile() async {
    let server = FakeServer(handler: FakeServer.handler(caps: FakeServer.allCaps))
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    let link = Job(id: 1, url: "https://example.com/v", source: "https://example.com/v")
    #expect(await model.transcribeAgain(job: link))
    var add = server.receivedRequests.last { $0.op == "add" }
    #expect(add?.args["target"]?.stringValue == "https://example.com/v")
    #expect(add?.args["again"] == .bool(true))
    let file = Job(id: 2, source: "/Users/u/a.wav", frames: "none")
    #expect(await model.transcribeAgain(job: file))
    add = server.receivedRequests.last { $0.op == "add" }
    #expect(add?.args["target"]?.stringValue == "/Users/u/a.wav")
    #expect(add?.args["frames"]?.stringValue == "none")
    #expect(add?.args["again"] == .bool(true))
    #expect(await model.transcribeAgain(job: Job(id: 3)) == false)  // адреса нет — нечего повторять
  }
}
