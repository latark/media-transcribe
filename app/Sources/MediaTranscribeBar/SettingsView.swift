import AppKit
import MediaTranscribeKit
import SwiftUI

struct SettingsView: View {
  let notifications: NotificationService
  @AppStorage(SettingsKey.notificationsEnabled) private var notificationsEnabled = false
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
            : "Уведомления работают только из собранного приложения (scripts/bundle.sh)."
        )
        .font(.caption)
        .foregroundStyle(.secondary)
      }
      Toggle("Показывать иконку в строке меню", isOn: $showIcon)
      Text("Служба и команда media-transcribe работают и без иконки.")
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
      if let loginError {
        Text(loginError).font(.caption).foregroundStyle(.secondary)
      }
    }
    .onAppear { loginStatus = LoginItemService.status }
    .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification))
    {
      _ in loginStatus = LoginItemService.status
    }
    .formStyle(.grouped)
    .frame(width: 420)
    .padding()
  }
}
