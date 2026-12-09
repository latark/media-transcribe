import Testing

@testable import MediaTranscribeKit

@Suite("Автозапуск")
struct LoginItemTests {
  @Test func registersOnFirstLaunch() {
    #expect(loginItemAction(status: .notRegistered, userDisabled: false) == .register)
  }

  @Test func respectsUserOptOut() {
    #expect(loginItemAction(status: .notRegistered, userDisabled: true) == .nothing)
  }

  @Test func leavesRegisteredAndPendingAlone() {
    for status in [LoginItemStatus.enabled, .requiresApproval, .notFound] {
      #expect(loginItemAction(status: status, userDisabled: false) == .nothing, "\(status)")
    }
  }

  @Test func presentationByStatus() {
    #expect(loginItemPresentation(status: .enabled) == .init(isOn: true, needsApproval: false))
    #expect(
      loginItemPresentation(status: .requiresApproval) == .init(isOn: true, needsApproval: true))
    #expect(loginItemPresentation(status: .notRegistered).isOn == false)
    #expect(loginItemPresentation(status: .notFound).isOn == false)
  }

  @Test func secondInstanceYields() {
    #expect(shouldYieldToRunningInstance(ownPID: 5, otherPIDs: [5]) == false)
    #expect(shouldYieldToRunningInstance(ownPID: 5, otherPIDs: []) == false)
    #expect(shouldYieldToRunningInstance(ownPID: 5, otherPIDs: [5, 9]) == true)
  }
}
