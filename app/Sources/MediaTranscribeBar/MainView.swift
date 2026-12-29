import AppKit
import MediaTranscribeKit
import SwiftUI

struct MainView: View {
  let model: AppModel
  @Environment(\.openWindow) private var openWindow
  @State private var link = ""
  @State private var options = AddOptions()
  @State private var adding = false

  /// Высота окна не меняется никогда: MenuBarExtra(.window) неверно ставит окно при смене высоты
  /// (полоса над окном или уезд под строку меню). Меняющееся — внутри одного ScrollView в середине.
  static let windowWidth: CGFloat = 380
  static let windowHeight: CGFloat = 480
  /// Три строки состояния (Krisp, место с полосой, YouTube) по 16 pt и запас на полосу.
  static let statusHeight: CGFloat = 60

  var body: some View {
    VStack(alignment: .leading, spacing: 10) {
      header
      if model.connection == .connected {
        AddForm(model: model, link: $link, options: $options, adding: adding, onAdd: add)
      }
      Divider()
      scrollingMiddle
      Divider()
      footer
    }
    .padding(12)
    .frame(width: Self.windowWidth, height: Self.windowHeight)
    .dropDestination(for: URL.self) { urls, _ in
      guard model.connection == .connected, !urls.isEmpty else { return false }
      let chosen = options
      Task {
        for url in urls { _ = await model.add(target: dropTarget(url), options: chosen) }
      }
      return true
    }
    .onAppear {
      model.reconnectNow()
      fillFromClipboard()
      Task { await model.refreshKrispSpaceIfStale() }
    }
    .onReceive(
      NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)
    ) { _ in
      model.reconnectNow()
      fillFromClipboard()
      Task { await model.refreshKrispSpaceIfStale() }
    }
  }

  // MARK: Части

  private var header: some View {
    HStack {
      Text("Media Transcribe").font(.headline)
      Spacer()
      if model.connection == .connected, let queue = model.queue {
        if queue.paused {
          Button("Продолжить", systemImage: "play.fill") {
            Task { await model.resumeQueue() }
          }
          .help("Снова начать обрабатывать задания")
        } else if queue.running + queue.queued > 0 {
          // Пустую очередь останавливать нечем — кнопка только путала бы (решение владельца 10.12).
          Button("Пауза", systemImage: "pause.fill") {
            Task { await model.pauseQueue() }
          }
          .help("Остановить расшифровку, пока вы не нажмёте «Продолжить»")
        }
      }
    }
    .labelStyle(.titleAndIcon)
    .buttonStyle(.borderless)
  }

  /// Всё, что растёт и пропадает, — в одной прокручиваемой области, она занимает оставшееся место.
  private var scrollingMiddle: some View {
    GeometryReader { proxy in
      ScrollView {
        VStack(alignment: .leading, spacing: 8) {
          middleContent
        }
        .frame(
          maxWidth: .infinity, minHeight: proxy.size.height, alignment: .top)
      }
    }
  }

  @ViewBuilder private var middleContent: some View {
    switch model.connection {
    case .connected:
      connectedBody
    case .connecting:
      centeredHint("Подключение к службе…")
    case .disconnected:
      ServiceDownView()
    case .versionMismatch(let message):
      VStack(alignment: .leading, spacing: 4) {
        Text("Версии приложения и службы не совпадают").font(.headline)
        if !message.isEmpty { Text(message).font(.caption).foregroundStyle(.secondary) }
        Text("Обновить службу и приложение: media-transcribe update")
          .font(.caption)
          .help(message)
      }
    }
    if let error = model.lastError {
      Text(error).font(.caption).foregroundStyle(.red)
        .help(model.lastErrorDetail ?? error)
    }
  }

  private func centeredHint(_ text: String) -> some View {
    Text(text)
      .font(.caption)
      .foregroundStyle(.secondary)
      .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .center)
  }

  @ViewBuilder private var connectedBody: some View {
    if let notice = model.lastNotice {
      Text(notice).font(.caption).foregroundStyle(.secondary)
    }
    if let already = model.alreadyDone {
      // Первая строка прокручиваемой части — сразу под полем; высоту окна не меняет.
      HStack(alignment: .firstTextBaseline, spacing: 8) {
        Label(alreadyDoneText(already.match), systemImage: "checkmark.circle")
          .font(.caption)
          .lineLimit(1)
          .help(alreadyDoneHelp(already.match))
        Spacer(minLength: 4)
        if already.match.outDir != nil {
          Button(alreadyOpenTitle) { model.openAlreadyDone() }
            .help("Показать папку с прежней расшифровкой в Finder")
        }
        if model.supports(ServiceCap.again) {
          Button(alreadyAgainTitle) { Task { await model.addAlreadyDoneAgain() } }
            .help("Расшифровать ещё раз: прежняя расшифровка останется в папке")
        }
        Button("Скрыть", systemImage: "xmark") { model.dismissAlreadyDone() }
          .labelStyle(.iconOnly)
      }
      .font(.caption)
      .buttonStyle(.borderless)
    }
    if model.supports(ServiceCap.update), let update = model.queue?.update,
      let text = updateText(update)
    {
      HStack(alignment: .firstTextBaseline, spacing: 8) {
        Label(text, systemImage: update.failed ? "exclamationmark.triangle" : "arrow.down.circle")
          .lineLimit(nil)
          .fixedSize(horizontal: false, vertical: true)
          .help(update.failed ? update.message ?? text : "Стоит версия \(update.current)")
        Spacer(minLength: 4)
        if update.running {
          ProgressView().controlSize(.small)
        } else {
          if let url = update.url.flatMap(URL.init(string:)), update.available {
            Link("Что нового", destination: url)
          }
          Button(update.failed ? "Повторить" : "Обновить") { Task { await model.startUpdate() } }
            .help("Идущая расшифровка сначала закончится")
        }
      }
      .font(.caption)
      .buttonStyle(.borderless)
    }
    if let queue = model.queue, queue.paused {
      VStack(alignment: .leading, spacing: 2) {
        ForEach(queue.pauseReasons, id: \.self) { reason in
          HStack(alignment: .firstTextBaseline) {
            Label(pauseReasonText(reason), systemImage: "pause.circle")
              .font(.caption)
              .lineLimit(nil)
              .fixedSize(horizontal: false, vertical: true)
              .help(pauseReasonDetail(reason) ?? pauseReasonText(reason))
            if reason == PauseReason.power.rawValue {
              Spacer()
              Button("Продолжить всё равно") { Task { await model.resumeDespiteEnergy() } }
                .buttonStyle(.borderless)
                .font(.caption)
                .foregroundStyle(.tint)
                .help("Расшифровка пойдёт, даже когда включено энергосбережение")
            }
          }
        }
      }
    }
    alertStrip
    if let queue = model.queue {
      StatusNotes(queue: queue, space: model.krispSpace, spaceError: model.krispSpaceError)
    }
    let jobs = model.visibleJobs
    if jobs.isEmpty {
      centeredHint("Заданий пока нет")
    } else {
      ForEach(jobs) { job in JobRow(model: model, job: job) }
    }
  }

  /// Последние тревоги без задания: пауза Krisp, мало места, сбой корзины. Скрываются кнопкой.
  @ViewBuilder private var alertStrip: some View {
    if !model.alertFeed.items.isEmpty {
      VStack(alignment: .leading, spacing: 4) {
        ForEach(model.alertFeed.items) { item in
          HStack(alignment: .firstTextBaseline, spacing: 6) {
            Image(
              systemName: item.level == .info ? "info.circle" : "exclamationmark.triangle"
            )
            .foregroundStyle(item.level == .info ? Color.secondary : Color.orange)
            VStack(alignment: .leading, spacing: 1) {
              Text(item.title).font(.caption.weight(.semibold))
              Text(item.body).font(.caption).foregroundStyle(.secondary)
            }
            .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 4)
            Button("Скрыть") { model.dismissAlert(id: item.id) }
              .buttonStyle(.borderless)
              .font(.caption)
              .foregroundStyle(.tint)
          }
        }
      }
    }
  }

  private var footer: some View {
    VStack(alignment: .leading, spacing: 4) {
      // Место под три строки состояния держится всегда, есть они или нет.
      Group {
        if model.connection == .connected, let queue = model.queue {
          StatusLines(
            queue: queue, space: model.krispSpace, spaceError: model.krispSpaceError,
            probeAskedAt: model.krispProbeAskedAt, probing: model.krispProbing,
            onProbe: { Task { await model.probeKrispNow() } },
            youtubeChecking: model.youtubeChecking,
            onYouTubeCheck: { Task { await model.checkYouTubeLogin() } })
        } else {
          Color.clear
        }
      }
      .frame(height: Self.statusHeight, alignment: .top)
      HStack(spacing: 8) {
        Button("Настройки…") {
          openWindow(id: SettingsWindow.id)
          NSApp.activate()
        }
        .keyboardShortcut(",")
        Button("Все расшифровки") { model.openResultsFolder() }
          .help("Открыть в Finder папку, где лежат все расшифровки")
        Spacer()
        Button("Выйти") { NSApp.terminate(nil) }
          .keyboardShortcut("q")
          .help("Закрыть приложение до следующего входа в систему")
      }
      .buttonStyle(.borderless)
      .font(.caption)
    }
  }

  // MARK: Действия

  private func add() {
    let target = link
    adding = true
    Task {
      if await model.add(target: target, options: options) {
        link = ""
        options.now = false  // «сразу» — для одной записи, а не навсегда
      }
      adding = false
    }
  }

  /// Открыли окно со ссылкой в буфере и пустым полем — подставляем: остаётся нажать Enter.
  private func fillFromClipboard() {
    guard link.isEmpty,
      let url = linkFromClipboard(NSPasteboard.general.string(forType: .string))
    else { return }
    link = url
  }
}

