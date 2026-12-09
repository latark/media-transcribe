import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("Место в Krisp")
struct KrispSpaceTests {
  @Test func textWithLimit() {
    let s = KrispSpace(usedBytes: 5_170_000_000, limitBytes: 10_000_000_000, meetings: 157)
    #expect(krispSpaceText(s) == "занято 5,2 из 10 ГБ (157 записей)")
  }

  @Test func textPluralsAndSmallSizes() {
    let one = KrispSpace(usedBytes: 800_000_000, limitBytes: 10_000_000_000, meetings: 1)
    #expect(krispSpaceText(one) == "занято 800 МБ из 10 ГБ (1 запись)")
    let two = KrispSpace(usedBytes: 2_000_000_000, limitBytes: 10_000_000_000, meetings: 22)
    #expect(krispSpaceText(two) == "занято 2 из 10 ГБ (22 записи)")
  }

  @Test func lineShowsAgeOfCachedValue() {
    let now = Date(timeIntervalSince1970: 1_800_000_000)
    let checked = ISO8601DateFormatter().string(from: now.addingTimeInterval(-12 * 60))
    let s = KrispSpace(
      usedBytes: 5_170_000_000, limitBytes: 10_000_000_000, meetings: 157, checked: checked)
    #expect(
      krispSpaceLine(s, now: now) == "занято 5,2 из 10 ГБ (157 записей), проверено 12 мин назад")
    let old = KrispSpace(usedBytes: 5_170_000_000, limitBytes: 10_000_000_000, meetings: 157)
    #expect(krispSpaceLine(old, now: now) == "занято 5,2 из 10 ГБ (157 записей)")
  }

  @Test func textWithoutLimit() {
    let s = KrispSpace(usedBytes: 5_170_000_000, meetings: 3)
    #expect(krispSpaceText(s) == "занято 5,2 ГБ (3 записи)")
  }

  @Test func fractionIsClamped() {
    #expect(KrispSpace(usedBytes: 5, limitBytes: 10, meetings: 0).fraction == 0.5)
    #expect(KrispSpace(usedBytes: 50, limitBytes: 10, meetings: 0).fraction == 1)
    #expect(KrispSpace(usedBytes: 5, meetings: 0).fraction == nil)
    #expect(KrispSpace(usedBytes: 5, limitBytes: 0, meetings: 0).fraction == nil)
  }

  @Test func errorTexts() {
    let noBridge = ServiceError(code: "NO_BRIDGE", message: "x")
    #expect(krispSpaceErrorText(noBridge) == "нет связи с Chrome")
    let shape = ServiceError(code: "SHAPE", message: "x")
    #expect(krispSpaceErrorText(shape) == "что-то пошло не так")
    #expect(krispSpaceErrorText(nil) == "что-то пошло не так")
  }

  @Test func refreshThrottle() {
    let t0 = Date(timeIntervalSince1970: 1000)
    #expect(krispSpaceRefreshDue(last: nil, failed: false, now: t0))
    #expect(!krispSpaceRefreshDue(last: t0, failed: false, now: t0.addingTimeInterval(59)))
    #expect(krispSpaceRefreshDue(last: t0, failed: false, now: t0.addingTimeInterval(60)))
    #expect(!krispSpaceRefreshDue(last: t0, failed: true, now: t0.addingTimeInterval(59)))
    #expect(krispSpaceRefreshDue(last: t0, failed: true, now: t0.addingTimeInterval(60)))
  }

  @Test func probeErrorDecodes() throws {
    let json = Data(
      #"{"ok":false,"last_probe":"2026-12-04T09:00:00Z","error":{"code":"NO_BRIDGE","message":"m"}}"#
        .utf8)
    let k = try JSONDecoder().decode(KrispStatus.self, from: json)
    #expect(k.error?.code == "NO_BRIDGE" && !k.ok)
  }
}
