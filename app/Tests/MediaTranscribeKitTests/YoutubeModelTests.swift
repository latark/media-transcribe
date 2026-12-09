import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("Папка результатов: модель", .serialized)
struct ModelYoutubeTests {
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
