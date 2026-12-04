import AppKit
import MediaTranscribeKit
import SwiftUI

@main
struct MediaTranscribeBarApp: App {
  private let env = AppEnvironment()
  @AppStorage(SettingsKey.showIcon) private var showIcon = true

  var body: some Scene {
    MenuBarExtra(isInserted: $showIcon) {
      MainView(model: env.model)
    } label: {
      let state = env.model.iconState
      Image(systemName: state.symbolName)
        .accessibilityLabel(state.accessibilityLabel)
    }
    .menuBarExtraStyle(.window)

    // Своё окно, а не сцена Settings: на Tahoe SettingsLink из приложения-аксессуара не открывается.
    // Если иконка скрыта, при запуске показываем настройки — иначе до них не добраться.
    Window("Настройки Media Transcribe", id: SettingsWindow.id) {
      SettingsView(notifications: env.notifications)
    }
    .windowResizability(.contentSize)
    .defaultLaunchBehavior(
      UserDefaults.standard.object(forKey: SettingsKey.showIcon) as? Bool ?? true
        ? .suppressed : .presented)
  }
}

enum SettingsWindow {
  static let id = "settings"
}
