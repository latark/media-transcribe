import AppKit
import MediaTranscribeKit
import SwiftUI

struct MainView: View {
  let model: AppModel
  @Environment(\.openWindow) private var openWindow
  @State private var link = ""
  @State private var options = AddOptions()
  @State private var adding = false
  /// Высота списка заданий по содержимому: у ScrollView в окне меню своей высоты нет,
  /// и без явной рамки список схлопывался в ноль (09.12.2026 — заданий не было видно).
  @State private var listHeight: CGFloat = 0

  var body: some View {
    VStack(alignment: .leading, spacing: 10) {
      header
      switch model.connection {
      case .connected:
        connectedBody
      case .connecting:
        Text("Подключение к службе…").foregroundStyle(.secondary)
      case .disconnected:
        ServiceDownView()
      case .versionMismatch(let message):
        VStack(alignment: .leading, spacing: 4) {
          Text("Версии приложения и службы не совпадают").font(.headline)
          Text("Обновите приложение или службу командой: media-transcribe install")
            .font(.caption)
            .help(message)
        }
      }
      if let error = model.lastError {
        Text(error).font(.caption).foregroundStyle(.red)
          .help(model.lastErrorDetail ?? error)
      }
      Divider()
      footer
    }
    .padding(12)
    .frame(width: 380)
    .dropDestination(for: URL.self) { urls, _ in
      guard model.connection == .connected, !urls.isEmpty else { return false }
      let chosen = options
      Task {
        for url in urls { _ = await model.add(target: dropTarget(url), options: chosen) }
      }
      return true
    }
    .onAppear {
      fillFromClipboard()
      Task { await model.refreshKrispSpaceIfStale() }
    }
    // Окно меню живёт всё время работы приложения и приложение не активирует,
    // поэтому показ окна — своё уведомление, а не onAppear и не didBecomeActive.
    .onReceive(NotificationCenter.default.publisher(for: MenuBarController.didOpenNotification)) {
      _ in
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
        } else {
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

  @ViewBuilder private var connectedBody: some View {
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
    AddForm(model: model, link: $link, options: $options, adding: adding, onAdd: add)
    let jobs = model.visibleJobs
    if jobs.isEmpty {
      Text("Заданий пока нет").foregroundStyle(.secondary).font(.caption)
    } else {
      ScrollView {
        VStack(alignment: .leading, spacing: 8) {
          ForEach(jobs) { job in JobRow(model: model, job: job) }
        }
        .background(
          GeometryReader { proxy in
            Color.clear.preference(key: JobListHeightKey.self, value: proxy.size.height)
          })
      }
      .frame(height: min(max(listHeight, 1), 340))
      .onPreferenceChange(JobListHeightKey.self) { listHeight = $0 }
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
      if model.connection == .connected, let queue = model.queue {
        StatusLines(
          queue: queue, space: model.krispSpace, spaceError: model.krispSpaceError,
          probeAskedAt: model.krispProbeAskedAt, probing: model.krispProbing,
          onProbe: { Task { await model.probeKrispNow() } },
          youtubeChecking: model.youtubeChecking,
          onYouTubeCheck: { Task { await model.checkYouTubeLogin() } })
      }
      HStack {
        Button("Настройки…") {
          openWindow(id: SettingsWindow.id)
          NSApp.activate()
        }
        Button("Все расшифровки") { model.openResultsFolder() }
          .help("Открыть в Finder папку, где лежат все расшифровки")
        Spacer()
        Button("Выйти") { NSApp.terminate(nil) }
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
        .help("Скопировать команду")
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
  }

  private var youtubeRow: some View {
    HStack(spacing: 4) {
      StatusIcon(
        queue.youtube.loggedIn == true
          ? "person.crop.circle.badge.checkmark" : "person.crop.circle")
      Text(youtubeStatusLine(queue.youtube))
        .fixedSize(horizontal: false, vertical: true)
      Spacer(minLength: 4)
      if youtubeChecking {
        ProgressView().controlSize(.mini)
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
            ProgressView().controlSize(.mini)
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
    if queue.krisp.notConfigured {
      Text(krispNotConfiguredHelp)
        .foregroundStyle(.secondary)
        .fixedSize(horizontal: false, vertical: true)
    }
    if let error = queue.krisp.error, !queue.krisp.ok {
      HStack(spacing: 4) {
        StatusIcon("exclamationmark.triangle")
        Text(krispProblemText(code: error.code))
      }
      .foregroundStyle(.orange)
      .help(errorDetail(code: error.code, message: error.message))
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
        if let spaceError {
          Text("Обновить данные не удалось: " + krispSpaceErrorText(spaceError))
            .foregroundStyle(.secondary)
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

private struct JobListHeightKey: PreferenceKey {
  static let defaultValue: CGFloat = 0
  static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
    value = max(value, nextValue())
  }
}
