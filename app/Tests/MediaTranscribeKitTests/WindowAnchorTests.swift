import CoreGraphics
import Testing

@testable import MediaTranscribeKit

@Suite struct WindowAnchorTests {
  private let shown = CGRect(x: 100, y: 500, width: 380, height: 300)  // верх 800

  @Test func withoutAnchorNothingMoves() {
    #expect(WindowAnchor().correction(for: shown) == nil)
  }

  @Test func unchangedTopNeedsNoCorrection() {
    var anchor = WindowAnchor()
    anchor.capture(frame: shown)
    #expect(anchor.top == 800)
    #expect(anchor.correction(for: shown) == nil)
  }

  @Test func shrinkingKeepingBottomMovesTopDown() {
    var anchor = WindowAnchor()
    anchor.capture(frame: shown)
    let shrunk = CGRect(x: 100, y: 500, width: 380, height: 220)  // верх 720
    #expect(anchor.correction(for: shrunk) == CGPoint(x: 100, y: 800))
  }

  @Test func growingKeepingBottomMovesTopUp() {
    var anchor = WindowAnchor()
    anchor.capture(frame: shown)
    let grown = CGRect(x: 100, y: 500, width: 380, height: 420)  // верх 920
    #expect(anchor.correction(for: grown) == CGPoint(x: 100, y: 800))
  }

  @Test func subPointJitterIsIgnored() {
    var anchor = WindowAnchor()
    anchor.capture(frame: shown)
    let jitter = CGRect(x: 100, y: 500.3, width: 380, height: 300)
    #expect(anchor.correction(for: jitter) == nil)
  }

  @Test func resetForgetsAnchor() {
    var anchor = WindowAnchor()
    anchor.capture(frame: shown)
    anchor.reset()
    #expect(anchor.top == nil)
    #expect(anchor.correction(for: CGRect(x: 0, y: 0, width: 380, height: 100)) == nil)
  }

  @Test func recaptureTakesNewTop() {
    var anchor = WindowAnchor()
    anchor.capture(frame: shown)
    anchor.capture(frame: CGRect(x: 0, y: 400, width: 380, height: 300))
    #expect(anchor.top == 700)
  }
}
