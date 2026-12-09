import Foundation

/// Строка в окне меню про тревогу, которой нет в списке заданий (пауза Krisp, мало места, сбой корзины, проба).
public nonisolated struct FeedAlert: Sendable, Equatable, Identifiable {
  public var id: Int
  /// Служебный ключ: одна и та же тревога заменяет прежнюю, а не копится.
  public var key: String
  public var code: String
  public var job: Int?
  public var level: AlertLevel
  public var title: String
  public var body: String
}

/// Последние тревоги без задания: до `limit` штук, новые сверху, только в памяти приложения.
public nonisolated struct AlertFeed: Sendable, Equatable {
  public static let limit = 3
  public private(set) var items: [FeedAlert] = []
  private var nextID = 1

  public init() {}

  /// Тревога попадает в строку, если у неё нет задания или задания нет в списке (отменено, убрано):
  /// у видимого задания причина написана в самой строке задания.
  public static func belongs(_ alert: Alert, visibleJobIDs: Set<Int>) -> Bool {
    guard let job = alert.job else { return true }
    return !visibleJobIDs.contains(job)
  }

  public mutating func add(_ alert: Alert, jobTitle: String? = nil, visibleJobIDs: Set<Int>) {
    guard Self.belongs(alert, visibleJobIDs: visibleJobIDs) else { return }
    let text = notificationContent(for: alert, jobTitle: jobTitle)
    items.removeAll { $0.key == text.identifier }
    items.insert(
      FeedAlert(
        id: nextID, key: text.identifier, code: alert.code, job: alert.job, level: alert.level,
        title: text.title, body: text.body),
      at: 0)
    nextID += 1
    if items.count > Self.limit { items.removeLast(items.count - Self.limit) }
  }

  /// Кнопка «Скрыть».
  public mutating func dismiss(id: Int) {
    items.removeAll { $0.id == id }
  }

  /// Пауза из-за Krisp или моста снята — её тревога больше не нужна.
  public mutating func resolve(activePauseReasons: [String]) {
    items.removeAll {
      $0.job == nil && $0.level == .critical && !activePauseReasons.contains($0.code)
    }
  }
}
