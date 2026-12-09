import CoreGraphics

/// Верхняя точка окна меню. У NSWindow начало координат внизу, а MenuBarExtra(.window) при смене
/// высоты содержимого держит нижний край: окно отрывается от строки меню. Запоминаем верх при показе
/// и после каждого изменения размера возвращаем его на место. Чистая логика без AppKit.
public nonisolated struct WindowAnchor: Equatable, Sendable {
  /// Допуск в пунктах: меньшее смещение не двигаем, чтобы не гонять окно из-за округления.
  public static let tolerance: CGFloat = 0.5

  public private(set) var top: CGFloat?

  public init(top: CGFloat? = nil) { self.top = top }

  /// Окно показано или передвинуто, не меняя размер: текущий верх — новый якорь.
  public mutating func capture(frame: CGRect) { top = frame.maxY }

  /// Окно скрыто: следующий показ задаст якорь заново.
  public mutating func reset() { top = nil }

  /// Верхняя левая точка, куда надо вернуть окно после смены размера; nil — двигать не нужно.
  public func correction(for frame: CGRect) -> CGPoint? {
    guard let top, abs(frame.maxY - top) > Self.tolerance else { return nil }
    return CGPoint(x: frame.minX, y: top)
  }
}
