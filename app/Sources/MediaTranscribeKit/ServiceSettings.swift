import Foundation

/// Известная площадка из белого списка службы (поле `known_sites` ответа `settings_get`): только чтение.
public nonisolated struct KnownSite: Codable, Sendable, Equatable, Identifiable {
  public var site: String
  public var title: String
  public var domains: [String]
  public var id: String { site }

  public init(site: String, title: String, domains: [String]) {
    self.site = site
    self.title = title
    self.domains = domains
  }
}

/// Настройки службы (`settings_get`): то, что раньше правилось только в базе.
public nonisolated struct ServiceSettings: Codable, Sendable, Equatable {
  /// Дополнительные сайты, с которых можно скачивать записи.
  public var extraHosts: [String]
  /// Действующий предел места в Krisp, байт.
  public var krispLimitBytes: Int
  /// Предел по умолчанию (тариф Core), байт.
  public var krispLimitDefaultBytes: Int
  /// Известные площадки; у старой службы поля нет — пусто.
  public var knownSites: [KnownSite]

  enum CodingKeys: String, CodingKey {
    case extraHosts = "extra_hosts"
    case krispLimitBytes = "krisp_limit_bytes"
    case krispLimitDefaultBytes = "krisp_limit_default_bytes"
    case knownSites = "known_sites"
  }

  public init(
    extraHosts: [String] = [], krispLimitBytes: Int, krispLimitDefaultBytes: Int,
    knownSites: [KnownSite] = []
  ) {
    self.extraHosts = extraHosts
    self.krispLimitBytes = krispLimitBytes
    self.krispLimitDefaultBytes = krispLimitDefaultBytes
    self.knownSites = knownSites
  }

  public init(from decoder: Decoder) throws {
    let c = try decoder.container(keyedBy: CodingKeys.self)
    extraHosts = try c.decode([String].self, forKey: .extraHosts)
    krispLimitBytes = try c.decode(Int.self, forKey: .krispLimitBytes)
    krispLimitDefaultBytes = try c.decode(Int.self, forKey: .krispLimitDefaultBytes)
    knownSites = try c.decodeIfPresent([KnownSite].self, forKey: .knownSites) ?? []
  }
}

/// Сайты из поля ввода: через запятую, пробел или с новой строки; пустое — ничего. Из каждого адреса убираются
/// схема (`https://`), путь, запрос, порт и точка в конце; регистр — нижний.
public nonisolated func parseHosts(_ text: String) -> [String] {
  let separators = CharacterSet(charactersIn: ",;").union(.whitespacesAndNewlines)
  return text.components(separatedBy: separators).compactMap(cleanHost)
}

/// Один адрес из ввода → домен: `https://Example.org/путь?q=1` → `example.org`; пусто — `nil`.
public nonisolated func cleanHost(_ raw: String) -> String? {
  var host = raw.lowercased()
  if let r = host.range(of: "://") { host = String(host[r.upperBound...]) }
  if let i = host.firstIndex(where: { "/?#".contains($0) }) { host = String(host[..<i]) }
  if let at = host.lastIndex(of: "@") { host = String(host[host.index(after: at)...]) }
  if let colon = host.firstIndex(of: ":") { host = String(host[..<colon]) }
  host = host.trimmingCharacters(in: CharacterSet(charactersIn: "."))
  return host.isEmpty ? nil : host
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

/// Итог попытки добавить сайт из поля ввода.
public nonisolated enum AddHostOutcome: Equatable, Sendable {
  /// Поле пустое: ничего не делать.
  case empty
  /// Всё уже есть в известных площадках или среди ваших сайтов: запрос не нужен.
  case alreadyListed
  /// Новый список ваших сайтов для сохранения.
  case add([String])
}

/// Подсказка, когда сайт уже есть в списке.
public nonisolated let hostAlreadyListedText = "Этот сайт уже в списке."

/// Домен уже известен: совпадает с доменом известной площадки или является его поддоменом.
public nonisolated func isKnownHost(_ host: String, known: [KnownSite]) -> Bool {
  known.contains { site in
    site.domains.contains { host == $0 || host.hasSuffix("." + $0) }
  }
}

/// Добавление сайта из поля: чистит ввод (`parseHosts`), отбрасывает уже известные и уже добавленные.
public nonisolated func addHost(_ text: String, known: [KnownSite], mine: [String])
  -> AddHostOutcome
{
  let parsed = parseHosts(text)
  if parsed.isEmpty { return .empty }
  var result = mine
  for host in parsed where !result.contains(host) && !isKnownHost(host, known: known) {
    result.append(host)
  }
  return result == mine ? .alreadyListed : .add(result)
}

/// Список ваших сайтов без одного домена.
public nonisolated func removeHost(_ host: String, from mine: [String]) -> [String] {
  mine.filter { $0 != host }
}

/// Подпись известной площадки: домены через запятую.
public nonisolated func knownSiteDomainsText(_ site: KnownSite) -> String {
  site.domains.joined(separator: ", ")
}
