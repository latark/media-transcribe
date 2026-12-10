import AppKit
import MediaTranscribeKit

/// Значок строки меню: тот же мотив, что у иконки приложения (волна → строки текста),
/// шаблонное изображение 18 pt — система красит его под тему меню. Состояние — пометка
/// в правом нижнем углу с прозрачной «подушкой» вокруг, а не замена чужим символом.
enum MenuBarGlyph {
  /// Пять картинок на весь процесс: SwiftUI спрашивает значок при каждой перерисовке, рисовать заново незачем.
  private static let cache: [IconBadge: NSImage] = Dictionary(
    uniqueKeysWithValues: IconBadge.allCases.map { ($0, draw($0)) })

  static func image(for badge: IconBadge) -> NSImage { cache[badge] ?? draw(badge) }

  private static func draw(_ badge: IconBadge) -> NSImage {
    let image = NSImage(size: NSSize(width: 18, height: 18), flipped: false) { _ in
      guard let ctx = NSGraphicsContext.current?.cgContext else { return false }
      ctx.setFillColor(CGColor(gray: 0, alpha: 1))
      let w: CGFloat = 1.8
      // Три столбика волны слева (центр по вертикали — 9).
      for (x, h) in [(1.6, 6.0), (4.3, 12.0), (7.0, 8.0)] as [(CGFloat, CGFloat)] {
        fillPill(ctx, CGRect(x: x, y: 9 - h / 2, width: w, height: h))
      }
      // Три строки текста справа; с пометкой нижнюю строку занимает она сама.
      let rows: [(CGFloat, CGFloat)] = [(14.0, 6.4), (10.6, 6.4), (5.0, 4.2)]
      for (y, len) in rows.prefix(badge == .none ? 3 : 2) {
        fillPill(ctx, CGRect(x: 10.2, y: y - w / 2, width: len, height: w))
      }
      drawBadge(badge, ctx, center: CGPoint(x: 14.0, y: 4.6))
      return true
    }
    image.isTemplate = true
    return image
  }

  private static func fillPill(_ ctx: CGContext, _ r: CGRect) {
    let radius = min(r.width, r.height) / 2
    ctx.addPath(CGPath(roundedRect: r, cornerWidth: radius, cornerHeight: radius, transform: nil))
    ctx.fillPath()
  }

  private static func drawBadge(_ badge: IconBadge, _ ctx: CGContext, center c: CGPoint) {
    guard badge != .none else { return }
    // Вырез вокруг пометки, чтобы она не сливалась с линиями.
    ctx.saveGState()
    ctx.setBlendMode(.clear)
    ctx.fillEllipse(in: CGRect(x: c.x - 4.2, y: c.y - 4.2, width: 8.4, height: 8.4))
    ctx.restoreGState()
    ctx.setFillColor(CGColor(gray: 0, alpha: 1))
    ctx.setStrokeColor(CGColor(gray: 0, alpha: 1))
    switch badge {
    case .none:
      break
    case .ring:  // работа: полое колечко
      ctx.setLineWidth(1.3)
      ctx.strokeEllipse(in: CGRect(x: c.x - 2.6, y: c.y - 2.6, width: 5.2, height: 5.2))
    case .pause:  // пауза: две чёрточки
      fillPill(ctx, CGRect(x: c.x - 2.3, y: c.y - 2.6, width: 1.7, height: 5.2))
      fillPill(ctx, CGRect(x: c.x + 0.6, y: c.y - 2.6, width: 1.7, height: 5.2))
    case .alert:  // нужна помощь: круг с вырезанным «!»
      ctx.fillEllipse(in: CGRect(x: c.x - 3.6, y: c.y - 3.6, width: 7.2, height: 7.2))
      ctx.saveGState()
      ctx.setBlendMode(.clear)
      fillPill(ctx, CGRect(x: c.x - 0.5, y: c.y - 0.6, width: 1.0, height: 3.0))
      ctx.fillEllipse(in: CGRect(x: c.x - 0.55, y: c.y - 2.5, width: 1.1, height: 1.1))
      ctx.restoreGState()
    }
  }
}
