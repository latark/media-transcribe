import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("Тревоги в окне меню")
struct AlertFeedTests {
  private func alert(_ code: String, title: String = "В Krisp мало места", job: Int? = nil)
    -> Alert
  {
    Alert(level: .warning, code: code, title: title, body: "x", job: job)
  }

  @Test func keepsLastThreeNewestFirst() {
    var feed = AlertFeed()
    for code in ["A", "B", "C", "D"] { feed.add(alert(code), visibleJobIDs: []) }
    #expect(feed.items.map(\.code) == ["D", "C", "B"])
  }

  @Test func sameAlertReplacesOlderOne() {
    var feed = AlertFeed()
    feed.add(alert("KRISP_NO_SPACE"), visibleJobIDs: [])
    feed.add(alert("NO_BRIDGE"), visibleJobIDs: [])
    feed.add(alert("KRISP_NO_SPACE"), visibleJobIDs: [])
    #expect(feed.items.map(\.code) == ["KRISP_NO_SPACE", "NO_BRIDGE"])
  }

  @Test func alertOfVisibleJobStaysInItsRow() {
    var feed = AlertFeed()
    feed.add(alert("UNAVAILABLE", job: 4), visibleJobIDs: [4])
    #expect(feed.items.isEmpty)
    // Задание убрано из списка: тревога нужна.
    feed.add(alert("NO_BRIDGE", job: 5), visibleJobIDs: [4])
    #expect(feed.items.count == 1)
  }

  @Test func dismissRemovesOnlyThatRow() {
    var feed = AlertFeed()
    feed.add(alert("A"), visibleJobIDs: [])
    feed.add(alert("B"), visibleJobIDs: [])
    feed.dismiss(id: feed.items[0].id)
    #expect(feed.items.map(\.code) == ["A"])
  }

  @Test func resolvedPauseAlertGoesAway() {
    var feed = AlertFeed()
    feed.add(
      Alert(
        level: .critical, code: "NO_BRIDGE", title: "Расшифровка на паузе: проба Krisp", body: ""),
      visibleJobIDs: [])
    feed.add(alert("KRISP_NO_SPACE"), visibleJobIDs: [])
    feed.resolve(activePauseReasons: ["NO_BRIDGE"])
    #expect(feed.items.count == 2)
    feed.resolve(activePauseReasons: [])
    #expect(feed.items.map(\.code) == ["KRISP_NO_SPACE"])
  }

  @Test func textIsHumanReadable() {
    var feed = AlertFeed()
    feed.add(alert("KRISP_NO_SPACE"), visibleJobIDs: [])
    #expect(feed.items[0].body == "Удалите ненужные записи в Krisp.")
  }
}
