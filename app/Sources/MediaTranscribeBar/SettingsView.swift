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
}
