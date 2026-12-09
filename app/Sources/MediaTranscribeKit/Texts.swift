import Foundation

// Тексты интерфейса. Служба присылает коды (`NO_BRIDGE`, `no_audio`, `transcribing`…); человеческий текст
// собирает приложение. Неизвестный код — общая фраза, сырой код остаётся только в подсказке (`errorDetail`).

// MARK: - Ошибки

/// Сырой код и сообщение службы — для всплывающей подсказки, не для строки.
public nonisolated func errorDetail(code: String, message: String) -> String {
  message.isEmpty ? code : "\(code): \(message)"
}

/// Что не так с файлом: служба пишет «проверка медиа: <код> (<подробности>)».
nonisolated func mediaCheckCode(_ message: String) -> String? {
  guard let range = message.range(of: "проверка медиа: ") else { return nil }
  let rest = message[range.upperBound...]
  return String(rest.prefix { !$0.isWhitespace })
}

/// Одна понятная строка про ошибку службы: что случилось и что делать.
public nonisolated func humanError(code: String, message: String = "") -> String {
  switch code {
  case "UNAVAILABLE":
    switch mediaCheckCode(message) {
    case "no_audio": return "В файле нет звука — расшифровывать нечего"
    case "size": return "Файл пустой или слишком большой"
    case "container": return "Этот тип файла не поддерживается"
    case "duration": return "Запись слишком короткая или слишком длинная"
    default: return "Запись недоступна: её удалили или закрыли. Проверьте ссылку"
    }
  case "QUALITY": return "Расшифровка не прошла проверку качества. Файлы оставлены для разбора"
  case "NETWORK": return "Нет связи с сайтом или сетью. Служба попробует позже"
  case "BAD_REQUEST": return "Запрос не подошёл. Проверьте ссылку и настройки"
  case "NOT_ALLOWED": return "Эта площадка или действие не разрешены"
  case "NOT_FOUND": return "Не найдено: задание или файл уже удалены"
  case "DUPLICATE": return "Эта запись уже есть в списке"
  case "UNSUPPORTED": return "Служба не умеет этого. Обновите её: media-transcribe install"
  case "VERSION": return "Приложение и служба разных версий. Обновите: media-transcribe install"
  case "INTERNAL": return "Внутренняя ошибка службы. Нажмите «Попробовать снова»"
  case "NOT_LOGGED_IN", "SHAPE", "KRISP_NO_SPACE", "DISK_FULL", "NO_BRIDGE", "AMBIGUOUS_PROFILE",
    "PROFILE_NOT_RUNNING", "WRONG_PROFILE":
    return capitalizedFirst(systemProblem(code) ?? "")
  default: return "Что-то пошло не так. Подробности — в подсказке"
  }
}

/// Системные проблемы, из-за которых служба ставит очередь на паузу: фраза с маленькой буквы.
nonisolated func systemProblem(_ code: String) -> String? {
  switch code {
  case "NOT_LOGGED_IN":
    "нужен вход в YouTube или Krisp. Войдите в них в Chrome"
  case "SHAPE": "Krisp ответил не так, как ожидалось. Служба проверит ещё раз"
  case "KRISP_NO_SPACE": "в Krisp нет места. Удалите ненужные записи в Krisp"
  case "DISK_FULL": "на диске Mac нет места. Освободите место"
  case "NO_BRIDGE": "нет связи с Chrome. Откройте Chrome с расширением моста"
  case "AMBIGUOUS_PROFILE": "Chrome: мост стоит в нескольких профилях — нужна привязка"
  case "PROFILE_NOT_RUNNING", "WRONG_PROFILE": "Откройте Chrome в нужном профиле"
  default: nil
  }
}

nonisolated func capitalizedFirst(_ text: String) -> String {
  text.prefix(1).uppercased() + text.dropFirst()
}

// MARK: - Связь со службой

