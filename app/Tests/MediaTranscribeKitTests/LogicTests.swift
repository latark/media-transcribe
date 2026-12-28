import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("Иконка по очереди")
struct IconTests {
  private func job(_ state: String) -> Job { Job(id: 1, state: state) }

  @Test func noServiceNeedsHelp() {
    #expect(iconState(connected: false, queue: nil, jobs: []) == .needsHelp)
    #expect(iconState(connected: false, queue: Queue(), jobs: []) == .needsHelp)
    #expect(iconState(connected: true, queue: nil, jobs: []) == .needsHelp)
  }

  @Test func idleWhenNothingToDo() {
    #expect(iconState(connected: true, queue: Queue(), jobs: [job("done")]) == .idle)
  }

  @Test func workingWhenRunningOrQueued() {
    #expect(iconState(connected: true, queue: Queue(running: 1), jobs: []) == .working)
    #expect(iconState(connected: true, queue: Queue(queued: 2), jobs: []) == .working)
  }

  @Test func pausedByUserPowerThermal() {
    for reason in ["user", "power", "thermal"] {
      let q = Queue(paused: true, pauseReasons: [reason], running: 0, queued: 3)
      #expect(iconState(connected: true, queue: q, jobs: []) == .paused, "\(reason)")
    }
  }

  @Test func systemPauseNeedsHelp() {
    for code in [
      "NOT_LOGGED_IN", "SHAPE", "KRISP_NO_SPACE", "DISK_FULL", "NO_BRIDGE",
      "AMBIGUOUS_PROFILE", "PROFILE_NOT_RUNNING", "WRONG_PROFILE",
    ] {
      let q = Queue(paused: true, pauseReasons: [code])
      #expect(iconState(connected: true, queue: q, jobs: []) == .needsHelp, "\(code)")
    }
  }

  @Test func deadJobOrBrokenKrispNeedsHelp() {
    #expect(iconState(connected: true, queue: Queue(), jobs: [job("dead")]) == .needsHelp)
    let q = Queue(krisp: KrispStatus(ok: false))
    #expect(iconState(connected: true, queue: q, jobs: []) == .needsHelp)
  }

  @Test func badgesAreDistinctAndIdleIsBare() {
    let badges = IconState.allCases.map(\.badge)
    #expect(badges.count == 4)
    for (i, a) in badges.enumerated() {
      for b in badges[(i + 1)...] { #expect(a != b) }
    }
    #expect(IconState.idle.badge == .none)
    #expect(IconState.needsHelp.badge == .alert)
    #expect(IconState.paused.badge == .pause)
  }

  @Test func accessibilityLabelsAreDistinct() {
    let labels = IconState.allCases.map(\.accessibilityLabel)
    #expect(Set(labels).count == labels.count)
  }
}

@Suite("Энергия")
struct EnergyTests {
  @Test func desired() {
    #expect(desiredEnergyPause(lowPower: false, thermal: .nominal) == nil)
    #expect(desiredEnergyPause(lowPower: true, thermal: .nominal) == .power)
    #expect(desiredEnergyPause(lowPower: false, thermal: .fair) == nil)
    #expect(desiredEnergyPause(lowPower: false, thermal: .serious) == .thermal)
    #expect(desiredEnergyPause(lowPower: false, thermal: .critical) == .thermal)
    #expect(desiredEnergyPause(lowPower: true, thermal: .fair) == .power)  // fair — не перегрев
    #expect(desiredEnergyPause(lowPower: true, thermal: .serious) == .thermal)  // перегрев важнее
  }

  @Test func actions() {
    #expect(energyActions(applied: nil, desired: nil) == [])
    #expect(energyActions(applied: .power, desired: .power) == [])
    #expect(energyActions(applied: nil, desired: .power) == [.pause(.power)])
    #expect(energyActions(applied: .thermal, desired: nil) == [.resume(.thermal)])
    #expect(
      energyActions(applied: .power, desired: .thermal) == [.resume(.power), .pause(.thermal)])
  }
}

@Suite("Энергия: ручное «Продолжить»")
struct EnergyPolicyTests {
  /// Что должна держать служба после каждого события.
  private func run(_ events: [(String, PauseReason?)]) -> [PauseReason?] {
    var policy = EnergyPolicy()
    var out: [PauseReason?] = []
    for (kind, reason) in events {
      if kind == "state" { policy.setDesired(reason) } else { policy.manualResume() }
      out.append(policy.effective)
    }
    return out
  }

  @Test func powerPauseStaysOffAfterManualResume() {
    let seq = run([("state", .power), ("resume", nil), ("state", .power), ("state", .power)])
    #expect(seq == [.power, nil, nil, nil])
  }

  @Test func powerPauseReturnsAfterStateChanged() {
    let seq = run([
      ("state", .power), ("resume", nil), ("state", nil), ("state", .power),
    ])
    #expect(seq == [.power, nil, nil, .power])
  }

  @Test func thermalAlwaysPauses() {
    let seq = run([("state", .thermal), ("resume", nil), ("state", .thermal)])
    #expect(seq == [.thermal, .thermal, .thermal])
  }

  @Test func thermalAfterOverrideDropsOverrideAndPowerComesBack() {
    let seq = run([
      ("state", .power), ("resume", nil), ("state", .thermal), ("state", .power),
    ])
    #expect(seq == [.power, nil, .thermal, .power])
  }

  @Test func resumeWithoutEnergyReasonChangesNothing() {
    let seq = run([("state", nil), ("resume", nil), ("state", .power)])
    #expect(seq == [nil, nil, .power])
  }
}

