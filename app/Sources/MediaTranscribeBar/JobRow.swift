import MediaTranscribeKit
import SwiftUI

struct JobRow: View {
  let model: AppModel
  let job: Job
  /// Подтверждение отмены показываем в строке: окно меню закрывается при потере фокуса.
  @State private var confirmingCancel = false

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
      }
      if job.isWorking, let progress = job.stepProgress {
        ProgressView(value: min(max(progress, 0), 1))
      }
      if confirmingCancel {
        HStack {
          Text("Файлы шагов будут удалены.").font(.caption)
          Spacer()
          Button("Отменить задание", role: .destructive) {
            confirmingCancel = false
            Task { await model.cancel(job: job) }
          }
          Button("Не отменять") { confirmingCancel = false }
        }
        .font(.caption)
        .buttonStyle(.borderless)
      }
    }
  }

  private var actions: some View {
    HStack(spacing: 6) {
      if job.canOpen {
        Button("Открыть расшифровку", systemImage: "doc.text") {
          Task { await model.open(job: job, .transcript) }
        }
        Button("Показать в Finder", systemImage: "folder") {
          Task { await model.open(job: job, .folder) }
        }
      }
      if job.canRetry {
        Button("Повторить", systemImage: "arrow.clockwise") {
          Task { await model.retry(job: job) }
        }
      }
      if job.canResume {
        Button("Продолжить", systemImage: "play.fill") {
          Task { await model.resume(job: job) }
        }
      } else if job.canPause {
        Button("Пауза", systemImage: "pause.fill") {
          Task { await model.pause(job: job) }
        }
      }
      if job.canCancel {
        Button("Отменить", systemImage: "xmark") { confirmingCancel = true }
      }
    }
    .labelStyle(.iconOnly)
    .buttonStyle(.borderless)
  }
}
