import Foundation
import Testing

@testable import MediaTranscribeKit

private nonisolated let already =
  #"{"key":"youtube:abc","title":"Лекция про торги","done_at":"2026-12-09T10:00:00.000+00:00","out_dir":"/tmp/out/лекция","source_url":null,"duration":3600,"match":"key"}"#

private nonisolated let utc: Calendar = {
  var c = Calendar(identifier: .gregorian)
  c.timeZone = TimeZone(identifier: "UTC")!
  return c
}()

/// 10.12.2025: год раньше, чем у done_at.
private nonisolated let now = Date(timeIntervalSince1970: 1_765_400_000)

@Suite("Реестр: модель и протокол")
struct RegistryWireTests {
  @Test func addAlreadyDecodesWithoutJob() throws {
    let r: AddResult = try JSONDecoder().decode(
      AddResult.self, from: Data(#"{"already":\#(already)}"#.utf8))
    #expect(r.job == nil && !r.existing)
    #expect(r.already?.title == "Лекция про торги")
    #expect(r.already?.outDir == "/tmp/out/лекция" && r.already?.match == "key")
  }

  @Test func jobWaitingForDecision() throws {
    let json = Fixtures.job(id: 3, state: "paused").replacingOccurrences(
      of: #""out_dir":null}"#,
      with:
        #""out_dir":null,"pause_reason":"duplicate","duplicate":{"key":"vk:1","title":"Т","done_at":"2026-12-09T10:00:00Z","out_dir":"/x","match":"title","count":2}}"#
    )
    let job = try JSONDecoder().decode(Job.self, from: Data(json.utf8))
    #expect(job.waitsDecision && !job.canResume)
    #expect(job.duplicate?.count == 2 && job.duplicate?.match == "title")
    // Пауза человека — не решение о повторе: «Продолжить» как раньше.
    let user = Job(id: 4, state: JobState.paused, pauseReason: "user")
    #expect(!user.waitsDecision && user.canResume)
    // Старая служба полей не шлёт — задание читается.
    let old = try JSONDecoder().decode(
      Job.self, from: Data(Fixtures.job(id: 5, state: "paused").utf8))
    #expect(old.pauseReason == nil && old.duplicate == nil && !old.waitsDecision)
  }
}

@Suite("Реестр: тексты")
struct RegistryTextTests {
  let match = RegistryMatch(
    key: "youtube:abc", title: "Лекция про торги", doneAt: "2026-12-09T10:00:00.000+00:00",
    outDir: "/tmp/out/лекция")

  @Test func alreadyLineIsShort() {
    let thisYear = Date(timeIntervalSince1970: 1_796_000_000)  // 30.11.2026: тот же год
    #expect(alreadyDoneText(match, now: thisYear, calendar: utc) == "Уже расшифровано 9 дек")
    #expect(alreadyDoneText(match, now: now, calendar: utc) == "Уже расшифровано 9 дек 2026")
    var noDate = match
    noDate.doneAt = "вчера"
    #expect(alreadyDoneText(noDate, now: thisYear, calendar: utc) == "Уже расшифровано")
    #expect(alreadyDoneHelp(match) == "Лекция про торги\n/tmp/out/лекция")
    #expect(alreadyOpenTitle == "Открыть" && alreadyAgainTitle == "Заново")
    #expect(decideContinueTitle == "Всё равно расшифровать" && decideCancelTitle == "Отменить")
  }

  @Test func waitingJobSubtitle() {
    let thisYear = Date(timeIntervalSince1970: 1_796_000_000)
    var dup = match
    dup.match = "title"
    dup.count = 1
    let job = Job(id: 1, state: JobState.paused, pauseReason: "duplicate", duplicate: dup)
    #expect(
      jobSubtitle(job, now: thisYear, calendar: utc)
        == "Похоже, уже расшифровано 9 дек: Лекция про торги")
    dup.count = 3
    #expect(duplicateText(dup, now: thisYear, calendar: utc).hasSuffix("Лекция про торги и ещё 2"))
    // Без причины duplicate — обычная пауза.
    #expect(jobSubtitle(Job(id: 2, state: JobState.paused), now: thisYear) == "Задание на паузе")
  }
}

@Suite("Реестр: действия", .serialized)
struct RegistryModelTests {
  @Test func alreadyShowsNoticeOpenAndAgain() async {
    let server = FakeServer { r in
      if r.op == "hello" {
        return [FakeServer.ok(r.id, #"{"v":1,"server":"0.2.0-test","caps":["check","again"]}"#)]
      }
      if r.op == "add" && r.args["again"] == nil {
        return [FakeServer.ok(r.id, #"{"already":\#(already)}"#)]
      }
      return FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    var opened: (String, OpenTarget)?
    model.opener = { opened = ($0, $1) }
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })

    #expect(await model.add(target: "https://example.com/v", options: AddOptions(frames: .none)))
    let add = server.receivedRequests.last { $0.op == "add" }
    #expect(add?.args["check"] == .bool(true))
    #expect(model.alreadyDone?.match.title == "Лекция про торги")
    #expect(model.alreadyDone?.target == "https://example.com/v")
    #expect(!model.jobs.contains { $0.id == 7 })  // задания нет

    model.openAlreadyDone()
    #expect(opened?.0 == "/tmp/out/лекция" && opened?.1 == .folder)

    #expect(await model.addAlreadyDoneAgain())
    let again = server.receivedRequests.last { $0.op == "add" }
    #expect(again?.args["again"] == .bool(true))
    #expect(again?.args["frames"]?.stringValue == "none")  // настройки прежние
    #expect(model.alreadyDone == nil)
    #expect(model.jobs.contains { $0.id == 7 })
    #expect(await model.addAlreadyDoneAgain() == false)  // строки уже нет
  }

  @Test func decideSendsAction() async {
    let server = FakeServer()
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    let job = Job(id: 5, state: JobState.paused, pauseReason: "duplicate")
    await model.decide(job: job, proceed: true)
    var req = server.receivedRequests.last { $0.op == "decide" }
    #expect(req?.args["job"] == .int(5) && req?.args["action"]?.stringValue == "continue")
    await model.decide(job: job, proceed: false)
    req = server.receivedRequests.last { $0.op == "decide" }
    #expect(req?.args["action"]?.stringValue == "cancel")
  }
}
