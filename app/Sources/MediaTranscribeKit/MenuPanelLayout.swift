import CoreGraphics

/// Где стоит окно меню: под значком в строке меню, верх у нижнего края строки меню.
/// Рамка считается заново от рамки значка при каждом показе и каждой смене размера содержимого,
/// а не от прежнего места окна: так ошибка одного расчёта не переходит в следующий.
/// Координаты экрана AppKit: начало внизу слева, y растёт вверх. Чистая логика без AppKit.
public nonisolated enum MenuPanelLayout {
  /// Отступ от левого и правого края экрана и от его низа, в пунктах.
  public static let edgeInset: CGFloat = 4

  /// Экран: вся рамка и видимая часть (без строки меню и Dock).
  public struct Screen: Equatable, Sendable {
    public var frame: CGRect
    public var visible: CGRect

    public init(frame: CGRect, visible: CGRect) {
      self.frame = frame
      self.visible = visible
    }
  }

  /// Экран значка: тот, где центр рамки значка; иначе — с наибольшим пересечением; иначе nil.
  public static func screen(for statusItem: CGRect, among screens: [Screen]) -> Screen? {
    let center = CGPoint(x: statusItem.midX, y: statusItem.midY)
    if let hit = screens.first(where: { $0.frame.contains(center) }) { return hit }
    let overlapping = screens.map { ($0, $0.frame.intersection(statusItem)) }
      .filter { !$0.1.isNull && $0.1.width * $0.1.height > 0 }
    return overlapping.max { $0.1.width * $0.1.height < $1.1.width * $1.1.height }?.0
  }

  /// Рамка окна меню.
  /// - Parameters:
  ///   - content: размер содержимого окна (ширина и высота SwiftUI-вида).
  ///   - statusItem: рамка окна значка в строке меню (её низ — низ строки меню).
  ///   - screen: экран значка; nil — без прижатия к краям.
  /// Верх окна — низ строки меню. Левый край — у левого края значка; если окно не помещается справа,
  /// его правый край встаёт к правому краю значка, затем окно прижимается к краям экрана.
  /// Высота не больше места до низа экрана, ширина не больше ширины экрана.
  public static func frame(content: CGSize, statusItem: CGRect, screen: Screen?) -> CGRect {
    let top = statusItem.minY
    var width = max(content.width, 1)
    var height = max(content.height, 1)
    var x = statusItem.minX
    if let screen {
      let left = screen.visible.minX + edgeInset
      let right = screen.visible.maxX - edgeInset
      width = max(min(width, right - left), 1)
      height = max(min(height, top - screen.visible.minY - edgeInset), 1)
      if x + width > right { x = min(statusItem.maxX, right) - width }
      x = max(x, left)
    }
    return CGRect(x: x, y: top - height, width: width, height: height)
  }
}
