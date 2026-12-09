import Foundation
import Testing

@testable import MediaTranscribeKit

// Разбор всех сообщений docs/reference/protocol.md на синтетических JSON.

private func line(_ s: String) -> Data { Data(s.utf8) }

@Suite("Разбор протокола")
struct WireTests {
  @Test func jobWithAllFields() throws {
    let json = """
      {"id":3,"key":"youtube:abc","title":"Лекция","url":"https://example.com/v","state":"fetching",\
      "step_progress":0.42,"step_label":"Загрузка","frames":"interval","attempt":2,\
      "error":{"code":"DISK_FULL","message":"нет места"},"created":"2026-12-04T10:00:00Z",\
      "updated":"2026-12-04T10:05:00Z","out_dir":"/tmp/out"}
      """
    let job = try JSONDecoder().decode(Job.self, from: line(json))
    #expect(job.id == 3)
    #expect(job.stepProgress == 0.42)
    #expect(job.stepLabel == "Загрузка")
    #expect(job.error == JobError(code: "DISK_FULL", message: "нет места"))
    #expect(job.outDir == "/tmp/out")
    #expect(job.attempt == 2)
  }

  @Test func jobWithNulls() throws {
    let json = Fixtures.job(id: 1, state: "transcribing")
    let job = try JSONDecoder().decode(Job.self, from: line(json))
    #expect(job.stepProgress == nil)
    #expect(job.error == nil)
    #expect(job.outDir == nil)
    #expect(job.needsSpinner)
  }

  @Test func queue() throws {
    let json = """
      {"paused":true,"pause_reasons":["user","NOT_LOGGED_IN"],"running":0,"queued":4,\
      "krisp":{"ok":false,"last_probe":null},"youtube":{"logged_in":false,"reason":"YouTube: нет входа","checked":"2026-12-09T10:00:00+00:00"}}
      """
    let q = try JSONDecoder().decode(Queue.self, from: line(json))
    #expect(q.paused)
    #expect(q.pauseReasons == ["user", "NOT_LOGGED_IN"])
    #expect(q.queued == 4)
    #expect(q.krisp == KrispStatus(ok: false, lastProbe: nil))
    #expect(q.youtube.loggedIn == false)
    #expect(q.youtube.reason == "YouTube: нет входа")
    #expect(q.youtube.busy == nil)
  }

