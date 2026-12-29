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

@Suite("Вход в YouTube: модель", .serialized)
struct YouTubeLoginModelTests {
  private func loginCount(_ server: FakeServer) -> Int {
    server.receivedRequests.filter { $0.op == "youtube_login" }.count
  }

  @Test func checkAsksServiceAndShowsResult() async {
    let server = FakeServer { r in
      r.op == "youtube_login"
        ? [FakeServer.ok(r.id, #"{"logged_in":true,"reason":null}"#)]
        : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    // Ждём конца начального снимка (`status` кладёт очередь и список заданий разом): иначе он придёт после
    // ответа `youtube_login` и перезапишет `queue.youtube` — раньше тест из-за этого мигал.
    #expect(await waitUntil { model.connection == .connected && model.jobs.count == 1 })
    #expect(model.queue?.youtube.loggedIn == nil)
    await model.checkYouTubeLogin()
    #expect(loginCount(server) == 1)
    #expect(model.queue?.youtube.loggedIn == true)
    #expect(model.youtubeChecking == false)
    #expect(model.lastError == nil)
  }

  @Test func bridgeFailureShowsReasonNotError() async {
    let server = FakeServer { r in
      r.op == "youtube_login"
        ? [FakeServer.ok(r.id, #"{"logged_in":null,"reason":"Откройте Chrome в профиле youtube"}"#)]
        : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    // Ждём и снимок очереди из bootstrap: иначе он придёт после ответа и перезапишет строку.
    #expect(await waitUntil { model.connection == .connected && model.jobs.count == 1 })
    await model.checkYouTubeLogin()
    // Снимок очереди от поддельного сервера может прийти позже ответа и перезаписать строку: ждём итог.
    let want = "YouTube: Откройте Chrome в профиле youtube"
    #expect(await waitUntil { model.queue.map { youtubeStatusLine($0.youtube) } == want })
    #expect(model.queue?.youtube.loggedIn == nil)
    #expect(model.lastError == nil)
  }

  @Test func serviceFailureStillShowsResultWithTime() async {
    let server = FakeServer { r in
      r.op == "youtube_login"
        ? [FakeServer.fail(r.id, code: "INTERNAL", message: "сбой")]
        : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    // Без снимка очереди из bootstrap итог проверки некуда записать: ждём и его.
    #expect(await waitUntil { model.connection == .connected && model.queue != nil })
    await model.checkYouTubeLogin()
    let status = model.queue?.youtube
    #expect(status?.reason == youtubeNoAnswerReason)
    #expect(status?.checked != nil)
    #expect(status.map { youtubeRowText($0, checking: false) }?.contains("проверено в") == true)
    #expect(model.youtubeChecking == false)
  }

  @Test func launchingEventShowsInRow() async {
    let server = FakeServer { r in FakeServer.defaultHandler(r) }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    // Снимок очереди из bootstrap, придя позже события, затёр бы его.
    #expect(await waitUntil { model.connection == .connected && model.queue != nil })
    server.push(
      #"{"event":"queue.updated","data":{"paused":false,"pause_reasons":[],"running":0,"queued":0,"#
        + #""krisp":{"ok":true,"last_probe":null},"youtube":{"logged_in":null,"reason":null,"busy":"launching"}}}"#
    )
    #expect(await waitUntil { model.queue?.youtube.busy == "launching" })
    #expect(
      model.queue.map { youtubeRowText($0.youtube, checking: model.youtubeChecking) }
        == "YouTube: открываю профиль youtube…")
  }
}
