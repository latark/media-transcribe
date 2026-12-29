import Foundation
import Testing

@testable import MediaTranscribeKit

/// Контракт протокола со стороны приложения: те же файлы `tests/fixtures/protocol/*.json`, по которым
/// Python-тест `tests/test_protocol_fixtures.py` проверяет службу. Разошлись формы — красным становится тот, кто
/// отстал. Фикстура одна, копий в Swift нет: читаем из репозитория.
private nonisolated enum Contract {
  /// `app/Tests/MediaTranscribeKitTests/<файл>` → корень репозитория.
  static let dir: URL =
    URL(fileURLWithPath: #filePath)
    .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
    .deletingLastPathComponent().appendingPathComponent("tests/fixtures/protocol")

  static func load(_ name: String) throws -> JSONValue {
    let data = try Data(contentsOf: dir.appendingPathComponent("\(name).json"))
    return try JSONDecoder().decode(JSONValue.self, from: data)
  }

  static var names: [String] {
    let files = (try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? []
    return files.filter { $0.hasSuffix(".json") }.map { String($0.dropLast(5)) }.sorted()
  }

  /// Строка NDJSON ответа: пример без `id` + `id`.
  static func responseLine(_ example: JSONValue, id: Int = 1) throws -> Data {
    guard case .object(var response)? = example["response"] else { throw WireError.notAnObject }
    response["id"] = .int(id)
    return try JSONEncoder().encode(JSONValue.object(response))
  }

  static func result(_ name: String) throws -> JSONValue {
    let example = try load(name)
    guard case .response(let r) = try decodeLine(try responseLine(example)), r.ok,
      let result = r.result
    else { throw WireError.unknownShape }
    return result
  }
}

@Suite("Протокол: общая фикстура")
struct ProtocolFixturesTests {
  @Test func fixtureDirectoryIsFoundAndNotEmpty() {
    #expect(Contract.names.count >= 20, "фикстура не найдена: \(Contract.dir.path)")
  }

  @Test func helloMatchesAppVersionAndCaps() throws {
    let hello: Hello = try Contract.result("hello").decoded()
    #expect(hello.v == 1 && hello.minV == 1 && !hello.server.isEmpty)
    #expect(hello.v >= appProtocolVersion && hello.minV <= appProtocolVersion)
    // Приложение знает ровно те возможности, что называет служба: новая возможность — новая константа.
    let known: Set = [
      ServiceCap.check, ServiceCap.decide, ServiceCap.again, ServiceCap.keepMedia, ServiceCap.lang,
      ServiceCap.spaceCached, ServiceCap.show, ServiceCap.engine, ServiceCap.hotwords,
      ServiceCap.update,
    ]
    #expect(Set(hello.caps) == known)
  }

  @Test func addAndAlready() throws {
    let added: AddResult = try Contract.result("add").decoded()
    #expect(added.existing == false && added.already == nil)
    let job = try #require(added.job)
    #expect(job.id == 1 && job.key == "youtube:AbCdEfGhI_-" && job.title == "Синтетическая лекция")
    #expect(job.state == JobState.queued && job.frames == "none" && job.stepLabel == "в очереди")
    #expect(job.created.hasPrefix("2026-12-10") && job.updated.hasPrefix("2026-12-10"))
    #expect(job.url != nil && job.source == job.url && job.duplicate == nil)

    let already: AddResult = try Contract.result("add_already").decoded()
    #expect(already.job == nil)
    let match = try #require(already.already)
    #expect(match.match == "key" && match.doneAt.hasPrefix("2026-12-10") && match.outDir != nil)
  }

  @Test func statusQueueAndJobs() throws {
    let status: StatusResult = try Contract.result("status").decoded()
    #expect(status.jobs.map(\.id) == [1])
    #expect(status.queue.paused == false && status.queue.queued == 1)
    #expect(status.queue.krisp.ok && status.queue.youtube.loggedIn == nil)
    #expect(status.queue.outDir == "/Users/u/Documents/media-transcribe")
  }

  @Test func resultsOfOtherOperations() throws {
    let open: OpenResult = try Contract.result("open").decoded()
    #expect(open.path.hasSuffix("transcript.md"))
    let speakers: SpeakersResult = try Contract.result("speakers").decoded()
    #expect(speakers.speakers == ["1": "Спикер 1"])
    let space: KrispSpace = try Contract.result("krisp_space").decoded()
    #expect(space.usedBytes == 123 && space.meetings == 1 && space.limitBytes == 10_000_000_000)
    #expect(space.checked?.hasPrefix("2026-12-10") == true)
    let probe: KrispStatus = try Contract.result("krisp_probe").decoded()
    #expect(probe.ok && probe.lastProbe?.hasPrefix("2026-12-10") == true)
    let youtube: YouTubeStatus = try Contract.result("youtube_login").decoded()
    #expect(youtube.loggedIn == true && youtube.reason == nil)
    let settings: ServiceSettings = try Contract.result("settings_get").decoded()
    #expect(settings.extraHosts == ["example.org"] && settings.krispLimitBytes == 10_000_000_000)
    #expect(
      settings.knownSites.first?.site == "youtube" && settings.knownSites.first?.title == "YouTube")
    #expect(settings.hasEngine && settings.engine == EngineMode.auto)
    #expect(
      settings.krispFailure == KrispFailure.local && settings.localModel == LocalModel.auto)
    #expect(settings.localHint.isEmpty)
    #expect(settings.hasHotwords && settings.hotwords == ["Kubernetes", "Claude Code"])
    #expect(settings.updateCheck == true)
    let update: UpdateStatus = try Contract.result("update_check").decoded()
    #expect(update.available && update.latest == "0.3.0" && !update.running)
    for name in [
      "pause", "resume", "cancel", "retry", "decide", "forget", "settings_set", "subscribe",
      "update",
    ] {
      #expect(try Contract.result(name) == .object([:]), "\(name)")
    }
  }

  @Test func errorsDecodeWithKnownCodes() throws {
    guard case .array(let errors)? = try Contract.load("errors")["errors"] else {
      Issue.record("нет errors")
      return
    }
    var codes: Set<String> = []
    for example in errors {
      guard case .response(let r) = try decodeLine(try Contract.responseLine(example, id: 7)) else {
        Issue.record("не ответ")
        continue
      }
      #expect(r.id == 7 && r.ok == false && r.result == nil)
      let error = try #require(r.error)
      #expect(!error.message.isEmpty)
      // Каждый код из фикстуры приложение умеет объяснить человеку, а не показывает сырым.
      #expect(humanError(code: error.code, message: error.message) != error.code)
      codes.insert(error.code)
    }
    #expect(
      codes.isSuperset(of: ["VERSION", "UNSUPPORTED", "BAD_REQUEST", "NOT_FOUND", "NOT_ALLOWED"]))
  }

  @Test func eventsDecode() throws {
    guard case .array(let events)? = try Contract.load("events")["events"] else {
      Issue.record("нет events")
      return
    }
    var seen: [String] = []
    for item in events {
      let line = try JSONEncoder().encode(try #require(item["event"]))
      guard case .event(let event) = try decodeLine(line) else {
        Issue.record("не событие")
        continue
      }
      switch event {
      case .jobUpdated(let job): #expect(job.id == 1 && job.state == JobState.queued)
      case .queueUpdated(let queue): #expect(queue.queued == 1)
      case .jobRemoved(let id): #expect(id == 1)
      case .alert(let alert):
        #expect(alert.level == .warning && alert.code == "DUPLICATE" && alert.job == 1)
      case .unknown(let name): Issue.record("событие \(name) приложение не знает")
      }
      seen.append(try #require(item["name"]?.stringValue))
    }
    #expect(seen == ["job.updated", "queue.updated", "job.removed", "alert"])
  }

  @Test func appRequestsMatchFixtureRequests() throws {
    // Запрос, который строит приложение, — тот же, что в примере (все возможности службы названы).
    let example = try Contract.load("add_already")["request"]
    let url = try #require(example?["args"]?["target"]?.stringValue)
    let built = addArgs(
      target: url, options: AddOptions(frames: .none), caps: Set(ServiceCap.all))
    #expect(built == example?["args"])
    // Каждый запрос из фикстуры кодируется в строку NDJSON без переводов строки и читается обратно.
    for name in Contract.names where name != "errors" && name != "events" {
      let request = try #require(try Contract.load(name)["request"])
      let op = try #require(request["op"]?.stringValue)
      let data = try encodeRequest(id: 3, op: op, args: request["args"] ?? .object([:]))
      #expect(!data.contains(0x0A))
      let back = try JSONDecoder().decode(JSONValue.self, from: data)
      #expect(back["op"]?.stringValue == op && back["id"] == .int(3), "\(name)")
    }
  }
}
