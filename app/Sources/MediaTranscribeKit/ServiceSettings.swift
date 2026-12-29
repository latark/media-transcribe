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
  /// Чем расшифровывать (ADR 0009): `auto`, `local`, `krisp`. У старой службы поля нет — `krisp`, как было.
  public var engine: String
  /// Что делать в `auto`, если Krisp отказал: `local` — расшифровать на Mac, `pause` — пауза очереди.
  public var krispFailure: String
  /// Модель на Mac: `auto`, `parakeet` или `gigaam` (GigaAM для языка задания).
  public var localModel: String
  /// Пусто — расшифровка на Mac готова; иначе что сделать (`media-transcribe setup`).
  public var localHint: String
  /// Служба знает настройки движка (ADR 0009); у старой их нет, и выбор в окне не показывается.
  public var hasEngine = true
  /// Общие термины (`hotwords`): имена, названия, английские слова — их применяет только Parakeet.
  public var hotwords: [String]
  /// Служба знает термины (контракт 1.3); у старой поля нет, и поле в окне не показывается.
  public var hasHotwords = true
  /// Спрашивать ли о новой версии раз в сутки (контракт 1.10); `nil` — служба этого не умеет.
  public var updateCheck: Bool?

  enum CodingKeys: String, CodingKey {
    case extraHosts = "extra_hosts"
    case krispLimitBytes = "krisp_limit_bytes"
    case krispLimitDefaultBytes = "krisp_limit_default_bytes"
    case knownSites = "known_sites"
    case engine
    case krispFailure = "krisp_failure"
    case localModel = "local_model"
    case localHint = "local_hint"
    case hotwords
    case updateCheck = "update_check"
  }

  public init(
    extraHosts: [String] = [], krispLimitBytes: Int, krispLimitDefaultBytes: Int,
    knownSites: [KnownSite] = [], engine: String = EngineMode.auto,
    krispFailure: String = KrispFailure.local, localModel: String = LocalModel.auto,
    localHint: String = "", hotwords: [String] = []
  ) {
    self.extraHosts = extraHosts
    self.krispLimitBytes = krispLimitBytes
    self.krispLimitDefaultBytes = krispLimitDefaultBytes
    self.knownSites = knownSites
    self.engine = engine
    self.krispFailure = krispFailure
    self.localModel = localModel
    self.localHint = localHint
    self.hotwords = hotwords
  }

  public init(from decoder: Decoder) throws {
    let c = try decoder.container(keyedBy: CodingKeys.self)
    extraHosts = try c.decode([String].self, forKey: .extraHosts)
    krispLimitBytes = try c.decode(Int.self, forKey: .krispLimitBytes)
    krispLimitDefaultBytes = try c.decode(Int.self, forKey: .krispLimitDefaultBytes)
    knownSites = try c.decodeIfPresent([KnownSite].self, forKey: .knownSites) ?? []
    // Служба до ADR 0009 расшифровывала только в Krisp: без полей — так и показываем.
    hasEngine = c.contains(.engine)
    engine = try c.decodeIfPresent(String.self, forKey: .engine) ?? EngineMode.krisp
    krispFailure = try c.decodeIfPresent(String.self, forKey: .krispFailure) ?? KrispFailure.pause
    // служба контракта 1.1 поля auto не знает: без поля — прежнее умолчание
    localModel = try c.decodeIfPresent(String.self, forKey: .localModel) ?? LocalModel.parakeet
    localHint = try c.decodeIfPresent(String.self, forKey: .localHint) ?? ""
    hasHotwords = c.contains(.hotwords)
    hotwords = try c.decodeIfPresent([String].self, forKey: .hotwords) ?? []
    updateCheck = try c.decodeIfPresent(Bool.self, forKey: .updateCheck)
  }
}

/// Режим движка (`engine`).
public nonisolated enum EngineMode {
  public static let auto = "auto"
  public static let local = "local"
  public static let krisp = "krisp"
  /// Значения и подписи для выбора в окне настроек.
  public static let choices: [(value: String, title: String)] = [
    (auto, "Сам: Krisp, если подключён, иначе на Mac"),
    (local, "Только на Mac"),
    (krisp, "Только Krisp"),
  ]
}

