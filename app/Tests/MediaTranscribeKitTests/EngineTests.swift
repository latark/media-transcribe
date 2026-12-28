import Foundation
import Testing

@testable import MediaTranscribeKit

/// Движок расшифровки в приложении (ADR 0009): настройки, подписи задания, пометка о расшифровке на Mac.
@Suite("Движок расшифровки")
struct EngineTests {
  private func decodeSettings(_ json: String) throws -> ServiceSettings {
    try JSONDecoder().decode(ServiceSettings.self, from: Data(json.utf8))
  }

  @Test func settingsWithEngineFields() throws {
    let s = try decodeSettings(
      #"{"extra_hosts":[],"krisp_limit_bytes":1,"krisp_limit_default_bytes":1,"engine":"local","#
        + #""krisp_failure":"pause","local_model":"gigaam","local_hint":"выполните setup"}"#)
    #expect(
      s.hasEngine && s.engine == "local" && s.krispFailure == "pause" && s.localModel == "gigaam")
    #expect(localHintText(s) == "Расшифровка на Mac не готова: выполните setup.")
  }

  @Test func hotwordsDecodeAndParse() throws {
    let s = try decodeSettings(
      #"{"extra_hosts":[],"krisp_limit_bytes":1,"krisp_limit_default_bytes":1,"engine":"auto","#
        + #""hotwords":["Kubernetes","Claude Code"]}"#)
    #expect(s.hasHotwords && s.hotwords == ["Kubernetes", "Claude Code"])
    #expect(hotwordsText(s.hotwords) == "Kubernetes, Claude Code")
    #expect(
      parseHotwords(" Kubernetes ,  Claude   Code;kubernetes\nMCP,, ") == [
        "Kubernetes", "Claude Code", "MCP",
      ])
    #expect(parseHotwords("  ").isEmpty)
  }

  @Test func oldServiceHasNoEngineSection() throws {
    let s = try decodeSettings(
      #"{"extra_hosts":[],"krisp_limit_bytes":1,"krisp_limit_default_bytes":1}"#)
    #expect(!s.hasEngine)
    #expect(!s.hasHotwords && s.hotwords.isEmpty)
    #expect(s.engine == EngineMode.krisp && s.krispFailure == KrispFailure.pause)
    #expect(localHintText(s) == nil)
  }

  @Test func hintHiddenWhenReadyOrKrispOnly() {
    let ready = ServiceSettings(krispLimitBytes: 1, krispLimitDefaultBytes: 1)
    #expect(ready.engine == EngineMode.auto && localHintText(ready) == nil)
    let krispOnly = ServiceSettings(
      krispLimitBytes: 1, krispLimitDefaultBytes: 1, engine: EngineMode.krisp, localHint: "нет")
    #expect(localHintText(krispOnly) == nil)
  }

  @Test func choicesCoverServiceValues() {
    #expect(EngineMode.choices.map(\.value) == ["auto", "local", "krisp"])
    #expect(KrispFailure.choices.map(\.value) == ["local", "pause"])
    #expect(LocalModel.choices.map(\.value) == ["auto", "parakeet", "tinyasr", "gigaam"])
  }

  @Test func jobDecodesEngineAndFallback() throws {
    let json =
      #"{"id":3,"state":"transcribing_local","engine":"local","model":"parakeet","#
      + #""engine_fallback":{"from":"krisp","reason":"NOT_LOGGED_IN","message":"нет входа","step":"uploading"}}"#
    let job = try JSONDecoder().decode(Job.self, from: Data(json.utf8))
    #expect(job.engine == "local" && job.model == "parakeet" && job.isWorking)
    #expect(
      job.engineFallback
        == EngineFallback(reason: "NOT_LOGGED_IN", message: "нет входа", from: "krisp"))
    #expect(job.modelFallback == nil)
    #expect(stateLabel(job.state) == "Расшифровываю на Mac")
    #expect(jobEngineText(job)?.hasPrefix("на Mac (Parakeet) вместо Krisp: Нужен вход") == true)
    #expect(jobFallbackNote(job)?.hasPrefix("Krisp не ответил — расшифровано на Mac. ") == true)
  }

  @Test func jobDecodesModelFallback() throws {
    let json =
      #"{"id":4,"engine":"local","model":"gigaam","#
      + #""model_fallback":{"from":"parakeet","reason":"не хватило памяти","#
      + #""message":"MemoryError"}}"#
    let job = try JSONDecoder().decode(Job.self, from: Data(json.utf8))
    let want = EngineFallback(reason: "не хватило памяти", message: "MemoryError", from: "parakeet")
    #expect(job.modelFallback == want)
    #expect(jobEngineText(job) == "на Mac (GigaAM: Parakeet не хватило памяти)")
  }

  @Test func jobEngineTexts() {
    #expect(jobEngineText(Job(id: 1)) == nil)
    #expect(jobEngineText(Job(id: 1, engine: "krisp")) == "Krisp")
    #expect(jobEngineText(Job(id: 1, engine: "local", model: "gigaam")) == "на Mac (GigaAM)")
    #expect(
      jobEngineText(Job(id: 1, engine: "local", model: "gigaam-multi"))
        == "на Mac (GigaAM Multilingual)")
    #expect(jobEngineText(Job(id: 1, engine: "local")) == "на Mac")
    let swap = EngineFallback(reason: "не хватило памяти")
    #expect(
      jobEngineText(Job(id: 1, engine: "local", model: "gigaam", modelFallback: swap))
        == "на Mac (GigaAM: Parakeet не хватило памяти)")
    let broken = EngineFallback(reason: "не справилась", from: "tinyasr")
    #expect(
      jobEngineText(Job(id: 1, engine: "local", model: "gigaam", modelFallback: broken))
        == "на Mac (GigaAM: TinyASR не справилась)")
    #expect(jobFallbackNote(Job(id: 1, engine: "local")) == nil)
  }

  @Test func errorTexts() {
    #expect(humanError(code: "LOCAL_NOT_READY").contains("media-transcribe setup"))
    #expect(humanError(code: "KRISP_NOT_CONFIGURED").contains("на Mac"))
  }
}
