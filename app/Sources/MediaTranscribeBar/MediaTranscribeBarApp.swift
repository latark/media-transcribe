import AppKit
import MediaTranscribeKit
import SwiftUI

@main
struct MediaTranscribeBarApp: App {
  @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
  /// Одно окружение на процесс: `App` может пересоздаваться, а сокет и службы — нет.
  private let env = AppEnvironment.shared
  @AppStorage(SettingsKey.showIcon) private var showIcon = true

  var body: some Scene {
    MenuBarExtra(isInserted: $showIcon) {
      MainView(model: env.model)
    } label: {
      let state = env.model.iconState
      Image(nsImage: MenuBarGlyph.image(for: state.badge))
        .accessibilityLabel(state.accessibilityLabel)
    }
    .menuBarExtraStyle(.window)

    // Своё окно, а не сцена Settings: на Tahoe SettingsLink из приложения-аксессуара не открывается.
    // Если иконка скрыта, при запуске показываем настройки — иначе до них не добраться.
    Window("Настройки Media Transcribe", id: SettingsWindow.id) {
      SettingsView(notifications: env.notifications, model: env.model)
    }
    .windowResizability(.contentSize)
    .defaultLaunchBehavior(
      UserDefaults.standard.object(forKey: SettingsKey.showIcon) as? Bool ?? true
        ? .suppressed : .presented)

    Window("Имена спикеров", id: SpeakersWindow.id) {
      SpeakersView(model: env.model)
    }
    .windowResizability(.contentSize)
    .defaultLaunchBehavior(.suppressed)
  }
}

enum SettingsWindow {
  static let id = "settings"
}