@Suite("Пути")
struct PathTests {
  @Test func defaultSocket() {
    #expect(
      MTPaths.socket(environment: [:], home: "/Users/x")
        == "/Users/x/Library/Application Support/media-transcribe/mt.sock")
  }

  @Test func mtHomeOverrides() {
    #expect(
      MTPaths.socket(environment: ["MT_HOME": "/tmp/mt"], home: "/Users/x") == "/tmp/mt/mt.sock")
    #expect(
      MTPaths.socket(environment: ["MT_HOME": ""], home: "/Users/x")
        == "/Users/x/Library/Application Support/media-transcribe/mt.sock")
  }
}

@Suite("Тексты и мелкая логика")
struct MiscTests {
  @Test func clipboardLink() {
    #expect(linkFromClipboard("https://youtu.be/abc") == "https://youtu.be/abc")
    #expect(linkFromClipboard("  http://example.com/x \n") == "http://example.com/x")
    #expect(linkFromClipboard(nil) == nil)
    #expect(linkFromClipboard("") == nil)
    #expect(linkFromClipboard("просто текст") == nil)
    #expect(linkFromClipboard("ftp://example.com/x") == nil)
    #expect(linkFromClipboard("https://example.com/a b") == nil)
    #expect(linkFromClipboard("https://a.com\nhttps://b.com") == nil)
    #expect(linkFromClipboard("https://") == nil)
  }

  @Test func isoParsing() {
    #expect(parseISO("2026-12-04T10:00:00Z") != nil)
    #expect(parseISO("2026-12-04T10:05:00.123Z") != nil)
    #expect(parseISO("вчера") == nil)
    #expect(parseISO(nil) == nil)
  }

  @Test func russianPlural() {
    let f = { (n: Int) in plural(n, "задание", "задания", "заданий") }
    #expect(f(1) == "задание" && f(21) == "задание")
    #expect(f(2) == "задания" && f(24) == "задания")
    #expect(f(5) == "заданий" && f(11) == "заданий" && f(14) == "заданий" && f(0) == "заданий")
  }

  @Test func jobActionsByState() {
    func j(_ s: String) -> Job { Job(id: 1, state: s) }
    #expect(j("queued").canPause && !j("queued").canResume)
    #expect(j("transcribing").canPause && j("transcribing").isWorking)
    #expect(j("paused").canResume && !j("paused").canPause)
    #expect(j("failed").canRetry && j("dead").canRetry && !j("done").canRetry)
    #expect(j("done").canOpen && !j("queued").canOpen)
    for state in ["done", "dead", "cancelled"] { #expect(j(state).canForget, "\(state)") }
    for state in ["queued", "paused", "failed", "fetching", "cleaning"] {
      #expect(!j(state).canForget, "\(state)")
    }
    #expect(!j("done").canCancel && !j("cancelled").canCancel && j("queued").canCancel)
    #expect(j("done").isTerminal && j("dead").isTerminal && !j("failed").isTerminal)
  }

  @Test func spinnerOnlyWithoutProgress() {
    #expect(Job(id: 1, state: "transcribing").needsSpinner)
    #expect(!Job(id: 1, state: "fetching", stepProgress: 0.5).needsSpinner)
    #expect(!Job(id: 1, state: "queued").needsSpinner)
  }

  @Test func alertNotificationLevels() {
    func level(_ l: AlertLevel) -> NotificationLevel {
      notificationContent(for: Alert(level: l, code: "C", title: "t", body: "b")).level
    }
    #expect(level(.info) == .passive)
    #expect(level(.warning) == .active)
    #expect(level(.critical) == .active)
    let n = notificationContent(
      for: Alert(level: .critical, code: "SHAPE", title: "T", body: "B", job: 3))
    #expect(n.title == "T" && n.identifier == "alert.SHAPE.3")
    #expect(n.body == humanError(code: "SHAPE"))
  }

  @Test func doneSummaryMentionsMissingSpeech() {
    let gap = JobWarning(message: "пропуск 0:20–0:45")
    let warned = Job(id: 1, title: "Лекция 1", state: "done", warnings: [gap])
    #expect(jobCheckNote(warned) == "Готово, но проверьте: пропуск 0:20–0:45")
    #expect(jobCheckNote(Job(id: 2, state: "done")) == nil)
    #expect(jobCheckNote(Job(id: 3, state: "cleaning", warnings: [gap])) == nil)
    let one = doneSummary([warned])
    #expect(one?.title == "Расшифровка готова, но проверьте")
    #expect(one?.body == "Лекция 1\nГотово, но проверьте: пропуск 0:20–0:45")
    let many = doneSummary([warned, Job(id: 2, title: "Лекция 2", state: "done")])
    #expect(many?.body.hasSuffix("Проверьте пропуски: Лекция 1") == true)
  }

  @Test func doneSummaryIsOnePerBatch() {
    #expect(doneSummary([]) == nil)
    let one = doneSummary([Job(id: 1, title: "Лекция 1")])
    #expect(one?.body == "Лекция 1" && one?.level == .passive)
    let many = doneSummary((1...5).map { Job(id: $0, title: "Л\($0)") })
    #expect(many?.title == "Готово: 5 заданий")
    #expect(many?.body == "Л1, Л2, Л3 и ещё 2")
    #expect(many?.level == .passive)
  }

  @Test func backoffGrowsAndCaps() {
    let b = Backoff(initial: 0.5, maximum: 30)
    #expect(b.delay(attempt: 0) == 0.5)
    #expect(b.delay(attempt: 1) == 1)
    #expect(b.delay(attempt: 3) == 4)
    #expect(b.delay(attempt: 10) == 30)
    #expect(b.delay(attempt: 1000) == 30)
    #expect(b.delay(attempt: -1) == 0.5)
  }
}
