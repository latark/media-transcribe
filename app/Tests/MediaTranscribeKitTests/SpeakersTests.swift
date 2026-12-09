import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("Спикеры")
struct SpeakersLogicTests {
  @Test func defaultLabelsGiveEmptyName() {
    #expect(SpeakerEntry(key: "2", label: "Спикер 2").name == "")
    #expect(SpeakerEntry(key: "2", label: "Speaker 2").name == "")
    #expect(SpeakerEntry(key: "2", label: "Спикер 3").name == "Спикер 3")  // чужой номер — это имя
    #expect(SpeakerEntry(key: "1", label: "Анна").name == "Анна")
  }

  @Test func entriesSortedNumerically() {
    let labels = ["10": "a", "2": "b", "1": "c", "1:2": "d", "1:1": "e", "2:1": "f", "1:10": "g"]
    #expect(speakerEntries(labels).map(\.key) == ["1", "1:1", "1:2", "1:10", "2", "2:1", "10"])
  }

  @Test func changesOnlyEditedAndEmptyResets() {
    let original = speakerEntries(["1": "Анна", "2": "Спикер 2", "3": "Спикер 3"])
    var edited = original
    edited[0].name = "  Анна Ивановна "
    edited[2].name = "Борис"
    #expect(
      speakerChanges(original: original, edited: edited) == ["1": "Анна Ивановна", "3": "Борис"])
    edited = original
    edited[0].name = ""
    #expect(speakerChanges(original: original, edited: edited) == ["1": ""])  // сброс
    #expect(speakerChanges(original: original, edited: original).isEmpty)
  }
}

@Suite("Спикеры: модель", .serialized)
struct SpeakersModelTests {
  @Test func loadAndSave() async {
    let server = FakeServer { r in
      guard r.op == "speakers" else { return FakeServer.defaultHandler(r) }
      if r.args["names"] != nil {
        return [FakeServer.ok(r.id, #"{"speakers":{"1":"Анна","2":"Спикер 2"}}"#)]
      }
      return [FakeServer.ok(r.id, #"{"speakers":{"1":"Спикер 1","2":"Спикер 2"}}"#)]
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    let job = Job(id: 4, state: JobState.done)
    let loaded = await model.loadSpeakers(job: job)
    #expect(loaded?.map(\.key) == ["1", "2"])
    #expect(server.receivedRequests.last { $0.op == "speakers" }?.args["names"] == nil)
    let saved = await model.saveSpeakers(job: job, names: ["1": "Анна"])
    #expect(saved?.first?.name == "Анна")
    let sent = server.receivedRequests.last { $0.op == "speakers" }
    #expect(sent?.args["job"] == .int(4))
    #expect(sent?.args["names"] == .object(["1": .string("Анна")]))
  }

  @Test func errorShownNotThrown() async {
    let server = FakeServer { r in
      r.op == "speakers"
        ? [FakeServer.fail(r.id, code: "NOT_FOUND", message: "слов ещё нет")]
        : FakeServer.defaultHandler(r)
    }
    server.start()
    defer { server.stop() }
    let model = AppModel(client: makeClient(server))
    model.start()
    defer { model.stop() }
    #expect(await waitUntil { model.connection == .connected })
    #expect(await model.loadSpeakers(job: Job(id: 4)) == nil)
    #expect(model.lastError == humanError(code: "NOT_FOUND"))
  }
}