  @Test func responseOk() throws {
    let incoming = try decodeLine(line(#"{"id":5,"ok":true,"result":{"v":1,"server":"0.2.0"}}"#))
    guard case .response(let r) = incoming else {
      Issue.record("не ответ")
      return
    }
    #expect(r.id == 5 && r.ok)
    #expect(r.result?["server"]?.stringValue == "0.2.0")
  }

  @Test func responseError() throws {
    let incoming = try decodeLine(
      line(#"{"id":6,"ok":false,"error":{"code":"VERSION","message":"нужна версия 1"}}"#))
    guard case .response(let r) = incoming else {
      Issue.record("не ответ")
      return
    }
    #expect(!r.ok)
    #expect(r.error == ServiceError(code: "VERSION", message: "нужна версия 1"))
  }

  @Test func addResult() throws {
    let json = #"{"job":\#(Fixtures.job(id: 9, state: "queued")),"existing":true}"#
    let r: AddResult = try JSONDecoder().decode(AddResult.self, from: line(json))
    #expect(r.existing && r.job?.id == 9 && r.already == nil)
  }

  @Test func statusResult() throws {
    let json = #"{"queue":\#(Fixtures.queue()),"jobs":[\#(Fixtures.job(id: 1, state: "done"))]}"#
    let r = try JSONDecoder().decode(StatusResult.self, from: line(json))
    #expect(r.jobs.count == 1 && r.queue.running == 1)
  }

  @Test func krispSpaceWithAndWithoutLimit() throws {
    let a = try JSONDecoder().decode(
      KrispSpace.self, from: line(#"{"used_bytes":9500,"limit_bytes":10000,"meetings":12}"#))
    #expect(a.isLow)
    let b = try JSONDecoder().decode(
      KrispSpace.self, from: line(#"{"used_bytes":500,"meetings":1}"#))
    #expect(b.limitBytes == nil && !b.isLow)
    let c = KrispSpace(usedBytes: 8000, limitBytes: 10000, meetings: 2)
    #expect(!c.isLow)
  }

  @Test func openResult() throws {
    let o = try JSONDecoder().decode(
      OpenResult.self, from: line(#"{"path":"/tmp/x/transcript.md"}"#))
    #expect(o.path == "/tmp/x/transcript.md")
  }

  @Test func eventJobUpdated() throws {
    let json = #"{"event":"job.updated","data":\#(Fixtures.job(id: 2, state: "audio"))}"#
    guard case .event(.jobUpdated(let job)) = try decodeLine(line(json)) else {
      Issue.record("не job.updated")
      return
    }
    #expect(job.id == 2 && job.state == "audio")
  }

  @Test func jobDurationDecodes() throws {
    let with =
      #"{"id":1,"key":"k","title":"t","state":"done","step_label":"","frames":"slides","attempt":0,"created":"c","updated":"u","duration":1630.5}"#
    #expect(try JSONDecoder().decode(Job.self, from: line(with)).duration == 1630.5)
    let without =
      #"{"id":1,"key":"k","title":"t","state":"done","step_label":"","frames":"slides","attempt":0,"created":"c","updated":"u","duration":null}"#
    #expect(try JSONDecoder().decode(Job.self, from: line(without)).duration == nil)
    #expect(
      try JSONDecoder().decode(Job.self, from: line(Fixtures.job(id: 1, state: "done"))).duration
        == nil)
  }

  @Test func eventJobRemoved() throws {
    let json = #"{"event":"job.removed","data":{"id":5}}"#
    #expect(try decodeLine(line(json)) == .event(.jobRemoved(5)))
    #expect(throws: WireError.self) { try decodeLine(line(#"{"event":"job.removed","data":{}}"#)) }
  }

  @Test func eventQueueUpdated() throws {
    let json =
      #"{"event":"queue.updated","data":\#(Fixtures.queue(paused: true, reasons: #"["power"]"#))}"#
    guard case .event(.queueUpdated(let q)) = try decodeLine(line(json)) else {
      Issue.record("не queue.updated")
      return
    }
    #expect(q.paused && q.pauseReasons == ["power"])
  }

  @Test func eventAlertWithAndWithoutJob() throws {
    let a =
      #"{"event":"alert","data":{"level":"critical","code":"NOT_LOGGED_IN","title":"Нужен вход","body":"Войдите","job":4}}"#
    guard case .event(.alert(let one)) = try decodeLine(line(a)) else {
      Issue.record("не alert")
      return
    }
    #expect(one.level == .critical && one.job == 4 && one.code == "NOT_LOGGED_IN")
    let b = #"{"event":"alert","data":{"level":"info","code":"X","title":"t","body":"b"}}"#
    guard case .event(.alert(let two)) = try decodeLine(line(b)) else {
      Issue.record("не alert")
      return
    }
    #expect(two.level == .info && two.job == nil)
  }

  @Test func unknownAlertLevelBecomesWarning() throws {
    let a = #"{"event":"alert","data":{"level":"fatal","code":"X","title":"t","body":"b"}}"#
    guard case .event(.alert(let alert)) = try decodeLine(line(a)) else {
      Issue.record("не alert")
      return
    }
    #expect(alert.level == .warning)
  }

  @Test func unknownEventIsIgnoredNotFatal() throws {
    let incoming = try decodeLine(line(#"{"event":"future.thing","data":{"a":1}}"#))
    #expect(incoming == .event(.unknown("future.thing")))
  }

  @Test func garbageThrows() {
    #expect(throws: (any Error).self) { try decodeLine(line("не json")) }
    #expect(throws: (any Error).self) { try decodeLine(line("[1,2]")) }
    #expect(throws: (any Error).self) { try decodeLine(line(#"{"hello":1}"#)) }
  }

  @Test func requestIsOneLineJSON() throws {
    let data = try encodeRequest(
      id: 11, op: "add",
      args: ["target": .string("https://example.com/a/b"), "frames": .string("none")])
    let text = String(decoding: data, as: UTF8.self)
    #expect(!text.contains("\n"))
    #expect(text.contains("https://example.com/a/b"))  // слеши не экранируются
    let back = try JSONDecoder().decode(JSONValue.self, from: data)
    #expect(back["id"] == .int(11))
    #expect(back["op"]?.stringValue == "add")
    #expect(back["args"]?["frames"]?.stringValue == "none")
  }
}
