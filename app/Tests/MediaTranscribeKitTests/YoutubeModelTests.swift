import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("YouTube и папка результатов: модель", .serialized)
struct ModelYoutubeTests {
  @Test func checkAndSelectProfile() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.queue != nil })
    await model.loadChromeProfiles()
    #expect(model.chromeProfiles.count == 2)
    #expect(model.selectedChromeProfile == "P3")
    #expect(chromeProfileLabel(model.chromeProfiles[0]) == "Person 1 — a@example.test")
    #expect(chromeProfileLabel(model.chromeProfiles[1]) == "YouTube")
    await model.checkYoutube()
    #expect(model.queue?.youtube.loggedIn == true)
    #expect(model.queue?.youtube.profile == "P3")
    await model.selectChromeProfile("Default")
    let set = server.receivedRequests.last { $0.op == "settings_set" }
    #expect(set?.args["key"]?.stringValue == "youtube_chrome_profile")
    #expect(set?.args["value"]?.stringValue == "Default")
    #expect(model.selectedChromeProfile == "Default")
  }

  @Test func resultsFolderFromServiceOrDefault() {
    let fallback = "/Users/u/Documents/media-transcribe"
    #expect(resultsFolderPath(serviceOutDir: "/x/out", home: "/Users/u") == "/x/out")
    #expect(resultsFolderPath(serviceOutDir: nil, home: "/Users/u") == fallback)
    #expect(resultsFolderPath(serviceOutDir: "", home: "/Users/u") == fallback)
  }

  @Test func openResultsUsesOpener() {
    let model = AppModel(client: ServiceClient(socketPath: "/nonexistent.sock"))
    var opened: (String, OpenTarget)?
    model.opener = { opened = ($0, $1) }
    model.openResultsFolder(home: "/Users/u")
    #expect(opened?.0 == "/Users/u/Documents/media-transcribe")
    #expect(opened?.1 == .results)
  }
}