/// Что сказать, когда запрос службе не дошёл.
public nonisolated func clientErrorText(_ error: ClientError) -> String {
  switch error {
  case .notConnected, .noSocket: "Служба не запущена"
  case .disconnected: "Связь со службой оборвалась. Подключаюсь снова"
  case .timeout: "Служба долго не отвечает. Попробую ещё раз"
  case .connectionFailed: "Не удаётся подключиться к службе"
  }
}

/// Любая ошибка запроса → `ServiceError` с кодом: для ответа службы — как есть, для связи и разбора — свои коды `APP_*`.
public nonisolated func serviceError(from error: any Error) -> ServiceError {
  if let e = error as? ServiceError { return e }
  if let e = error as? ClientError {
    return ServiceError(code: "APP_" + clientErrorKind(e), message: String(describing: e))
  }
  if error is DecodingError {
    return ServiceError(code: "APP_DECODE", message: String(describing: error))
  }
  return ServiceError(code: "APP_OTHER", message: String(describing: error))
}

nonisolated func clientErrorKind(_ error: ClientError) -> String {
  switch error {
  case .notConnected: "NOT_CONNECTED"
  case .disconnected: "DISCONNECTED"
  case .timeout: "TIMEOUT"
  case .noSocket: "NO_SOCKET"
  case .connectionFailed: "CONNECTION_FAILED"
  }
}

// MARK: - Папка с результатами

/// Где лежат расшифровки: путь от службы, иначе стандартная папка.
public nonisolated func resultsFolderPath(serviceOutDir: String?, home: String) -> String {
  if let dir = serviceOutDir, !dir.isEmpty { return dir }
  return home + "/Documents/media-transcribe"
}

// MARK: - Пауза

/// Строка про паузу расшифровки: причина и что делать.
public nonisolated func pauseReasonText(_ reason: String) -> String {
  switch reason {
  case "user": "Расшифровка на паузе: вы её остановили. Нажмите «Продолжить»"
  case "power":
    "Расшифровка на паузе: включён режим энергосбережения. Продолжится, когда он выключится"
  case "thermal": "Расшифровка на паузе: Mac сильно нагрелся. Продолжится, когда остынет"
  default:
    "Расшифровка на паузе: "
      + (systemProblem(reason) ?? "служба остановила её из-за ошибки. Подробности — в подсказке")
  }
}

/// Сырая причина паузы для подсказки; для понятных причин не нужна.
public nonisolated func pauseReasonDetail(_ reason: String) -> String? {
  ["user", "power", "thermal"].contains(reason) || systemProblem(reason) != nil ? nil : reason
}

// MARK: - Задания

/// Название этапа или состояния задания. `frames` — режим кадров задания: от него зависит название этапа.
public nonisolated func stateLabel(_ state: String, frames: String = "slides") -> String {
  switch state {
  case JobState.queued: "Ждёт расшифровки"
  case JobState.paused: "Задание на паузе"
  case JobState.failed: "Не получилось, попробую позже"
  case JobState.dead: "Не получилось"
  case JobState.done: "Готово"
  case JobState.cancelled: "Отменено"
  case "probing": "Смотрю, что за запись"
  case "subtitles": "Ищу субтитры"
  case "fetching": "Скачиваю"
  case "audio": "Готовлю звук"
  case "frames": frames == "screen" || frames == "interval" ? "Делаю снимки экрана" : "Ищу слайды"
  case "uploading": "Отправляю в Krisp"
  case "transcribing": "Расшифровываю в Krisp"
  case "words": "Расставляю время слов"
  case "verifying": "Проверяю качество"
  case "cleaning": "Убираю лишнее"
  default: "Работаю над записью"
  }
}

