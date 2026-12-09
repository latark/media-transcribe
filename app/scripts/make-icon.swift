#!/usr/bin/env swift
// Рисует значок приложения: скруглённый квадрат по сетке Apple, градиент и мотив
// «звуковая волна → строки текста». Без зависимостей (AppKit).
// Запуск: swift make-icon.swift <папка-вывода>
// Создаёт <папка>/AppIcon.iconset (PNG 16…1024, @1x/@2x); дальше `iconutil -c icns`.
import AppKit

func render(pixels: Int) -> Data {
  let rep = NSBitmapImageRep(
    bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels, bitsPerSample: 8,
    samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
    bytesPerRow: 0, bitsPerPixel: 0)!
  NSGraphicsContext.saveGraphicsState()
  NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
  let ctx = NSGraphicsContext.current!.cgContext
  // Рисуем в сетке 1024×1024.
  let s = CGFloat(pixels) / 1024
  ctx.scaleBy(x: s, y: s)

  // Тело: 824×824 с отступом 100, радиус как у иконок macOS.
  let body = CGRect(x: 100, y: 100, width: 824, height: 824)
  let path = CGPath(
    roundedRect: body, cornerWidth: 184, cornerHeight: 184, transform: nil)

  // Мягкая тень под телом.
  ctx.saveGState()
  ctx.setShadow(
    offset: CGSize(width: 0, height: -12), blur: 28,
    color: CGColor(gray: 0, alpha: 0.28))
  ctx.addPath(path)
  ctx.setFillColor(CGColor(gray: 0.3, alpha: 1))
  ctx.fillPath()
  ctx.restoreGState()

  // Градиент сверху вниз: светлый голубой → индиго.
  ctx.saveGState()
  ctx.addPath(path)
  ctx.clip()
  let space = CGColorSpaceCreateDeviceRGB()
  let colors =
    [
      CGColor(red: 0.36, green: 0.67, blue: 0.98, alpha: 1),
      CGColor(red: 0.24, green: 0.31, blue: 0.86, alpha: 1),
    ] as CFArray
  let gradient = CGGradient(colorsSpace: space, colors: colors, locations: [0, 1])!
  ctx.drawLinearGradient(
    gradient, start: CGPoint(x: 512, y: 924), end: CGPoint(x: 512, y: 100), options: [])
  // Блик: тонкая светлая кромка сверху.
  let sheen =
    [
      CGColor(gray: 1, alpha: 0.22), CGColor(gray: 1, alpha: 0),
    ] as CFArray
  let g2 = CGGradient(colorsSpace: space, colors: sheen, locations: [0, 1])!
  ctx.drawLinearGradient(
    g2, start: CGPoint(x: 512, y: 924), end: CGPoint(x: 512, y: 620), options: [])
  ctx.restoreGState()

  // Символ: три столбика волны слева, три строки текста справа. Белый, с лёгкой тенью.
  ctx.saveGState()
  ctx.setShadow(
    offset: CGSize(width: 0, height: -6), blur: 14, color: CGColor(gray: 0, alpha: 0.22))
  ctx.setFillColor(CGColor(gray: 1, alpha: 0.97))
  let barW: CGFloat = 62
  let bars: [(x: CGFloat, h: CGFloat)] = [(234, 200), (326, 400), (418, 270)]
  for b in bars {
    let r = CGRect(x: b.x, y: 512 - b.h / 2, width: barW, height: b.h)
    ctx.addPath(CGPath(roundedRect: r, cornerWidth: barW / 2, cornerHeight: barW / 2, transform: nil))
    ctx.fillPath()
  }
  let lineH: CGFloat = 62
  let lines: [(y: CGFloat, w: CGFloat)] = [(640, 250), (512, 250), (384, 170)]
  for l in lines {
    let r = CGRect(x: 540, y: l.y - lineH / 2, width: l.w, height: lineH)
    ctx.addPath(CGPath(roundedRect: r, cornerWidth: lineH / 2, cornerHeight: lineH / 2, transform: nil))
    ctx.fillPath()
  }
  ctx.restoreGState()

  NSGraphicsContext.restoreGraphicsState()
  return rep.representation(using: .png, properties: [:])!
}

guard CommandLine.arguments.count == 2 else {
  FileHandle.standardError.write(Data("usage: make-icon.swift <out-dir>\n".utf8))
  exit(2)
}
let set = URL(fileURLWithPath: CommandLine.arguments[1]).appendingPathComponent("AppIcon.iconset")
try? FileManager.default.removeItem(at: set)
try FileManager.default.createDirectory(at: set, withIntermediateDirectories: true)
for base in [16, 32, 128, 256, 512] {
  try render(pixels: base).write(to: set.appendingPathComponent("icon_\(base)x\(base).png"))
  try render(pixels: base * 2).write(
    to: set.appendingPathComponent("icon_\(base)x\(base)@2x.png"))
}
print("OK \(set.path)")
