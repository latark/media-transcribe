import AppKit
import MediaTranscribeKit
import SwiftUI
import UniformTypeIdentifiers

/// Форма добавления: ссылка или путь к файлу, снимки экрана и раскрывашка «Ещё».
struct AddForm: View {
  let model: AppModel
  @Binding var link: String
  @Binding var options: AddOptions
  let adding: Bool
  let onAdd: () -> Void
  @State private var showMore = false

  var body: some View {
    VStack(alignment: .leading, spacing: 6) {
      TextField("Ссылка на запись или путь к файлу", text: $link)
        .textFieldStyle(.roundedBorder)
        .onSubmit(onAdd)
        .help("Вставьте ссылку или перетащите файл в это окно")
      HStack {
        Picker(framesTitle, selection: $options.frames) {
          ForEach(FramesMode.allCases) { mode in
            Text(framesLabel(mode)).tag(mode).help(framesHelp(mode))
          }
        }
        .fixedSize()
        .help(framesHelp(options.frames))
        if options.frames == .interval {
          TextField("Секунд", value: intervalBinding, format: .number)
            .frame(width: 44)
            .textFieldStyle(.roundedBorder)
            .accessibilityLabel("Интервал между снимками, секунд")
          Text("сек.").foregroundStyle(.secondary)
        }
        Spacer()
        Button("Выбрать файл…") { chooseFile() }
          .help("Выбрать на Mac аудио или видео для расшифровки")
        Button("Добавить", action: onAdd)
          .help("Поставить запись на расшифровку")
          .keyboardShortcut(.defaultAction)
          .disabled(link.trimmingCharacters(in: .whitespaces).isEmpty || adding)
      }
      DisclosureGroup("Ещё", isExpanded: $showMore) {
        VStack(alignment: .leading, spacing: 6) {
          Picker("Язык речи", selection: $options.lang) {
            ForEach(LanguageChoice.allCases) { choice in Text(choice.title).tag(choice) }
          }
          .fixedSize()
          Text(LanguageChoice.hint)
            .font(.caption)
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
          Toggle("Сохранить исходное видео", isOn: $options.keepMedia)
            .help("Оставить скачанное видео или аудио рядом с расшифровкой")
          Toggle("Сразу, не ждать других расшифровок", isOn: $options.now)
            .help("Начать эту расшифровку сразу, не дожидаясь остальных")
        }
        .padding(.top, 4)
      }
      .font(.caption)
      if let notice = model.lastNotice {
        Text(notice).font(.caption).foregroundStyle(.secondary)
      }
    }
  }

  private var intervalBinding: Binding<Int> {
    Binding(get: { options.every ?? 10 }, set: { options.every = $0 })
  }

  /// Выбор файла: после выбора запись добавляется сразу, с текущими настройками.
  private func chooseFile() {
    let panel = NSOpenPanel()
    panel.canChooseFiles = true
    panel.canChooseDirectories = false
    panel.allowsMultipleSelection = true
    panel.allowedContentTypes = [.audio, .movie]
    panel.prompt = "Добавить"
    panel.message = "Выберите аудио или видео для расшифровки"
    NSApp.activate()
    let chosen = options
    panel.begin { [model] response in
      guard response == .OK else { return }
      let paths = panel.urls.map(dropTarget)
      Task {
        for path in paths { _ = await model.add(target: path, options: chosen) }
      }
    }
  }
}
