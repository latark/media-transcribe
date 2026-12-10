import Foundation
import Testing

@testable import MediaTranscribeKit

@Suite("Ошибки связи со службой")
struct ClientErrorTextTests {
  @Test func everyClientErrorHasOwnText() {
    #expect(clientErrorText(.notConnected) == "Служба не запущена")
    #expect(clientErrorText(.noSocket) == "Служба не запущена")
    #expect(clientErrorText(.timeout) == "Служба долго не отвечает. Попробую ещё раз")
    #expect(clientErrorText(.disconnected).contains("оборвалась"))
    #expect(clientErrorText(.connectionFailed("x")).contains("подключиться"))
  }

  @Test func krispSpaceTextDependsOnFailureKind() {
    #expect(serviceError(from: ClientError.timeout).code == "APP_TIMEOUT")
    #expect(serviceError(from: ClientError.notConnected).code == "APP_NOT_CONNECTED")
    let f = ServiceError(code: "NO_BRIDGE", message: "m")
    #expect(serviceError(from: f) == f)
    let timeout = krispSpaceErrorText(serviceError(from: ClientError.timeout))
    let down = krispSpaceErrorText(serviceError(from: ClientError.notConnected))
    #expect(timeout.contains("долго не отвечает"))
    #expect(down.contains("служба не запущена"))
    #expect(!timeout.contains("что-то пошло не так"))
  }
}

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
        == "Расшифровка на паузе: включён режим энергосбережения. Продолжится, когда он выключится")
    #expect(pauseReasonText("thermal").contains("Mac сильно нагрелся"))
    #expect(pauseReasonText("user").contains("«Продолжить»"))
    #expect(pauseReasonText("NO_BRIDGE").contains("Откройте Chrome"))
    #expect(pauseReasonText("KRISP_NO_SPACE").contains("Удалите"))
    #expect(
      pauseReasonText("ZZZ")
        == "Расшифровка на паузе: служба остановила её из-за ошибки. Подробности — в подсказке")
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
    #expect(jobSubtitle(Job(id: 1, state: "queued")) == "Ждёт расшифровки")
  }

  /// Кадры идут рядом с Krisp (`side`): видны оба; Krisp кончил раньше — только кадры.
  @Test func subtitleShowsFramesAlongsideKrisp() throws {
    let side = JobSide(progress: 0.404, label: "Кадры: нарезаю")
    let both = Job(id: 1, state: "transcribing", stepLabel: "Krisp расшифровывает", side: side)
    #expect(jobSubtitle(both) == "Расшифровываю в Krisp · ищу слайды 40%")
    let screen = Job(id: 1, state: "uploading", frames: "screen", side: JobSide())
    #expect(jobSubtitle(screen) == "Отправляю в Krisp · делаю снимки экрана")
    let waiting = Job(id: 1, state: "verifying", stepProgress: 0.9, side: JobSide(progress: 0.9))
    #expect(jobSubtitle(waiting) == "Ищу слайды 90%")
    let json =
      #"{"id": 3, "state": "words", "side": {"step": "frames", "progress": null, "label": "x"}}"#
    let decoded = try JSONDecoder().decode(Job.self, from: Data(json.utf8))
    #expect(decoded.side == JobSide(progress: nil, label: "x"))
    let old = try JSONDecoder().decode(Job.self, from: Data(#"{"id": 3, "side": 5}"#.utf8))
    #expect(old.side == nil)
  }

  /// Часовой пояс и «сейчас» заданы явно: тест не зависит от машины.
  private static var calendar: Calendar {
    var c = Calendar(identifier: .gregorian)
    c.timeZone = TimeZone(secondsFromGMT: 3 * 3600)!
    return c
  }
  private static let now = Date(timeIntervalSince1970: 1_796_817_600)  // 9 дек 2026, 12:00 UTC

  @Test func doneSubtitleHasDateAndDuration() {
    let cal = Self.calendar
    let done = Job(id: 1, state: "done", created: "2026-12-08T10:00:00Z", duration: 27 * 60 + 10)
    #expect(jobSubtitle(done, now: Self.now, calendar: cal) == "Готово · 8 дек · 27 мин")
    // Создано в 23:30 UTC — по Москве уже следующий день.
    let late = Job(id: 1, state: "done", created: "2026-12-08T23:30:00Z", duration: 3725)
    #expect(jobSubtitle(late, now: Self.now, calendar: cal) == "Готово · 9 дек · 1 ч 02 мин")
    let oldYear = Job(id: 1, state: "done", created: "2025-03-01T10:00:00Z", duration: 45)
    #expect(jobSubtitle(oldYear, now: Self.now, calendar: cal) == "Готово · 1 мар 2025 · 45 с")
  }

  @Test func doneSubtitleSkipsMissingParts() {
    let cal = Self.calendar
    let noDuration = Job(id: 1, state: "done", created: "2026-12-08T10:00:00Z")
    #expect(jobSubtitle(noDuration, now: Self.now, calendar: cal) == "Готово · 8 дек")
    let noDate = Job(id: 1, state: "done", created: "", duration: 600)
    #expect(jobSubtitle(noDate, now: Self.now, calendar: cal) == "Готово · 10 мин")
    #expect(jobSubtitle(Job(id: 1, state: "done"), now: Self.now, calendar: cal) == "Готово")
  }

  @Test func otherStatesKeepTheirOwnText() {
    let cal = Self.calendar
    let cancelled = Job(
      id: 1, state: "cancelled", created: "2026-12-08T10:00:00Z", duration: 600)
    #expect(jobSubtitle(cancelled, now: Self.now, calendar: cal) == "Отменено")
    let queued = Job(id: 1, state: "queued", created: "2026-12-08T10:00:00Z", duration: 600)
    #expect(jobSubtitle(queued, now: Self.now, calendar: cal) == "Ждёт расшифровки")
  }

  @Test func durationFormats() {
    #expect(durationText(0.4) == "")
    #expect(durationText(.nan) == "")
    #expect(durationText(59) == "59 с")
    #expect(durationText(60) == "1 мин")
    #expect(durationText(27 * 60 + 29) == "27 мин")
    #expect(durationText(3600) == "1 ч")
    #expect(durationText(3600 + 5 * 60) == "1 ч 05 мин")
    #expect(durationText(2 * 3600 + 35 * 60) == "2 ч 35 мин")
    #expect(durationText(3599.9) == "1 ч")  // округление до минуты не даёт «60 мин»
  }

  @Test func forgetRefusalTextHasNoJargon() {
    #expect(forgetTitle == "Убрать из списка")
    #expect(!forgetRefusedText.contains("BAD_REQUEST"))
    #expect(!forgetRefusedText.contains("встреч"))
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
        == "Krisp работает · 15 ч назад")
    #expect(
      krispStatusText(ok: true, checked: ago(5 * 60), now: now)
        == "Krisp работает · 5 мин назад")
    #expect(krispCheckedText(ago(10), now: now) == "проверено только что")
    #expect(krispCheckedText(ago(3 * 86400), now: now) == "проверено 3 дн. назад")
    #expect(krispStatusText(ok: true, checked: nil, now: now) == "Krisp работает")
    #expect(krispStatusText(ok: false, checked: nil, now: now) == "Krisp не отвечает")
    #expect(
      krispStatusText(ok: false, checked: ago(20 * 3600), now: now)
        == "Krisp не отвечает · 20 ч назад")
    #expect(!krispStatusText(ok: true, checked: ago(60), now: now).contains("проба"))
  }

  @Test func krispProblemAndYouTube() {
    #expect(krispProblemText(code: "KRISP_NO_SPACE").hasPrefix("Krisp: в Krisp нет места"))
    #expect(krispProblemText(code: "ZZZ").contains("Подробности"))
    #expect(youtubeStatusLine(YouTubeStatus(loggedIn: true)) == "YouTube: вход есть")
    #expect(
      youtubeStatusLine(YouTubeStatus(loggedIn: false))
        == "YouTube: нет входа — войдите в Chrome в профиле youtube")
    #expect(
      youtubeStatusLine(YouTubeStatus(loggedIn: nil, reason: "Откройте Chrome в профиле youtube"))
        == "YouTube: Откройте Chrome в профиле youtube")
    #expect(youtubeStatusLine(YouTubeStatus()) == "YouTube: вход не проверен")
    #expect(
      youtubeStatusLine(YouTubeStatus(loggedIn: nil, reason: "")) == "YouTube: вход не проверен")
    #expect(youtubeCheckButton == "Проверить вход")
  }

  @Test func youtubeRowShowsProgressAndCheckedTime() {
    let utc = TimeZone(identifier: "UTC")!
    let checked = "2026-12-10T09:05:30.123+00:00"
    #expect(
      youtubeRowText(
        YouTubeStatus(loggedIn: true, checked: checked), checking: false, timeZone: utc)
        == "YouTube: вход есть · проверено в 09:05")
    #expect(
      youtubeRowText(
        YouTubeStatus(
          loggedIn: nil, reason: "Профиль youtube не открылся", checked: "2026-12-10T21:40:00Z"),
        checking: false, timeZone: utc)
        == "YouTube: Профиль youtube не открылся · проверено в 21:40")
    #expect(youtubeRowText(YouTubeStatus(loggedIn: true), checking: false) == "YouTube: вход есть")
    #expect(youtubeRowText(YouTubeStatus(loggedIn: true), checking: true) == "YouTube: проверяю…")
    #expect(
      youtubeRowText(YouTubeStatus(busy: "checking"), checking: false) == "YouTube: проверяю…")
    #expect(
      youtubeRowText(YouTubeStatus(busy: "launching"), checking: true)
        == "YouTube: открываю профиль youtube…")
    #expect(youtubeCheckedTime(Date(timeIntervalSince1970: 0), timeZone: utc) == "00:00")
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
    #expect(pause.title == "Расшифровка на паузе: Krisp не отвечает")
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

  @Test func notificationsAreOnByDefaultAndAskedOnce() {
    #expect(notificationsEnabled(stored: nil))
    #expect(notificationsEnabled(stored: true))
    #expect(!notificationsEnabled(stored: false))
    #expect(shouldRequestNotificationAuthorization(enabled: true, status: .notDetermined))
    #expect(!shouldRequestNotificationAuthorization(enabled: false, status: .notDetermined))
    #expect(!shouldRequestNotificationAuthorization(enabled: true, status: .denied))
    #expect(!shouldRequestNotificationAuthorization(enabled: true, status: .authorized))
  }

  @Test func iconLabelsAreHuman() {
    #expect(IconState.paused.accessibilityLabel == "Media Transcribe: расшифровка на паузе")
    #expect(IconState.needsHelp.accessibilityLabel.contains("откройте меню"))
  }
}

@Suite("Профили Chrome и мост")
struct BridgeProfileTextsTests {
  @Test func friendlyTexts() {
    #expect(
      humanError(code: "AMBIGUOUS_PROFILE")
        == "Chrome: мост стоит в нескольких профилях — нужна привязка")
    #expect(humanError(code: "PROFILE_NOT_RUNNING") == "Откройте Chrome в нужном профиле")
    #expect(humanError(code: "WRONG_PROFILE") == "Откройте Chrome в нужном профиле")
    #expect(
      pauseReasonText("AMBIGUOUS_PROFILE")
        == "Расшифровка на паузе: Chrome: мост стоит в нескольких профилях — нужна привязка")
    #expect(pauseReasonDetail("WRONG_PROFILE") == nil)
    #expect(krispProblemText(code: "PROFILE_NOT_RUNNING").hasPrefix("Krisp: "))
    #expect(
      krispSpaceErrorText(ServiceError(code: "AMBIGUOUS_PROFILE", message: ""))
        == "мост стоит в нескольких профилях Chrome — нужна привязка")
  }
}
