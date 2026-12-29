import Foundation

/// Язык расшифровки в форме добавления.
public nonisolated enum LanguageChoice: String, CaseIterable, Sendable, Identifiable {
  /// Как у площадки: службе язык не передаём, она берёт его из сведений о записи.
  case platform
  case russian
  case english
  case auto

  public var id: String { rawValue }

  /// Значение поля `lang` в `add`; `nil` — не передавать.
  public var wire: String? {
    switch self {
    case .platform: nil
    case .russian: "ru"
    case .english: "en"
    case .auto: "auto"
    }
  }

  public var title: String {
    switch self {
    case .platform: "Как у площадки"
    case .russian: "Русский"
    case .english: "Английский"
    case .auto: "Определить автоматически"
    }
  }

  /// Подсказка: автоопределение русского ненадёжно.
  public static let hint =
    "Для русской речи лучше выбрать язык сами: автоопределение её нередко путает с другими языками."
}

/// Настройки задания из формы добавления (`add`).
public nonisolated struct AddOptions: Sendable, Equatable {
  public var frames: FramesMode = .slides
  /// Шаг в секундах для режима `interval`.
  public var every: Int?
  public var lang: LanguageChoice = .platform
  /// Сохранить исходное видео рядом с расшифровкой (`keep_media`).
  public var keepMedia = false
  /// Расшифровать сразу, без ожидания других заданий (`now`).
  public var now = false
  /// Расшифровать заново, даже если такая запись уже есть (`again`).
  public var again = false

  public init(
    frames: FramesMode = .slides, every: Int? = nil, lang: LanguageChoice = .platform,
    keepMedia: Bool = false, now: Bool = false, again: Bool = false
  ) {
    self.frames = frames
    self.every = every
    self.lang = lang
    self.keepMedia = keepMedia
    self.now = now
    self.again = again
  }
}

/// Возможности службы из `hello` (`caps`); у старой службы список пуст.
public nonisolated enum ServiceCap {
  /// `add` сверяется с реестром «уже расшифровывали».
  public static let check = "check"
  /// Операция `decide`: решение по заданию, которое ждёт из-за похожей записи.
  public static let decide = "decide"
  /// `add` с `again`: расшифровать заново.
  public static let again = "again"
  /// `add` с `keep_media`: сохранить исходное видео.
  public static let keepMedia = "keep_media"
  /// `add` с `lang`: язык речи.
  public static let lang = "lang"
  /// `krisp_space` из кэша службы с временем замера.
  public static let spaceCached = "space_cached"
  /// Операция `show`: сведения о задании или записи реестра (её читает CLI; приложение не использует).
  public static let show = "show"
  /// Движок расшифровки (ADR 0009): настройки `engine`, `krisp_failure`, `local_model`, поля движка в задании.
  public static let engine = "engine"
  /// Термины для Parakeet (контракт 1.3): настройка `hotwords`, `hotwords` в `add` и задании.
  public static let hotwords = "hotwords"
  /// Обновление (контракт 1.10): `queue.update`, операции `update_check` и `update`.
  public static let update = "update"
  /// Все возможности, которые приложение знает.
  public static let all = [
    check, decide, again, keepMedia, lang, spaceCached, show, engine, hotwords, update,
  ]
}

/// Аргументы операции `add`: только то, что отличается от умолчаний службы, и `check` — сверка с реестром
/// «уже расшифровывали» (docs/reference/protocol.md, `add`). Необязательные аргументы (`check`, `lang`,
/// `keep_media`, `again`) уходят, только если служба назвала их в `caps`: старая служба неизвестный аргумент
/// молча пропустила бы, и запись встала бы не так, как выбрал человек.
public nonisolated func addArgs(
  target: String, options: AddOptions, caps: Set<String> = []
) -> JSONValue {
  var args: [String: JSONValue] = [
    "target": .string(target), "frames": .string(options.frames.rawValue),
  ]
  if caps.contains(ServiceCap.check) { args["check"] = .bool(true) }
  if options.frames == .interval, let every = options.every { args["every"] = .int(every) }
  if caps.contains(ServiceCap.lang), let lang = options.lang.wire { args["lang"] = .string(lang) }
  if caps.contains(ServiceCap.keepMedia), options.keepMedia { args["keep_media"] = .bool(true) }
  if options.now { args["now"] = .bool(true) }
  if caps.contains(ServiceCap.again), options.again { args["again"] = .bool(true) }
  return .object(args)
}
