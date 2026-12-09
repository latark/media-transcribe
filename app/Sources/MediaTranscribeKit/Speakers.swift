import Foundation

/// Один спикер в окне «Имена спикеров».
public nonisolated struct SpeakerEntry: Sendable, Equatable, Identifiable {
  /// Ключ как в подписи расшифровки: «2», у записи из кусков «1:2».
  public var key: String
  /// Подпись, которую служба сейчас ставит в расшифровке.
  public var label: String
  /// Что в поле имени: пусто, если у спикера пока подпись по умолчанию.
  public var name: String
  public var id: String { key }

  public init(key: String, label: String) {
    self.key = key
    self.label = label
    self.name = isDefaultSpeakerLabel(label, key: key) ? "" : label
  }
}

/// «Спикер 2» и «Speaker 2» — подписи по умолчанию, а не имена людей.
public nonisolated func isDefaultSpeakerLabel(_ label: String, key: String) -> Bool {
  let t = label.trimmingCharacters(in: .whitespaces)
  return t == "Спикер \(key)" || t == "Speaker \(key)"
}

/// Ключи спикеров по порядку: «1», «2», «10», затем «1:1», «1:2», «2:1».
public nonisolated func speakerEntries(_ labels: [String: String]) -> [SpeakerEntry] {
  func order(_ key: String) -> [Int] {
    key.split(separator: ":").map { Int($0) ?? Int.max }
  }
  return labels.keys.sorted { a, b in
    let (x, y) = (order(a), order(b))
    return x == y ? a < b : x.lexicographicallyPrecedes(y)
  }.map { SpeakerEntry(key: $0, label: labels[$0] ?? "") }
}

/// Что отправить в `speakers`: только изменённые имена; очищенное поле — снова подпись по умолчанию.
public nonisolated func speakerChanges(
  original: [SpeakerEntry], edited: [SpeakerEntry]
) -> [String: String] {
  let before = Dictionary(uniqueKeysWithValues: original.map { ($0.key, $0.name) })
  var out: [String: String] = [:]
  for entry in edited {
    let name = entry.name.trimmingCharacters(in: .whitespaces)
    if before[entry.key] != name { out[entry.key] = name }
  }
  return out
}

struct SpeakersResult: Codable, Sendable, Equatable {
  var speakers: [String: String]
}
