import AppKit
import MediaTranscribeKit
import SwiftUI

@main
struct MediaTranscribeBarApp: App {
  @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
  private var env: AppEnvironment { delegate.env }

  // Значок и окно меню — не сцена MenuBarExtra, а свои NSStatusItem и NSPanel
  // (MenuBarController.swift): у окна MenuBarExtra верх отрывался от строки меню при смене высоты.
  var body: some Scene {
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
