import AppKit
import MediaTranscribeKit
import SwiftUI
import UniformTypeIdentifiers

/// Форма добавления: ссылка или путь к файлу, снимки экрана и раскрывашка «Ещё».
/// Все строки идут от левого края окна меню, без своих отступов: сетка у всего окна одна.
struct AddForm: View {
  let model: AppModel
  @Binding var link: String
  @Binding var options: AddOptions
  let adding: Bool
  let onAdd: () -> Void
  @State private var showMore = false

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
      moreSection
      if let notice = model.lastNotice {
        Text(notice).font(.caption).foregroundStyle(.secondary)
      }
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
    }
    .lineLimit(1)
  }

  /// Раскрывашка «Ещё»: шеврон и содержимое прижаты к левому краю, как остальные строки окна.
  private var moreSection: some View {
    VStack(alignment: .leading, spacing: 6) {
      Button {
        showMore.toggle()
      } label: {
        HStack(spacing: 4) {
          Image(systemName: "chevron.right")
            .rotationEffect(.degrees(showMore ? 90 : 0))
            .frame(width: 10)
          Text("Ещё")
          Spacer(minLength: 0)
        }
        .contentShape(.rect)
      }
      .buttonStyle(.plain)
      .accessibilityValue(showMore ? "Раскрыто" : "Свёрнуто")
      if showMore {
        VStack(alignment: .leading, spacing: 6) {
          Picker("Язык речи", selection: $options.lang) {
            ForEach(LanguageChoice.allCases) { choice in Text(choice.title).tag(choice) }
          }
          .fixedSize()
          Text(LanguageChoice.hint)
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
          Toggle("Сохранить исходное видео", isOn: $options.keepMedia)
            .help("Оставить скачанное видео или аудио рядом с расшифровкой")
          Toggle("Сразу, не ждать других расшифровок", isOn: $options.now)
            .help("Начать эту расшифровку сразу, не дожидаясь остальных")
        }
      }
    }
    .font(.caption)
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
