import CoreGraphics
import Testing

@testable import MediaTranscribeKit

@Suite struct MenuPanelLayoutTests {
  /// Основной экран 1440×900, строка меню 33 pt, Dock снизу 60 pt.
  private let main = MenuPanelLayout.Screen(
    frame: CGRect(x: 0, y: 0, width: 1440, height: 900),
    visible: CGRect(x: 0, y: 60, width: 1440, height: 807))
  /// Второй экран слева от основного, ниже его на 200 pt, без Dock: строка меню 24 pt.
  private let left = MenuPanelLayout.Screen(
    frame: CGRect(x: -1920, y: -200, width: 1920, height: 1080),
    visible: CGRect(x: -1920, y: -200, width: 1920, height: 1056))
  private let content = CGSize(width: 380, height: 300)
  private let inset = MenuPanelLayout.edgeInset

  private func item(x: CGFloat, on screen: MenuPanelLayout.Screen, width: CGFloat = 30) -> CGRect {
    let barBottom = screen.visible.maxY
    return CGRect(x: x, y: barBottom, width: width, height: screen.frame.maxY - barBottom)
  }

  @Test func topIsMenuBarBottom() {
    let icon = item(x: 600, on: main)
    let frame = MenuPanelLayout.frame(content: content, statusItem: icon, screen: main)
    #expect(frame.maxY == 867)
    #expect(frame.minX == 600)
    #expect(frame.size == content)
  }

  @Test func growingAndShrinkingKeepTop() {
    let icon = item(x: 600, on: main)
    for height in [120.0, 300, 520, 180] as [CGFloat] {
      let frame = MenuPanelLayout.frame(
        content: CGSize(width: 380, height: height), statusItem: icon, screen: main)
      #expect(frame.maxY == 867)
      #expect(frame.height == height)
      #expect(frame.minX == 600)
    }
  }

  @Test func nearRightEdgeAlignsToIconRightEdge() {
    let icon = item(x: 1200, on: main)  // 1200 + 380 > 1436
    let frame = MenuPanelLayout.frame(content: content, statusItem: icon, screen: main)
    #expect(frame.maxX == icon.maxX)
    #expect(frame.maxY == 867)
  }

  @Test func neverPastRightEdge() {
    let icon = item(x: 1420, on: main, width: 20)  // правый край значка у края экрана
    let frame = MenuPanelLayout.frame(content: content, statusItem: icon, screen: main)
    #expect(frame.maxX == 1440 - inset)
    #expect(frame.width == 380)
  }

  @Test func neverPastLeftEdge() {
    let icon = item(x: -10, on: main)
    let frame = MenuPanelLayout.frame(content: content, statusItem: icon, screen: main)
    #expect(frame.minX == inset)
  }

  @Test func widerThanScreenIsNarrowedToScreen() {
    let narrow = MenuPanelLayout.Screen(
      frame: CGRect(x: 0, y: 0, width: 300, height: 600),
      visible: CGRect(x: 0, y: 0, width: 300, height: 576))
    let icon = item(x: 200, on: narrow)
    let frame = MenuPanelLayout.frame(content: content, statusItem: icon, screen: narrow)
    #expect(frame.minX == inset)
    #expect(frame.maxX == 300 - inset)
  }

  @Test func tallerThanScreenStopsAboveVisibleBottom() {
    let icon = item(x: 600, on: main)
    let frame = MenuPanelLayout.frame(
      content: CGSize(width: 380, height: 2000), statusItem: icon, screen: main)
    #expect(frame.maxY == 867)
    #expect(frame.minY == 60 + inset)
  }

  @Test func iconOnSecondScreenUsesThatScreen() {
    let icon = item(x: -100, on: left)
    let screen = MenuPanelLayout.screen(for: icon, among: [main, left])
    #expect(screen == left)
    let frame = MenuPanelLayout.frame(content: content, statusItem: icon, screen: screen)
    #expect(frame.maxY == left.visible.maxY)  // 856, а не 867 основного экрана
    #expect(frame.maxX == icon.maxX)  // справа не помещается: правый край к краю значка
    #expect(frame.maxX <= left.visible.maxX - inset)  // и не уходит на соседний экран
  }

  @Test func screenByLargestOverlapWhenCenterOutside() {
    // Центр значка за пределами экранов, но значок задевает основной экран.
    let icon = CGRect(x: 1430, y: 867, width: 40, height: 33)
    #expect(MenuPanelLayout.screen(for: icon, among: [left, main]) == main)
  }

  @Test func noScreenMeansNoClamp() {
    let icon = CGRect(x: 5000, y: 867, width: 30, height: 33)
    #expect(MenuPanelLayout.screen(for: icon, among: [main, left]) == nil)
    let frame = MenuPanelLayout.frame(content: content, statusItem: icon, screen: nil)
    #expect(frame == CGRect(x: 5000, y: 567, width: 380, height: 300))
  }
}