struct ServiceDownView: View {
  var body: some View {
    VStack(alignment: .leading, spacing: 6) {
      Label("Служба не запущена", systemImage: "exclamationmark.triangle")
        .font(.headline)
      Text("Запустите её командой в терминале:").font(.caption)
      HStack {
        Text("media-transcribe install")
          .font(.system(.caption, design: .monospaced))
          .textSelection(.enabled)
        Button("Скопировать команду", systemImage: "doc.on.doc") {
          NSPasteboard.general.clearContents()
          NSPasteboard.general.setString("media-transcribe install", forType: .string)
        }
        .labelStyle(.iconOnly)
        .buttonStyle(.borderless)
      }
    }
  }
}

/// Строки состояния: Krisp (работает ли, когда проверено, место) и вход в YouTube.
struct StatusLines: View {
  let queue: Queue
  let space: KrispSpace?
  let spaceError: ServiceError?
  let probeAskedAt: Date?
  let probing: Bool
  let onProbe: () -> Void
  let youtubeChecking: Bool
  let onYouTubeCheck: () -> Void

  var body: some View {
    VStack(alignment: .leading, spacing: 2) {
      krispRow
      spaceRow
      youtubeRow
    }
    .font(.caption)
    .lineLimit(1)
  }

  private var youtubeRow: some View {
    HStack(spacing: 4) {
      StatusIcon(
        queue.youtube.loggedIn == true
          ? "person.crop.circle.badge.checkmark" : "person.crop.circle")
      Text(youtubeRowText(queue.youtube, checking: youtubeChecking))
        .lineLimit(1)
      Spacer(minLength: 4)
      if youtubeChecking || queue.youtube.busy != nil {
        ProgressView().controlSize(.mini).accessibilityLabel("Проверка входа в YouTube")
      } else {
        Button(youtubeCheckButton, action: onYouTubeCheck)
          .buttonStyle(.link)
          .help("Спросить расширение «Мост», вошли ли вы в YouTube в Chrome")
      }
    }
    .help(youtubeStatusHelp)
  }

