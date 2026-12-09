import AppKit
import MediaTranscribeKit
import SwiftUI

struct JobRow: View {
  let model: AppModel
  let job: Job
  /// Подтверждение отмены показываем в строке: окно меню закрывается при потере фокуса.
  @State private var confirmingCancel = false
  @State private var confirmingAgain = false
  @Environment(\.openWindow) private var openWindow

  var body: some View {
    VStack(alignment: .leading, spacing: 4) {
      HStack(alignment: .firstTextBaseline) {
        Text(job.title.isEmpty ? (job.url ?? job.key) : job.title)
          .lineLimit(1)
          .truncationMode(.middle)
        Spacer(minLength: 4)
        actions
      }
      HStack(spacing: 6) {
        if job.needsSpinner {
          ProgressView().controlSize(.small)
        }
        Text(jobSubtitle(job))
          .font(.caption)
          .foregroundStyle(job.state == JobState.dead ? .red : .secondary)
          .lineLimit(2)
          .help(jobErrorDetail(job) ?? jobSubtitle(job))
      }
      if job.isWorking, let progress = job.stepProgress {
        ProgressView(value: min(max(progress, 0), 1))
      }
      if job.waitsDecision {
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
        Button("Имена спикеров…") {
          model.speakersJob = job
          openWindow(id: SpeakersWindow.id)
          NSApp.activate()
        }
        Button("Расшифровать заново…") { confirmingAgain = true }
      }
      if job.canForget {
        if job.canOpen { Divider() }
        Button(forgetTitle) { Task { await model.forget(job: job) } }
      }
    }
  }

  private var actions: some View {
    HStack(spacing: 6) {
      if job.canOpen {
        Button("Открыть расшифровку", systemImage: "doc.text") {
          Task { await model.open(job: job, .transcript) }
        }
        .help("Открыть файл с расшифровкой")
        Button("Показать в Finder", systemImage: "folder") {
          Task { await model.open(job: job, .folder) }
        }
        .help("Показать папку этого задания в Finder")
      }
      if job.canRetry {
        Button("Попробовать снова", systemImage: "arrow.clockwise") {
          Task { await model.retry(job: job) }
        }
        .help("Попробовать снова")
      }
      if job.canResume {
        Button("Продолжить задание", systemImage: "play.fill") {
          Task { await model.resume(job: job) }
        }
        .help("Продолжить задание")
      } else if job.canPause {
        Button("Поставить задание на паузу", systemImage: "pause.fill") {
          Task { await model.pause(job: job) }
        }
        .help("Поставить задание на паузу")
      }
      if job.canCancel {
        Button("Отменить задание", systemImage: "xmark") { confirmingCancel = true }
          .help("Отменить задание")
      }
    }
    .labelStyle(.iconOnly)
    .buttonStyle(.borderless)
  }
}