/// «кусок 2 из 5» из подписи службы → «часть 2 из 5»; больше от службы ничего не берём.
nonisolated func pieceSuffix(_ stepLabel: String) -> String {
  guard let range = stepLabel.range(of: #"кусок \d+ из \d+"#, options: .regularExpression)
  else { return "" }
  return ", часть" + stepLabel[range].dropFirst("кусок".count)
}

/// Строка под названием задания.
public nonisolated func jobSubtitle(_ job: Job) -> String {
  if job.state == JobState.failed || job.state == JobState.dead, let error = job.error {
    let text = humanError(code: error.code, message: error.message)
    return job.state == JobState.failed ? "Не получилось, попробую позже: " + text : text
  }
  let suffix = JobState.working.contains(job.state) ? pieceSuffix(job.stepLabel) : ""
  return stateLabel(job.state, frames: job.frames) + suffix
}

/// Сырой код ошибки задания — для подсказки.
public nonisolated func jobErrorDetail(_ job: Job) -> String? {
  guard let error = job.error else { return nil }
  return errorDetail(code: error.code, message: error.message)
}

// MARK: - Кадры

/// Название поля выбора и вариантов.
public nonisolated let framesTitle = "Снимки экрана"

public nonisolated func framesLabel(_ mode: FramesMode) -> String {
  switch mode {
  case .slides: "Слайды"
  case .screen: "Весь экран"
  case .interval: "Каждые N секунд"
  case .describe: "Слайды с описанием"
  case .none: "Без снимков"
  }
}

public nonisolated func framesHelp(_ mode: FramesMode) -> String {
  switch mode {
  case .slides: "Сохранить только кадры, на которых сменился слайд"
  case .screen: "Сохранить кадры, на которых меняется экран целиком"
  case .interval: "Сохранять один кадр через заданное число секунд"
  case .describe: "Слайды и текст, прочитанный с каждого слайда"
  case .none: "Только расшифровка, без снимков"
  }
}

// MARK: - Krisp и YouTube

/// «проверено 15 ч назад» — когда служба в последний раз проверяла Krisp.
public nonisolated func krispCheckedText(_ checked: Date, now: Date) -> String {
  let minutes = max(0, Int(now.timeIntervalSince(checked) / 60))
  if minutes < 1 { return "проверено только что" }
  if minutes < 60 { return "проверено \(minutes) мин назад" }
  if minutes < 24 * 60 { return "проверено \(minutes / 60) ч назад" }
  return "проверено \(minutes / (24 * 60)) дн. назад"
}

public nonisolated func krispStatusText(ok: Bool, checked: Date?, now: Date) -> String {
  let base = ok ? "Krisp: всё работает" : "Krisp: не отвечает как нужно"
  guard let checked else { return base }
  return base + " (" + krispCheckedText(checked, now: now) + ")"
}

public nonisolated let krispNotConfiguredText = "Krisp: проверка не настроена"

public nonisolated let krispNotConfiguredHelp =
  "Для проверки нужна тестовая встреча в Krisp. Создайте её командой: media-transcribe krisp probe --create"

/// Строка состояния Krisp: проверка не настроена, работает или не отвечает.
public nonisolated func krispStatusLine(_ status: KrispStatus, now: Date) -> String {
  if status.notConfigured { return krispNotConfiguredText }
  return krispStatusText(ok: status.ok, checked: parseISO(status.lastProbe), now: now)
}

/// Проблема Krisp под строкой состояния.
public nonisolated func krispProblemText(code: String) -> String {
  if let problem = systemProblem(code) { return "Krisp: " + problem }
  return "Krisp: что-то не так. Подробности — в подсказке"
}

/// Строка про вход в YouTube: служба проверяет его через мост (профиль `youtube` в Chrome).
public nonisolated func youtubeStatusLine(_ status: YouTubeStatus) -> String {
  switch status.loggedIn {
  case true: return "YouTube: вход есть"
  case false: return "YouTube: нет входа — войдите в Chrome в профиле youtube"
  default:
    if let reason = status.reason, !reason.isEmpty { return "YouTube: " + reason }
    return "YouTube: вход не проверен"
  }
}

public nonisolated let youtubeCheckButton = "Проверить вход"

public nonisolated let youtubeStatusHelp =
  "Часть роликов YouTube отдаёт только вошедшим в аккаунт. Вход проверяется через расширение «Мост» в профиле youtube."

/// Строка про место: «занято 5,2 из 10 ГБ (157 записей), проверено 12 мин назад».
public nonisolated func krispSpaceLine(_ space: KrispSpace, now: Date) -> String {
  let base = krispSpaceText(space)
  guard let checked = parseISO(space.checked) else { return base }
  return base + ", " + krispCheckedText(checked, now: now)
}

/// «занято 5,3 из 10 ГБ (159 записей)»; без лимита — «занято 5,2 ГБ (157 записей)».
public nonisolated func krispSpaceText(_ space: KrispSpace) -> String {
  let records = "\(space.meetings) \(plural(space.meetings, "запись", "записи", "записей"))"
  guard let limit = space.limitBytes, limit > 0 else {
    return "занято \(krispSize(space.usedBytes)) (\(records))"
  }
  // Единицу пишем один раз: «5,2 из 10 ГБ», но «800 МБ из 10 ГБ».
  let used = krispSize(space.usedBytes)
  let total = krispSize(limit)
  let unit = String(total.suffix(2))
  let usedShort = used.hasSuffix(unit) ? String(used.dropLast(3)) : used
  return "занято \(usedShort) из \(total) (\(records))"
}

/// Что вместо места, когда `krisp_space` не ответил (фраза продолжает «Место в Krisp: узнать не удалось —»).
public nonisolated func krispSpaceErrorText(_ error: ServiceError?) -> String {
  switch error?.code {
  case "NO_BRIDGE": "нет связи с Chrome"
  case "AMBIGUOUS_PROFILE": "мост стоит в нескольких профилях Chrome — нужна привязка"
  case "PROFILE_NOT_RUNNING", "WRONG_PROFILE": "откройте Chrome в нужном профиле"
  case "NOT_LOGGED_IN": "нужен вход в Krisp"
  case "UNSUPPORTED": "обновите службу"
  case "APP_TIMEOUT": "Krisp долго не отвечает, попробую ещё раз"
  case "APP_NOT_CONNECTED", "APP_NO_SOCKET": "служба не запущена"
  case "APP_DISCONNECTED": "связь со службой оборвалась, попробую ещё раз"
  case "APP_CONNECTION_FAILED": "не удаётся подключиться к службе"
  case "APP_DECODE": "служба ответила неожиданно, обновите её"
  default: "что-то пошло не так"
  }
}

// MARK: - Уведомления

/// Заголовки службы с внутренними словами («проба», «встречи») → понятные; остальные без изменений.
nonisolated func alertTitle(_ title: String) -> String {
  switch title {
  case "Встречи отменённого задания остались в Krisp": "Записи отменённого задания остались в Krisp"
  case "Не убрал встречи старого задания из Krisp":
    "Не удалось убрать записи старого задания из Krisp"
  case "Очередь на паузе: проба Krisp": "Расшифровка на паузе: Krisp не отвечает"
  case "Очередь на паузе": "Расшифровка на паузе"
  case "Расшифровка на паузе: проба Krisp": "Расшифровка на паузе: Krisp не отвечает"
  case "Проба Krisp не прошла": "Проверка Krisp не прошла"
  case "Не получилось": "Задание не получилось"
  default: title
  }
}

/// `alert` службы → уведомление Mac: `info` — пассивное, остальное — активное (ADR 0005).
/// Текст — на стороне приложения по коду; `jobTitle` — название задания, если тревога про задание.
public nonisolated func notificationContent(for alert: Alert, jobTitle: String? = nil)
  -> NotificationContent
{
  var body: String
  if alert.code == "KRISP_NO_SPACE" && alert.job == nil {
    body = "Удалите ненужные записи в Krisp."
  } else {
    body = humanError(code: alert.code, message: alert.body)
  }
  if let jobTitle, !jobTitle.isEmpty { body = jobTitle + ": " + body }
  return NotificationContent(
    identifier: "alert.\(alert.code).\(alert.job.map(String.init) ?? "queue")",
    title: alertTitle(alert.title), body: body,
    level: alert.level == .info ? .passive : .active)
}
