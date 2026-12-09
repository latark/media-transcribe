import Testing

@testable import MediaTranscribeKit

@Suite("Пометка настроек добавления")
struct AddOptionsBadgeTests {
  @Test func defaultsHaveNoBadge() {
    #expect(addOptionsBadge(AddOptions()) == nil)
    // Режим снимков и «заново» в пометку не входят.
    #expect(addOptionsBadge(AddOptions(frames: .interval, every: 5, again: true)) == nil)
  }

  @Test func eachSettingAppearsInFixedOrder() {
    #expect(addOptionsBadge(AddOptions(lang: .russian)) == "ru")
    #expect(addOptionsBadge(AddOptions(lang: .english)) == "en")
    #expect(addOptionsBadge(AddOptions(lang: .auto)) == "авто")
    #expect(addOptionsBadge(AddOptions(keepMedia: true)) == "с видео")
    #expect(addOptionsBadge(AddOptions(now: true)) == "сразу")
    #expect(addOptionsBadge(AddOptions(lang: .russian, now: true)) == "ru · сразу")
    #expect(
      addOptionsBadge(AddOptions(lang: .russian, keepMedia: true, now: true))
        == "ru · с видео · сразу")
  }
}
