import Foundation

/// Настройки службы (`settings_get`): то, что раньше правилось только в базе.
public nonisolated struct ServiceSettings: Codable, Sendable, Equatable {
  /// Дополнительные сайты, с которых можно скачивать записи.
  public var extraHosts: [String]
  /// Действующий предел места в Krisp, байт.
  public var krispLimitBytes: Int
  /// Предел по умолчанию (тариф Core), байт.
  public var krispLimitDefaultBytes: Int

  enum CodingKeys: String, CodingKey {
    case extraHosts = "extra_hosts"
    case krispLimitBytes = "krisp_limit_bytes"
    case krispLimitDefaultBytes = "krisp_limit_default_bytes"
  }

  public init(extraHosts: [String] = [], krispLimitBytes: Int, krispLimitDefaultBytes: Int) {
    self.extraHosts = extraHosts
    self.krispLimitBytes = krispLimitBytes
    self.krispLimitDefaultBytes = krispLimitDefaultBytes
  }
}

/// Сайты из поля ввода: через запятую, пробел или с новой строки; пустое — ничего.
public nonisolated func parseHosts(_ text: String) -> [String] {
  let separators = CharacterSet(charactersIn: ",;").union(.whitespacesAndNewlines)
  return text.components(separatedBy: separators).filter { !$0.isEmpty }
}

public nonisolated func hostsText(_ hosts: [String]) -> String { hosts.joined(separator: ", ") }

/// ГБ в поле → байты (десятичные ГБ, как в строке про место); `nil` — не число или не больше нуля.
public nonisolated func limitBytes(fromGB text: String) -> Int? {
  let normalized = text.trimmingCharacters(in: .whitespaces).replacingOccurrences(
    of: ",", with: ".")
  guard let gb = Double(normalized), gb > 0, gb < 100_000 else { return nil }
  return Int((gb * 1_000_000_000).rounded())
}

/// Байты → ГБ для поля: «10», «7,5».
public nonisolated func limitGBText(_ bytes: Int) -> String {
  let gb = Double(bytes) / 1_000_000_000
  let text = gb == gb.rounded() ? String(Int(gb)) : String(format: "%.1f", gb)
  return text.replacingOccurrences(of: ".", with: ",")
}

/// Подсказка под полем дополнительных сайтов.
public nonisolated let hostsHelp =
  "Домены через запятую, например example.org. Нужны для сайтов, которых нет в списке известных."
