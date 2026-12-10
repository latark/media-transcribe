import AppKit
import MediaTranscribeKit
import SwiftUI
import UniformTypeIdentifiers

/// Форма добавления: ссылка или путь к файлу, снимки экрана и меню настроек.
/// Все строки идут от левого края окна меню, без своих отступов: сетка у всего окна одна.
struct AddForm: View {
  let model: AppModel
  @Binding var link: String
  @Binding var options: AddOptions
  let adding: Bool
  let onAdd: () -> Void

  private var canAdd: Bool { !link.trimmingCharacters(in: .whitespaces).isEmpty && !adding }

  var body: some View {
    VStack(alignment: .leading, spacing: 6) {
      HStack(spacing: 8) {
        linkField
        Button("Добавить", action: submit)
          .buttonStyle(.borderedProminent)
          .keyboardShortcut(.defaultAction)
          .disabled(!canAdd)
          .help("Поставить запись на расшифровку")
      }
      framesRow
    }
  }

  /// Поле ссылки с кнопкой выбора файла внутри, справа, как у поля поиска.
  private var linkField: some View {
    HStack(spacing: 4) {
      TextField("Ссылка на запись или путь к файлу", text: $link)
        .textFieldStyle(.plain)
        .onSubmit(submit)
        .help("Вставьте ссылку или перетащите файл в это окно")
      Button("Выбрать файл…", systemImage: "paperclip") { chooseFile() }
        .labelStyle(.iconOnly)
        .buttonStyle(.borderless)
        .help("Выбрать файл…")
    }
    .padding(.horizontal, 7)
    .padding(.vertical, 4)
    .background(Color(nsColor: .textBackgroundColor), in: .rect(cornerRadius: 6))
    .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color(nsColor: .separatorColor)))
  }

  /// «Снимки экрана» и выбор режима — одной строкой.
  private var framesRow: some View {
    HStack(spacing: 6) {
      Text(framesTitle).foregroundStyle(.secondary)
      Picker(framesTitle, selection: $options.frames) {
        ForEach(FramesMode.allCases) { mode in
          Text(framesLabel(mode)).tag(mode).help(framesHelp(mode))
        }
      }
      .labelsHidden()
      .fixedSize()
      .help(framesHelp(options.frames))
      if options.frames == .interval {
        TextField("Секунд", value: intervalBinding, format: .number)
          .frame(width: 44)
          .textFieldStyle(.roundedBorder)
          .accessibilityLabel("Интервал между снимками, секунд")
        Text("сек.").foregroundStyle(.secondary)
      }
      Spacer(minLength: 0)
      if let badge = addOptionsBadge(options) {
        Text(badge)
          .font(.caption)
          .foregroundStyle(.secondary)
          .lineLimit(1)
          .truncationMode(.tail)
          .layoutPriority(-1)
          .help("Выбрано не по умолчанию")
      }
      optionsMenu
    }
    .lineLimit(1)
  }

  /// Настройки добавления одним меню: язык речи, исходное видео, «сразу». Высоту формы оно не меняет.
  private var optionsMenu: some View {
    Menu {
      if model.supports(ServiceCap.lang) {
        Section(LanguageChoice.menuHint) {
          Picker("Язык речи", selection: $options.lang) {
            ForEach(LanguageChoice.allCases) { choice in Text(choice.title).tag(choice) }
          }
          .pickerStyle(.menu)
        }
      }
      if model.supports(ServiceCap.keepMedia) {
        Toggle("Сохранить исходное видео", isOn: $options.keepMedia)
      }
      Toggle("Сразу, не ждать других расшифровок", isOn: $options.now)
    } label: {
      Image(systemName: "slider.horizontal.3")
    }
    .menuStyle(.borderlessButton)
    .menuIndicator(.hidden)
    .fixedSize()
    .help("Язык речи, исходное видео, «сразу». " + LanguageChoice.hint)
    .accessibilityLabel("Настройки добавления")
  }

  private var intervalBinding: Binding<Int> {
    Binding(get: { options.every ?? 10 }, set: { options.every = $0 })
  }

  /// Enter в поле и кнопка «Добавить»: пустое поле не добавляется.
  private func submit() {
    if canAdd { onAdd() }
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
