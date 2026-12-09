import MediaTranscribeKit
import SwiftUI

enum SpeakersWindow {
  static let id = "speakers"
}

/// Окно «Имена спикеров»: список «Спикер N» и поле имени у каждого.
struct SpeakersView: View {
  let model: AppModel
  @State private var original: [SpeakerEntry] = []
  @State private var entries: [SpeakerEntry] = []
  @State private var loading = true
  @State private var saving = false
  @State private var failed = false
  @Environment(\.dismiss) private var dismiss

  var body: some View {
    VStack(alignment: .leading, spacing: 10) {
      if let job = model.speakersJob {
        Text(job.title.isEmpty ? "Запись" : job.title)
          .font(.headline)
          .lineLimit(2)
        content(job: job)
      } else {
        Text("Выберите готовую расшифровку в окне меню.").foregroundStyle(.secondary)
      }
    }
    .padding(16)
    .frame(width: 380)
    .task(id: model.speakersJob?.id) { await load() }
  }

  @ViewBuilder
  private func content(job: Job) -> some View {
    if loading {
      ProgressView("Загружаем список…").controlSize(.small)
    } else if failed {
      Text(model.lastError ?? "Не удалось получить список спикеров.")
        .font(.caption).foregroundStyle(.red)
      Button("Попробовать снова") { Task { await load() } }
    } else if entries.isEmpty {
      Text("В этой записи не нашлось отдельных спикеров.").foregroundStyle(.secondary)
    } else {
      Text("Имя заменит «Спикер N» в расшифровке. Пустое поле вернёт подпись по умолчанию.")
        .font(.caption).foregroundStyle(.secondary)
        .fixedSize(horizontal: false, vertical: true)
      ForEach($entries) { $entry in
        HStack {
          Text(defaultTitle(entry)).frame(width: 90, alignment: .leading)
          TextField("Имя", text: $entry.name)
            .textFieldStyle(.roundedBorder)
            .accessibilityLabel("Имя для «\(defaultTitle(entry))»")
        }
      }
      HStack {
        if let error = model.lastError { Text(error).font(.caption).foregroundStyle(.red) }
        Spacer()
        Button("Закрыть") { dismiss() }
        Button("Сохранить") { Task { await save(job: job) } }
          .keyboardShortcut(.defaultAction)
          .disabled(saving || speakerChanges(original: original, edited: entries).isEmpty)
          .help("Записать имена в расшифровку")
      }
    }
  }

  private func defaultTitle(_ entry: SpeakerEntry) -> String {
    isDefaultSpeakerLabel(entry.label, key: entry.key) ? entry.label : "Спикер \(entry.key)"
  }

  private func load() async {
    guard let job = model.speakersJob else { return }
    loading = true
    failed = false
    let result = await model.loadSpeakers(job: job)
    apply(result)
  }

  private func save(job: Job) async {
    saving = true
    defer { saving = false }
    let changes = speakerChanges(original: original, edited: entries)
    if let result = await model.saveSpeakers(job: job, names: changes) {
      apply(result)
      dismiss()
    }
  }

  private func apply(_ result: [SpeakerEntry]?) {
    loading = false
    failed = result == nil
    original = result ?? []
    entries = result ?? []
  }
}
