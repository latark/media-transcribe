import AppKit
import MediaTranscribeKit
import SwiftUI

struct JobRow: View {
  let model: AppModel
  let job: Job
  /// Подтверждение отмены показываем в строке: окно меню закрывается при потере фокуса.
  @State private var confirmingCancel = false
  @State private var confirmingAgain = false
  /// Путь только что скопирован: на пару секунд значок кнопки — галочка.
  @State private var copied = false
  @Environment(\.openWindow) private var openWindow

  var body: some View {
    VStack(alignment: .leading, spacing: 4) {
      HStack(alignment: .firstTextBaseline) {
        Text(rowTitle)
          .lineLimit(1)
          .truncationMode(.middle)
          .help(rowTitle)  // длинное название обрезано посередине: при наведении — целиком
        Spacer(minLength: 4)
        actions
      }
      HStack(spacing: 6) {
        if job.needsSpinner {
          ProgressView().controlSize(.small)
            .accessibilityLabel(jobActionLabel("Идёт работа", job: job))
        }
        Text(jobSubtitle(job))
          .font(.caption)
          .foregroundStyle(job.state == JobState.dead ? .red : .secondary)
          .lineLimit(2)
          .help(rowHelp)
      }
      ForEach([jobCheckNote(job), jobFallbackNote(job)].compactMap { $0 }, id: \.self) { note in
        Text(note)
          .font(.caption)
          .foregroundStyle(.orange)
          .lineLimit(2)
          .help(note)
      }
      if job.isWorking, let progress = job.stepProgress {
        ProgressView(value: min(max(progress, 0), 1))
          .accessibilityLabel(jobActionLabel("Ход расшифровки", job: job))
          .accessibilityValue(
            min(max(progress, 0), 1).formatted(.percent.precision(.fractionLength(0))))
      }
      if job.waitsDecision && model.supports(ServiceCap.decide) {
        HStack {
          Spacer()
          Button(decideContinueTitle) { Task { await model.decide(job: job, proceed: true) } }
            .help("Расшифровать эту запись, хотя похожая уже есть")
          Button(decideCancelTitle, role: .destructive) {
            Task { await model.decide(job: job, proceed: false) }
          }
          .help("Не расшифровывать: скачанное будет удалено")
        }
        .font(.caption)
        .buttonStyle(.borderless)
      }
      if confirmingCancel {
        HStack {
          Text("Скачанные файлы и промежуточные результаты будут удалены.").font(.caption)
          Spacer()
          Button("Отменить задание", role: .destructive) {
            confirmingCancel = false
            Task { await model.cancel(job: job) }
          }
          Button("Оставить") { confirmingCancel = false }
        }
        .font(.caption)
        .buttonStyle(.borderless)
      }
      if confirmingAgain {
        HStack {
          Text("Расшифровать эту запись ещё раз? Прежняя расшифровка останется в папке.")
            .font(.caption)
          Spacer()
          Button("Расшифровать") {
            confirmingAgain = false
            Task { _ = await model.transcribeAgain(job: job) }
          }
          Button("Не надо") { confirmingAgain = false }
        }
        .font(.caption)
        .buttonStyle(.borderless)
      }
    }
    .contextMenu {
      if job.canOpen {
        Button("Имена спикеров…", action: showSpeakers)
        if model.supports(ServiceCap.again) {
          Button("Расшифровать заново…", action: askAgain)
        }
      }
      if job.canForget {
        if job.canOpen { Divider() }
        Button(forgetTitle, action: forget)
      }
    }
    // Пункты меню по правому клику VoiceOver не видит: те же действия — в его списке действий.
    .accessibilityElement(children: .contain)
    .modifier(
      RowAccessibilityActions(
        job: job, canAgain: model.supports(ServiceCap.again), showSpeakers: showSpeakers,
        askAgain: askAgain, forget: forget))
  }

  /// При наведении на подпись — подробности ошибки и чем расшифровано.
  private var rowHelp: String {
    [jobErrorDetail(job), jobEngineText(job).map { "Расшифровка: \($0)" }]
      .compactMap { $0 }.joined(separator: "\n")
  }

  private var rowTitle: String { job.title.isEmpty ? (job.url ?? job.key) : job.title }

  private func showSpeakers() {
    model.speakersJob = job
    openWindow(id: SpeakersWindow.id)
    NSApp.activate()
  }

  private func askAgain() { confirmingAgain = true }

  private func forget() { Task { await model.forget(job: job) } }

  private func copyPath() async {
    guard await model.copyFolderPath(job: job) else { return }
    copied = true
    try? await Task.sleep(for: .seconds(2))
    copied = false
  }

  private var actions: some View {
    HStack(spacing: 8) {
      if job.canOpen {
        // Слева направо: скопировать путь, папка, расшифровка (порядок — решение владельца 23.12).
        Button(
          copied ? "Путь скопирован" : "Скопировать путь к папке",
          systemImage: copied ? "checkmark" : "doc.on.doc"
        ) {
          Task { await copyPath() }
        }
        .accessibilityLabel(jobActionLabel("Скопировать путь к папке", job: job))
        .help("Скопировать путь к папке этого задания — например, чтобы отдать агенту")
        Button("Показать в Finder", systemImage: "folder") {
          Task { await model.open(job: job, .folder) }
        }
        .accessibilityLabel(jobActionLabel("Показать в Finder", job: job))
        .help("Показать папку этого задания в Finder")
        Button("Открыть расшифровку", systemImage: "doc.text") {
          Task { await model.open(job: job, .transcript) }
        }
        .accessibilityLabel(jobActionLabel("Открыть расшифровку", job: job))
        .help("Открыть файл с расшифровкой")
      }
      if job.canRetry {
        Button("Попробовать снова", systemImage: "arrow.clockwise") {
          Task { await model.retry(job: job) }
        }
        .accessibilityLabel(jobActionLabel("Попробовать снова", job: job))
      }
      if job.canResume {
        Button("Продолжить задание", systemImage: "play.fill") {
          Task { await model.resume(job: job) }
        }
        .accessibilityLabel(jobActionLabel("Продолжить задание", job: job))
      } else if job.canPause {
        Button("Поставить задание на паузу", systemImage: "pause.fill") {
          Task { await model.pause(job: job) }
        }
        .accessibilityLabel(jobActionLabel("Поставить задание на паузу", job: job))
      }
      if job.canCancel {
        Button("Отменить задание", systemImage: "xmark") { confirmingCancel = true }
          .accessibilityLabel(jobActionLabel("Отменить задание", job: job))
      }
    }
    .labelStyle(.iconOnly)
    .buttonStyle(.borderless)
  }
}

/// Действия из контекстного меню строки — и в списке действий VoiceOver.
private struct RowAccessibilityActions: ViewModifier {
  let job: Job
  let canAgain: Bool
  let showSpeakers: () -> Void
  let askAgain: () -> Void
  let forget: () -> Void

  func body(content: Content) -> some View {
    content.accessibilityActions {
      if job.canOpen {
        Button("Имена спикеров", action: showSpeakers)
        if canAgain { Button("Расшифровать заново", action: askAgain) }
      }
      if job.canForget { Button(forgetTitle, action: forget) }
    }
  }
}