  @ViewBuilder private var krispRow: some View {
    TimelineView(.periodic(from: .now, by: 30)) { context in
      HStack(spacing: 4) {
        if queue.krisp.notConfigured {
          StatusIcon("questionmark.circle")
          Text(krispStatusLine(queue.krisp, now: context.date))
            .help(krispNotConfiguredHelp)
        } else {
          StatusIcon(queue.krisp.ok ? "checkmark.circle" : "xmark.circle")
          Text(krispStatusLine(queue.krisp, now: context.date))
          Spacer(minLength: 4)
          if probing {
            ProgressView().controlSize(.mini).accessibilityLabel("Проверка связи с Krisp")
          } else {
            Button("Проверить сейчас", action: onProbe)
              .buttonStyle(.link)
              .disabled(!krispProbeAllowed(last: probeAskedAt, now: context.date))
              .help(
                krispProbeAllowed(last: probeAskedAt, now: context.date)
                  ? "Проверить связь с Krisp ещё раз"
                  : "Проверку можно повторять не чаще раза в 5 минут")
          }
        }
      }
    }
  }

  @ViewBuilder private var spaceRow: some View {
    if let space {
      VStack(alignment: .leading, spacing: 2) {
        TimelineView(.periodic(from: .now, by: 60)) { context in
          HStack(spacing: 4) {
            StatusIcon(space.level == .normal ? "internaldrive" : "exclamationmark.triangle")
            Text(krispSpaceLine(space))
          }
          .foregroundStyle(space.level == .normal ? Color.primary : spaceColor(space.level))
          .lineLimit(1)
          .help(krispSpaceHelp(space, now: context.date))
        }
        if let fraction = space.fraction {
          SpaceBar(fraction: fraction, color: spaceColor(space.level))
            .accessibilityLabel("Место в Krisp")
            .accessibilityValue(
              fraction.formatted(.percent.precision(.fractionLength(0))) + " занято, "
                + krispSpaceText(space))
        }
      }
    } else if let spaceError {
      HStack(spacing: 4) {
        StatusIcon("internaldrive")
        Text("Krisp: место узнать не удалось — " + krispSpaceErrorText(spaceError))
      }
      .foregroundStyle(.secondary)
    }
  }

