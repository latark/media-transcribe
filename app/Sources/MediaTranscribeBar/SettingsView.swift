import AppKit
import MediaTranscribeKit
import SwiftUI

struct SettingsView: View {
  let notifications: NotificationService
  let model: AppModel
  @AppStorage(SettingsKey.notificationsEnabled) private var notificationsEnabled = true
  @AppStorage(SettingsKey.showIcon) private var showIcon = true
  @State private var denied = false
  @State private var loginStatus = LoginItemService.status
  @State private var loginError: String?
  @State private var newHost = ""
  @State private var limitField = ""
  @State private var hostsError: String?
  @State private var limitError: String?
  @State private var saved: String?
  @State private var engineError: String?
  @State private var hotwordsField = ""
  @State private var hotwordsError: String?

  private var loginItem: LoginItemPresentation { loginItemPresentation(status: loginStatus) }

  var body: some View {
    Form {
      Toggle(
        "Уведомления",
        isOn: Binding(
          get: { notificationsEnabled },
          set: { newValue in
            denied = false
            if newValue {
              // Разрешение спрашиваем здесь, в момент включения.
              Task {
                let granted = await notifications.requestAuthorization()
                notificationsEnabled = granted
                denied = !granted
              }
            } else {
              notificationsEnabled = false
            }
          }))
      if denied {
        Text(
          NotificationService.isAvailable
            ? "Mac не разрешил уведомления. Включите их в Системных настройках."
            : "Уведомления доступны только в установленном приложении Media Transcribe."
        )
        .font(.caption)
        .foregroundStyle(.secondary)
      }
      Toggle("Показывать иконку в строке меню", isOn: $showIcon)
      Text("Служба и команда media-transcribe работают и без значка в строке меню.")
        .font(.caption)
        .foregroundStyle(.secondary)
      Toggle(
        "Открывать при входе в систему",
        isOn: Binding(
          get: { loginItem.isOn },
          set: { newValue in
            loginError = LoginItemService.set(enabled: newValue)
            loginStatus = LoginItemService.status
          }))
      if loginItem.needsApproval {
        HStack {
          Text("Разрешите приложению автозапуск в Системных настройках.")
            .font(.caption)
            .foregroundStyle(.secondary)
          Spacer()
          Button("Открыть Настройки") { LoginItemService.openSystemSettings() }
        }
      }
      Text(
        "После сбоя или перезагрузки приложение вернётся в строку меню. «Выйти» закрывает его до следующего входа."
      )
      .font(.caption)
      .foregroundStyle(.secondary)
      if let loginError {
        Text("Не удалось изменить автозапуск.")
          .font(.caption)
          .foregroundStyle(.secondary)
          .help(loginError)
      }
      serviceSection
      engineSection
    }
    .task(id: model.connection) {
      await model.loadServiceSettings()
      fillFields()
    }
    .onAppear {
      loginStatus = LoginItemService.status
      Task {
        let status = await notifications.authorization()
        denied = notificationsEnabled && status == .denied
      }
    }
    .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification))
    {
      _ in loginStatus = LoginItemService.status
    }
    .formStyle(.grouped)
    .frame(width: 420)
    .padding()
  }

  private var connected: Bool { model.connection == .connected }

  @ViewBuilder
  private var serviceSection: some View {
    Section("Служба расшифровки") {
      if !connected {
        Text("Служба сейчас не отвечает, поэтому эти настройки недоступны.")
          .font(.caption)
          .foregroundStyle(.secondary)
      }
      Text(serviceVersionText(model.serviceVersion))
        .font(.caption)
        .foregroundStyle(.secondary)
      if let on = model.serviceSettings?.updateCheck {
        Toggle(
          "Проверять новые версии раз в сутки",
          isOn: Binding(
            get: { on },
            set: { value in Task { _ = await model.saveUpdateCheck(value) } })
        )
        .disabled(!connected)
      }
      sitesBlock
      VStack(alignment: .leading, spacing: 4) {
        HStack {
          Text("Лимит места Krisp, ГБ")
          Spacer()
          TextField(
            "Лимит места Krisp, ГБ", text: $limitField, prompt: Text(currentDefaultLimitText)
          )
          .labelsHidden()
          .textFieldStyle(.roundedBorder)
          .frame(maxWidth: 90)
          .multilineTextAlignment(.trailing)
          .onSubmit { Task { await saveLimit() } }
          Button("Сохранить") { Task { await saveLimit() } }
            .disabled(!connected || limitField == currentLimitText)
        }
        Text(
          limitError
            ?? "По умолчанию \(limitGBText(model.serviceSettings?.krispLimitDefaultBytes ?? 10_000_000_000)) ГБ. Пустое поле вернёт это значение."
        )
        .font(.caption)
        .foregroundStyle(limitError == nil ? Color.secondary : Color.red)
        .fixedSize(horizontal: false, vertical: true)
      }
      if let saved {
        Text(saved).font(.caption).foregroundStyle(.secondary)
      }
    }
  }

  /// Чем расшифровывать (ADR 0009): Krisp — разгрузка Mac, по умолчанию расшифровка на Mac. У старой службы
  /// настроек движка нет — раздела нет.
  @ViewBuilder
  private var engineSection: some View {
    if let s = model.serviceSettings, s.hasEngine {
      Section("Расшифровка") {
        enginePicker(
          "Чем расшифровывать", key: "engine", value: s.engine, choices: EngineMode.choices)
        if s.engine == EngineMode.auto {
          enginePicker(
            "Если Krisp не ответил", key: "krisp_failure", value: s.krispFailure,
            choices: KrispFailure.choices)
        }
        if s.engine != EngineMode.krisp {
          enginePicker(
            "Модель на Mac", key: "local_model", value: s.localModel, choices: LocalModel.choices)
        }
        if s.engine != EngineMode.krisp && s.hasHotwords {
          hotwordsBlock(s)
        }
        if let hint = localHintText(s) {
          Text(hint).font(.caption).foregroundStyle(.secondary).fixedSize(
            horizontal: false, vertical: true)
        }
        if let engineError {
          Text(engineError).font(.caption).foregroundStyle(.red).fixedSize(
            horizontal: false, vertical: true)
        }
      }
      .disabled(!connected)
    }
  }

  private func hotwordsBlock(_ s: ServiceSettings) -> some View {
    VStack(alignment: .leading, spacing: 4) {
      HStack {
        TextField("Термины", text: $hotwordsField, prompt: Text("Kubernetes, Claude Code"))
          .textFieldStyle(.roundedBorder)
          .onSubmit { Task { await saveHotwords() } }
        Button("Сохранить") { Task { await saveHotwords() } }
          .disabled(parseHotwords(hotwordsField) == s.hotwords)
      }
      Text(hotwordsError ?? hotwordsHintText)
        .font(.caption)
        .foregroundStyle(hotwordsError == nil ? Color.secondary : Color.red)
        .fixedSize(horizontal: false, vertical: true)
    }
  }

  private func saveHotwords() async {
    hotwordsError = await model.saveHotwords(parseHotwords(hotwordsField))
    if hotwordsError == nil, let s = model.serviceSettings {
      hotwordsField = hotwordsText(s.hotwords)
    }
  }

  private func enginePicker(
    _ title: String, key: String, value: String, choices: [(value: String, title: String)]
  ) -> some View {
    Picker(
      title,
      selection: Binding(
        get: { value },
        set: { newValue in
          guard newValue != value else { return }
          Task { engineError = await model.saveEngineSetting(key, newValue) }
        })
    ) {
      ForEach(choices, id: \.value) { choice in Text(choice.title).tag(choice.value) }
    }
  }

  private var knownSites: [KnownSite] { model.serviceSettings?.knownSites ?? [] }
  private var mySites: [String] { model.serviceSettings?.extraHosts ?? [] }

  @ViewBuilder
  private var sitesBlock: some View {
    Text("Сайты").font(.headline)
    if !knownSites.isEmpty {
      VStack(alignment: .leading, spacing: 4) {
        Text("Известные площадки").font(.subheadline)
        ForEach(knownSites) { site in
          VStack(alignment: .leading, spacing: 0) {
            Text(site.title)
            Text(knownSiteDomainsText(site))
              .font(.caption)
              .foregroundStyle(.secondary)
          }
          .accessibilityElement(children: .combine)
        }
      }
    }
    VStack(alignment: .leading, spacing: 4) {
      Text("Ваши сайты").font(.subheadline)
      if mySites.isEmpty {
        Text("Пока нет.").font(.caption).foregroundStyle(.secondary)
      }
      ForEach(mySites, id: \.self) { host in
        HStack {
          Text(host)
          Spacer()
          Button {
            Task { await removeSite(host) }
          } label: {
            Image(systemName: "minus.circle")
          }
          .buttonStyle(.borderless)
          .disabled(!connected)
          .help("Убрать \(host)")
          .accessibilityLabel("Убрать \(host)")
        }
      }
      HStack {
        // В сгруппированной форме заголовок TextField встаёт подписью слева и сжимает поле до курсора:
        // подпись прячем, подсказку показываем внутри поля.
        TextField("Добавить сайт", text: $newHost, prompt: Text("example.org"))
          .labelsHidden()
          .textFieldStyle(.roundedBorder)
          .frame(maxWidth: .infinity)
          .onSubmit { Task { await addSite() } }
        Button("Добавить") { Task { await addSite() } }
          .disabled(!connected || parseHosts(newHost).isEmpty)
      }
      .disabled(!connected)
      if let hostsError {
        Text(hostsError)
          .font(.caption)
          .foregroundStyle(hostsError == hostAlreadyListedText ? Color.secondary : Color.red)
          .fixedSize(horizontal: false, vertical: true)
      }
    }
  }

  private var currentDefaultLimitText: String {
    limitGBText(model.serviceSettings?.krispLimitDefaultBytes ?? 10_000_000_000)
  }

  private var currentLimitText: String {
    model.serviceSettings.map { limitGBText($0.krispLimitBytes) } ?? ""
  }

  private func fillFields() {
    guard let s = model.serviceSettings else { return }
    limitField = limitGBText(s.krispLimitBytes)
    hotwordsField = hotwordsText(s.hotwords)
  }

  private func addSite() async {
    saved = nil
    switch addHost(newHost, known: knownSites, mine: mySites) {
    case .empty:
      return
    case .alreadyListed:
      hostsError = hostAlreadyListedText
    case .add(let hosts):
      hostsError = await model.saveExtraHosts(hosts)
      if hostsError == nil { newHost = "" }
    }
  }

  private func removeSite(_ host: String) async {
    saved = nil
    hostsError = await model.saveExtraHosts(removeHost(host, from: mySites))
  }

  private func saveLimit() async {
    saved = nil
    let text = limitField.trimmingCharacters(in: .whitespaces)
    let bytes = limitBytes(fromGB: text)
    if !text.isEmpty && bytes == nil {
      limitError = "Введите число гигабайт, например 10 или 7,5."
      return
    }
    limitError = await model.saveKrispLimit(bytes: bytes)
    if limitError == nil {
      limitField = currentLimitText
      saved = "Лимит сохранён."
    }
  }
}
