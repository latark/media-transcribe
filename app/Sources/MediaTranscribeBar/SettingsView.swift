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
  @State private var hostsField = ""
  @State private var limitField = ""
  @State private var hostsError: String?
  @State private var limitError: String?
  @State private var saved: String?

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
      VStack(alignment: .leading, spacing: 4) {
        HStack {
          TextField("Дополнительные сайты", text: $hostsField)
            .onSubmit { Task { await saveHosts() } }
          Button("Сохранить") { Task { await saveHosts() } }
            .disabled(
              !connected || hostsField == hostsText(model.serviceSettings?.extraHosts ?? []))
        }
        Text(hostsError ?? hostsHelp)
          .font(.caption)
          .foregroundStyle(hostsError == nil ? Color.secondary : Color.red)
          .fixedSize(horizontal: false, vertical: true)
      }
      VStack(alignment: .leading, spacing: 4) {
        HStack {
          TextField("Лимит места Krisp, ГБ", text: $limitField)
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

  private var currentLimitText: String {
    model.serviceSettings.map { limitGBText($0.krispLimitBytes) } ?? ""
  }

  private func fillFields() {
    guard let s = model.serviceSettings else { return }
    hostsField = hostsText(s.extraHosts)
    limitField = limitGBText(s.krispLimitBytes)
  }

  private func saveHosts() async {
    saved = nil
    hostsError = await model.saveExtraHosts(parseHosts(hostsField))
    if hostsError == nil {
      hostsField = hostsText(model.serviceSettings?.extraHosts ?? [])
      saved = "Сайты сохранены."
    }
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
