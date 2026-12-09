import Foundation

extension LanguageChoice {
  /// Короткое название для пометки рядом с кнопкой настроек.
  public nonisolated var badge: String {
    switch self {
    case .platform: "как у площадки"
    case .russian: "ru"
    case .english: "en"
    case .auto: "авто"
    }
  }

  /// Подсказка в одну строку для меню настроек.
  public static let menuHint = "Для русской речи выберите язык сами"
}

/// Пометка рядом с кнопкой настроек: что выбрано не «как обычно», одной строкой («ru · сразу»).
/// `nil` — всё по умолчанию, пометки нет. Режим снимков и интервал в неё не входят: у них свой выбор в строке.
public nonisolated func addOptionsBadge(_ options: AddOptions) -> String? {
  var parts: [String] = []
  if options.lang != .platform { parts.append(options.lang.badge) }
  if options.keepMedia { parts.append("с видео") }
  if options.now { parts.append("сразу") }
  return parts.isEmpty ? nil : parts.joined(separator: " · ")
}