/// Что делать в режиме `auto`, если Krisp отказал (`krisp_failure`).
public nonisolated enum KrispFailure {
  public static let local = "local"
  public static let pause = "pause"
  public static let choices: [(value: String, title: String)] = [
    (local, "Расшифровать на Mac"),
    (pause, "Поставить очередь на паузу"),
  ]
}

/// Модель расшифровки на Mac (`local_model`).
public nonisolated enum LocalModel {
  public static let auto = "auto"
  public static let parakeet = "parakeet"
  public static let tinyasr = "tinyasr"
  public static let gigaam = "gigaam"
  /// GigaAM Multilingual v2 — модель задания не на русском и не на английском; значения настройки у неё нет.
  public static let gigaamMulti = "gigaam-multi"
  public static let choices: [(value: String, title: String)] = [
    (auto, "Авто (по свободной памяти и языку)"),
    (parakeet, "Parakeet v3 — быстрее, нужно ~3 ГБ памяти"),
    (tinyasr, "TinyASR — самая лёгкая, ~0,3 ГБ памяти"),
    (gigaam, "GigaAM v4 — медленнее, ~2 ГБ памяти"),
  ]
}

/// Подпись движка задания для строки и подробностей: «Krisp», «на Mac (Parakeet)»,
/// «на Mac (GigaAM: Parakeet не хватило памяти)», «на Mac вместо Krisp: <причина>»; движок ещё не выбран — `nil`.
public nonisolated func jobEngineText(_ job: Job) -> String? {
  guard let engine = job.engine else { return nil }
  if engine == EngineMode.krisp { return "Krisp" }
  let name =
    switch job.model {
    case LocalModel.parakeet?: "Parakeet"
    case LocalModel.tinyasr?: "TinyASR"
    case LocalModel.gigaam?: "GigaAM"
    case LocalModel.gigaamMulti?: "GigaAM Multilingual"
    case let other?: other
    case nil: ""
    }
  let swap =
    job.modelFallback.map {
      ": \($0.from == LocalModel.tinyasr ? "TinyASR" : "Parakeet") \($0.reason)"
    } ?? ""
  let base = name.isEmpty ? "на Mac" : "на Mac (\(name)\(swap))"
  guard let fallback = job.engineFallback else { return base }
  return "\(base) вместо Krisp: \(humanError(code: fallback.reason, message: fallback.message))"
}

/// Пометка в строке задания: Krisp отказал, и задание расшифровано на Mac; иначе `nil` (без пометки).
public nonisolated func jobFallbackNote(_ job: Job) -> String? {
  guard let fallback = job.engineFallback else { return nil }
  return
    "Krisp не ответил — расшифровано на Mac. \(humanError(code: fallback.reason, message: fallback.message))"
}

/// Подсказка под выбором движка: что сделать, если расшифровка на Mac не поставлена; пусто — подсказки нет.
public nonisolated func localHintText(_ settings: ServiceSettings) -> String? {
  guard !settings.localHint.isEmpty, settings.engine != EngineMode.krisp else { return nil }
  return "Расшифровка на Mac не готова: \(settings.localHint)."
}

/// Термины из поля ввода: через запятую, точку с запятой или с новой строки (пробел — внутри термина: «Claude
/// Code»); пробелы подряд схлопываются, пустые и повторы без учёта регистра убираются. Проверку длины делает служба.
public nonisolated func parseHotwords(_ text: String) -> [String] {
  var seen = Set<String>()
  var out: [String] = []
  for raw in text.components(separatedBy: CharacterSet(charactersIn: ",;\n")) {
    let term = raw.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    if term.isEmpty || !seen.insert(term.lowercased()).inserted { continue }
    out.append(term)
  }
  return out
}

public nonisolated func hotwordsText(_ terms: [String]) -> String { terms.joined(separator: ", ") }

/// Подпись под полем терминов.
public nonisolated let hotwordsHintText =
  "Имена, названия, английские слова через запятую. Parakeet и TinyASR учитывают их при расшифровке; после любого движка похожие по звучанию слова исправляются."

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
