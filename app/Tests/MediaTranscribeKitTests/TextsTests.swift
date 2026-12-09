import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("Понятные тексты")
struct TextsTests {
  @Test func mediaCheckCodesBecomeSentences() {
    func text(_ message: String) -> String { humanError(code: "UNAVAILABLE", message: message) }
    #expect(text("проверка медиа: no_audio") == "В файле нет звука — расшифровывать нечего")
    #expect(text("проверка медиа: size (0 байт, предел 5)") == "Файл пустой или слишком большой")
    #expect(text("проверка медиа: container") == "Этот тип файла не поддерживается")
    #expect(
      text("проверка медиа: duration (1 с)") == "Запись слишком короткая или слишком длинная")
    #expect(text("yt-dlp: Video unavailable").contains("недоступна"))
  }

  @Test func everyProtocolCodeHasAReadableText() {
    let codes = [
      "VERSION", "BAD_REQUEST", "NOT_FOUND", "DUPLICATE", "NOT_ALLOWED", "UNSUPPORTED", "SHAPE",
      "NOT_LOGGED_IN", "KRISP_NO_SPACE", "DISK_FULL", "NO_BRIDGE", "NETWORK", "UNAVAILABLE",
      "QUALITY", "INTERNAL",
    ]
    let jargon = [
      "no_audio", "QUALITY", "UNAVAILABLE", "SHAPE", "NOT_LOGGED_IN", "NO_BRIDGE", "dead", "probe",
      "проба", "встреч",
    ]
    for code in codes {
      let text = humanError(code: code)
      #expect(!text.isEmpty && !text.hasPrefix("Что-то пошло не так"), "\(code)")
      for word in jargon { #expect(!text.contains(word), "\(code): \(word)") }
    }
  }

  @Test func unknownCodeIsGenericAndKeepsRawOnlyInDetail() {
    let text = humanError(code: "ZZZ_NEW", message: "boom")
    #expect(text == "Что-то пошло не так. Подробности — в подсказке")
    #expect(!text.contains("ZZZ_NEW"))
    #expect(errorDetail(code: "ZZZ_NEW", message: "boom") == "ZZZ_NEW: boom")
    #expect(errorDetail(code: "ZZZ_NEW", message: "") == "ZZZ_NEW")
  }

  @Test func pauseReasonsSayWhatToDo() {
    #expect(
      pauseReasonText("power")
        == "Очередь на паузе: включён режим энергосбережения. Продолжится, когда он выключится")
    #expect(pauseReasonText("thermal").contains("Mac сильно нагрелся"))
    #expect(pauseReasonText("user").contains("Продолжить очередь"))
    #expect(pauseReasonText("NO_BRIDGE").contains("Откройте Chrome"))
    #expect(pauseReasonText("KRISP_NO_SPACE").contains("Удалите"))
    #expect(
      pauseReasonText("ZZZ")
        == "Очередь на паузе: служба остановила её из-за ошибки. Подробности — в подсказке")
    #expect(pauseReasonDetail("ZZZ") == "ZZZ")
    #expect(pauseReasonDetail("power") == nil)
    #expect(pauseReasonDetail("NO_BRIDGE") == nil)
  }

  @Test func stepsHaveHumanNames() {
    #expect(stateLabel("transcribing") == "Расшифровываю в Krisp")
    #expect(stateLabel("uploading") == "Отправляю в Krisp")
    #expect(stateLabel("frames", frames: "slides") == "Ищу слайды")
    #expect(stateLabel("frames", frames: "interval") == "Делаю снимки экрана")
    #expect(stateLabel("dead") == "Не получилось")
    #expect(stateLabel("verifying") == "Проверяю качество")
    #expect(stateLabel("new_unknown_step") == "Работаю над записью")
  }

  @Test func subtitleIgnoresServiceJargonButKeepsPieceNumbers() {
    let plain = Job(id: 1, state: "transcribing", stepLabel: "Krisp расшифровывает")
    #expect(jobSubtitle(plain) == "Расшифровываю в Krisp")
    let piece = Job(id: 1, state: "audio", stepLabel: "Режу звук: кусок 2 из 5")
    #expect(jobSubtitle(piece) == "Готовлю звук, часть 2 из 5")
    #expect(jobSubtitle(Job(id: 1, state: "queued")) == "В очереди")
  }

  @Test func failedAndDeadJobsShowReadableReason() {
    let err = JobError(code: "UNAVAILABLE", message: "проверка медиа: no_audio")
    let dead = Job(id: 1, state: "dead", error: err)
    #expect(jobSubtitle(dead) == "В файле нет звука — расшифровывать нечего")
    #expect(jobErrorDetail(dead) == "UNAVAILABLE: проверка медиа: no_audio")
    let failed = Job(id: 1, state: "failed", error: JobError(code: "NETWORK", message: "x"))
    #expect(jobSubtitle(failed).hasPrefix("Не получилось, попробую позже: "))
    #expect(jobErrorDetail(Job(id: 1)) == nil)
  }

  @Test func krispStatusLine() {
    let now = Date(timeIntervalSince1970: 1_000_000)
    func ago(_ s: TimeInterval) -> Date { now.addingTimeInterval(-s) }
    #expect(
      krispStatusText(ok: true, checked: ago(15 * 3600 + 39 * 60), now: now)
        == "Krisp: всё работает (проверено 15 ч назад)")
    #expect(
      krispStatusText(ok: true, checked: ago(5 * 60), now: now)
        == "Krisp: всё работает (проверено 5 мин назад)")
    #expect(krispCheckedText(ago(10), now: now) == "проверено только что")
    #expect(krispCheckedText(ago(3 * 86400), now: now) == "проверено 3 дн. назад")
    #expect(krispStatusText(ok: true, checked: nil, now: now) == "Krisp: всё работает")
    #expect(krispStatusText(ok: false, checked: nil, now: now) == "Krisp: не отвечает как нужно")
    #expect(!krispStatusText(ok: true, checked: ago(60), now: now).contains("проба"))
  }

  @Test func krispProblemAndYouTube() {
    #expect(krispProblemText(code: "KRISP_NO_SPACE").hasPrefix("Krisp: в Krisp нет места"))
    #expect(krispProblemText(code: "ZZZ").contains("Подробности"))
    #expect(youtubeStatusText(loggedIn: true) == "YouTube: вход выполнен")
    #expect(youtubeStatusText(loggedIn: false).contains("нужен вход"))
    #expect(youtubeStatusText(loggedIn: nil) == "YouTube: вход ещё не проверен")
    #expect(youtubeStatusHelp(loggedIn: nil).contains("аккаунт"))
  }

  @Test func framesChoicesAreExplained() {
    #expect(framesTitle == "Снимки экрана")
    #expect(
      FramesMode.allCases.map(framesLabel) == [
        "Слайды", "Весь экран", "Каждые N секунд", "Слайды с описанием", "Без снимков",
      ])
    for mode in FramesMode.allCases { #expect(!framesHelp(mode).isEmpty) }
  }

  @Test func alertsAreTranslatedByCode() {
    let pause = notificationContent(
      for: Alert(
        level: .critical, code: "NO_BRIDGE", title: "Очередь на паузе: проба Krisp", body: "raw"))
    #expect(pause.title == "Очередь на паузе: Krisp не отвечает")
    #expect(pause.body.contains("Откройте Chrome") && !pause.body.contains("raw"))
    let space = notificationContent(
      for: Alert(
        level: .warning, code: "KRISP_NO_SPACE", title: "В Krisp мало места", body: "5 из 10"))
    #expect(space.body == "Удалите ненужные записи в Krisp.")
    let job = notificationContent(
      for: Alert(level: .warning, code: "UNAVAILABLE", title: "Не получилось", body: "x", job: 4),
      jobTitle: "Лекция")
    #expect(job.title == "Задание не получилось")
    #expect(job.body.hasPrefix("Лекция: "))
  }

  @Test func iconLabelsAreHuman() {
    #expect(IconState.paused.accessibilityLabel == "Media Transcribe: очередь на паузе")
    #expect(IconState.needsHelp.accessibilityLabel.contains("откройте меню"))
  }
}
