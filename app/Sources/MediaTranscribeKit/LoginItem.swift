import Foundation

// Автозапуск: чистые решения без SMAppService, чтобы тестировать без системы.

/// Зеркало `SMAppService.Status`.
public nonisolated enum LoginItemStatus: Sendable, Equatable {
  case notRegistered, enabled, requiresApproval, notFound
}

public nonisolated enum LoginItemAction: Sendable, Equatable {
  case register, nothing
}

/// При запуске регистрируем агента, пока пользователь сам не выключил автозапуск.
/// `enabled` и `requiresApproval` не трогаем: перерегистрация сбрасывает одобрение.
public nonisolated func loginItemAction(status: LoginItemStatus, userDisabled: Bool)
  -> LoginItemAction
{
  guard !userDisabled else { return .nothing }
  // До первой регистрации macOS отвечает «не найден», хотя файл в пакете есть: пробуем и в этом случае.
  return status == .notRegistered || status == .notFound ? .register : .nothing
}

/// Что показывать в настройках: положение переключателя и нужна ли строка «Открыть Настройки».
public nonisolated struct LoginItemPresentation: Sendable, Equatable {
  public let isOn: Bool
  public let needsApproval: Bool
}

public nonisolated func loginItemPresentation(status: LoginItemStatus) -> LoginItemPresentation {
  switch status {
  case .enabled: .init(isOn: true, needsApproval: false)
  case .requiresApproval: .init(isOn: true, needsApproval: true)
  case .notRegistered, .notFound: .init(isOn: false, needsApproval: false)
  }
}

/// Второй экземпляр тихо выходит (код 0), если уже запущен другой процесс с тем же идентификатором.
public nonisolated func shouldYieldToRunningInstance(ownPID: Int32, otherPIDs: [Int32]) -> Bool {
  otherPIDs.contains { $0 != ownPID }
}
