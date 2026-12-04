import AppKit
import MediaTranscribeKit
import SwiftUI

struct MainView: View {
  let model: AppModel
  @Environment(\.openWindow) private var openWindow
  @State private var link = ""
  @State private var frames = FramesMode.slides
  @State private var every = 10
  @State private var adding = false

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
          Text(message).font(.caption).foregroundStyle(.secondary)
          Text("Обновите приложение или службу: media-transcribe install")
            .font(.caption)
        }
      }
      if let error = model.lastError {
        Text(error).font(.caption).foregroundStyle(.red)
      }
      Divider()
      footer
    }
    .padding(12)
    .frame(width: 380)
    .onAppear(perform: fillFromClipboard)
    .onReceive(
      NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)
    ) { _ in fillFromClipboard() }
  }

  // MARK: Части

  private var header: some View {
    HStack {
      Text("Media Transcribe").font(.headline)
      Spacer()
      if model.connection == .connected, let queue = model.queue {
        if queue.paused {
          Button("Продолжить очередь", systemImage: "play.fill") {
            Task { await model.resumeQueue() }
          }
        } else {
          Button("Пауза очереди", systemImage: "pause.fill") {
            Task { await model.pauseQueue() }
          }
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
          Label(pauseReasonText(reason), systemImage: "pause.circle")
            .font(.caption)
        }
      }
    }
    addForm
    let jobs = model.visibleJobs
    if jobs.isEmpty {
      Text("Заданий пока нет").foregroundStyle(.secondary).font(.caption)
    } else {
      ScrollView {
        LazyVStack(alignment: .leading, spacing: 8) {
          ForEach(jobs) { job in JobRow(model: model, job: job) }
        }
      }
      .frame(maxHeight: 340)
    }
  }

  private var addForm: some View {
    VStack(alignment: .leading, spacing: 6) {
      TextField("Ссылка на видео или аудио", text: $link)
        .textFieldStyle(.roundedBorder)
        .onSubmit(add)
      HStack {
        Picker("Кадры", selection: $frames) {
          ForEach(FramesMode.allCases) { Text(framesLabel($0)).tag($0) }
        }
        .fixedSize()
        if frames == .interval {
          TextField("с", value: $every, format: .number)
            .frame(width: 44)
            .textFieldStyle(.roundedBorder)
          Text("с").foregroundStyle(.secondary)
        }
        Spacer()
        Button("Добавить", action: add)
          .keyboardShortcut(.defaultAction)
          .disabled(link.trimmingCharacters(in: .whitespaces).isEmpty || adding)
      }
      if let notice = model.lastNotice {
        Text(notice).font(.caption).foregroundStyle(.secondary)
      }
    }
  }

  private var footer: some View {
    VStack(alignment: .leading, spacing: 4) {
      if model.connection == .connected, let queue = model.queue {
        StatusLines(queue: queue, space: model.krispSpace)
      }
      HStack {
        Button("Настройки…") {
          openWindow(id: SettingsWindow.id)
          NSApp.activate()
        }
        Spacer()
        Button("Выйти") { NSApp.terminate(nil) }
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
      if await model.add(target: target, frames: frames, every: every) { link = "" }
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
        Button("Скопировать", systemImage: "doc.on.doc") {
          NSPasteboard.general.clearContents()
          NSPasteboard.general.setString("media-transcribe install", forType: .string)
        }
        .labelStyle(.iconOnly)
        .buttonStyle(.borderless)
      }
    }
  }
}

/// Строки состояния: Krisp (работает ли, последняя проба, место) и вход в YouTube.
struct StatusLines: View {
  let queue: Queue
  let space: KrispSpace?

  var body: some View {
    VStack(alignment: .leading, spacing: 2) {
      HStack(spacing: 4) {
        Image(systemName: queue.krisp.ok ? "checkmark.circle" : "xmark.circle")
        Text(queue.krisp.ok ? "Krisp работает" : "Krisp не отвечает как нужно")
        if let probe = parseISO(queue.krisp.lastProbe) {
          Text("· проба").foregroundStyle(.secondary)
          Text(probe, style: .relative).foregroundStyle(.secondary)
        }
      }
      if let space {
        HStack(spacing: 4) {
          Image(systemName: space.isLow ? "exclamationmark.triangle" : "internaldrive")
          Text(spaceText(space))
        }
      }
      HStack(spacing: 4) {
        Image(systemName: youtubeSymbol)
        Text(youtubeText)
      }
    }
    .font(.caption)
  }

  private var youtubeSymbol: String {
    queue.youtube.loggedIn == false
      ? "person.crop.circle.badge.exclamationmark" : "person.crop.circle"
  }

  private var youtubeText: String {
    switch queue.youtube.loggedIn {
    case true: "YouTube: вход выполнен"
    case false: "YouTube: нужен вход (профиль Chrome «YouTube»)"
    default: "YouTube: вход не проверен"
    }
  }

  private func spaceText(_ space: KrispSpace) -> String {
    let used = ByteCountFormatter.string(fromByteCount: space.usedBytes, countStyle: .file)
    let meetings = "\(space.meetings) \(plural(space.meetings, "встреча", "встречи", "встреч"))"
    guard let limit = space.limitBytes else { return "Место в Krisp: занято \(used), \(meetings)" }
    let total = ByteCountFormatter.string(fromByteCount: limit, countStyle: .file)
    return "Место в Krisp: \(used) из \(total), \(meetings)" + (space.isLow ? " — мало" : "")
  }
}
