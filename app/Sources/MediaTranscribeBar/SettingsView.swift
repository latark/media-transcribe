import AppKit
import MediaTranscribeKit
import SwiftUI

struct SettingsView: View {
  let notifications: NotificationService
  let model: AppModel
  @AppStorage(SettingsKey.notificationsEnabled) private var notificationsEnabled = false
  @AppStorage(SettingsKey.showIcon) private var showIcon = true
  @State private var denied = false
  @State private var loginStatus = LoginItemService.status
  @State private var loginError: String?

  private var loginItem: LoginItemPresentation { loginItemPresentation(status: loginStatus) }

  /// Выбор профиля Chrome, в котором выполнен вход в YouTube, и проверка входа.
  @ViewBuilder private var youtubeSection: some View {
    Picker(
      "Аккаунт YouTube: профиль Chrome",
      selection: Binding(
        get: { model.selectedChromeProfile ?? "" },
        set: { dir in Task { await model.selectChromeProfile(dir) } })
    ) {
      ForEach(model.chromeProfiles) { profile in
        Text(chromeProfileLabel(profile)).tag(profile.dir)
      }
    }
    .disabled(model.chromeProfiles.isEmpty)
    HStack {
      TimelineView(.periodic(from: .now, by: 60)) { context in
        Text(
          youtubeStatusText(
            loggedIn: model.queue?.youtube.loggedIn,
            checked: parseISO(model.queue?.youtube.checked), now: context.date)
        )
        .font(.caption)
      }
      Spacer()
      Button("Проверить") { Task { await model.checkYoutube() } }
        .disabled(model.youtubeChecking)
        .help("Проверить, что в выбранном профиле Chrome выполнен вход в YouTube")
    }
    Text("Вход в YouTube нужен для роликов, которые отдаются только вошедшим в аккаунт.")
      .font(.caption)
      .foregroundStyle(.secondary)
  }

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
      youtubeSection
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
      Task { await model.loadChromeProfiles() }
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