  /// Больше 80 % — оранжевая полоса, больше 95 % — красная.
  private func spaceColor(_ level: SpaceLevel) -> Color {
    switch level {
    case .normal: .accentColor
    case .warning: .orange
    case .critical: .red
    }
  }
}

/// Пояснения к строкам состояния, которые то есть, то нет: Krisp не настроен, сбой Krisp,
/// не обновилось место. Они в прокручиваемой области: низ окна постоянной высоты.
struct StatusNotes: View {
  let queue: Queue
  let space: KrispSpace?
  let spaceError: ServiceError?

  var body: some View {
    if queue.krisp.notConfigured {
      Text(krispNotConfiguredHelp)
        .font(.caption)
        .foregroundStyle(.secondary)
        .fixedSize(horizontal: false, vertical: true)
    }
    if let error = queue.krisp.error, !queue.krisp.ok {
      HStack(alignment: .firstTextBaseline, spacing: 4) {
        StatusIcon("exclamationmark.triangle")
        Text(krispProblemText(code: error.code))
          .fixedSize(horizontal: false, vertical: true)
      }
      .font(.caption)
      .foregroundStyle(.orange)
      .help(errorDetail(code: error.code, message: error.message))
    }
    if space != nil, let spaceError {
      Text("Обновить данные не удалось: " + krispSpaceErrorText(spaceError))
        .font(.caption)
        .foregroundStyle(.secondary)
        .fixedSize(horizontal: false, vertical: true)
    }
  }
}

/// Значок строки состояния одной ширины: у «internaldrive» он шире остальных,
/// и текст строки уезжал правее, чем у соседних.
struct StatusIcon: View {
  let name: String
  init(_ name: String) { self.name = name }

  var body: some View {
    Image(systemName: name).frame(width: 16, alignment: .center)
  }
}

/// Тонкая полоса заполнения под строкой места: 4 pt, без отдельного блока.
struct SpaceBar: View {
  let fraction: Double
  let color: Color

  var body: some View {
    Capsule()
      .fill(.quaternary)
      .frame(height: 4)
      .overlay(alignment: .leading) {
        GeometryReader { proxy in
          Capsule().fill(color).frame(width: proxy.size.width * min(max(fraction, 0), 1))
        }
      }
  }
}
