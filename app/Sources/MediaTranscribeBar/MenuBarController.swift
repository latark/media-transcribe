import AppKit
import MediaTranscribeKit
import SwiftUI

/// Значок в строке меню и окно меню под ним — свои NSStatusItem и NSPanel вместо MenuBarExtra(.window).
///
/// Почему не MenuBarExtra: у его окна размер меняет сама система и держит нижний край, а настроить,
/// откуда окно растёт, нельзя (форумы Apple, thread 741553 и 741601). Здесь рамку ставим сами:
/// при каждом показе и каждой смене размера содержимого — от рамки значка и экрана
/// (`MenuPanelLayout`), поэтому верх окна всегда у нижнего края строки меню.
/// Образец — lfroms/fluid-menu-bar-extra (MIT), код свой и меньше.
final class MenuBarController: NSObject, NSWindowDelegate {
  /// Окно меню показано: MainView подставляет ссылку из буфера и обновляет место Krisp.
  static let didOpenNotification = Notification.Name("MediaTranscribeBar.menuDidOpen")

  private let model: AppModel
  private var statusItem: NSStatusItem?
  private var panel: MenuPanel?
  private var isOpen = false
  /// Последний размер содержимого, который сообщил SwiftUI.
  private var contentSize: CGSize = .zero
  private var monitors: [Any] = []
  private var outsideClickMonitor: Any?
  private var tokens: [NSObjectProtocol] = []

  init(model: AppModel) {
    self.model = model
    super.init()
    applyShowIcon()
    // Настройка «Показывать иконку» и возврат иконки при повторном запуске пишут UserDefaults.
    tokens.append(
      NotificationCenter.default.addObserver(
        forName: UserDefaults.didChangeNotification, object: nil, queue: .main
      ) { [weak self] _ in MainActor.assumeIsolated { self?.applyShowIcon() } })
    // Переход в другое приложение закрывает окно, как меню.
    tokens.append(
      NSWorkspace.shared.notificationCenter.addObserver(
        forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main
      ) { [weak self] note in
        let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
        let other = app?.processIdentifier != ProcessInfo.processInfo.processIdentifier
        MainActor.assumeIsolated { if other { self?.close() } }
      })
    installLocalMonitors()
    trackIcon()
  }

  // MARK: Значок

  private var showIcon: Bool {
    UserDefaults.standard.object(forKey: SettingsKey.showIcon) as? Bool ?? true
  }

  private func applyShowIcon() {
    if showIcon, statusItem == nil {
      let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
      item.autosaveName = "MediaTranscribeBar"
      item.button?.target = self
      // Клик мышью перехватывает локальный монитор; действие — для VoiceOver и клавиатуры.
      item.button?.action = #selector(togglePanel)
      statusItem = item
      updateIcon()
    } else if !showIcon, let item = statusItem {
      close()
      NSStatusBar.system.removeStatusItem(item)
      statusItem = nil
    }
  }

  /// Иконка-состояние: следим за `model.iconState` через Observation и перерисовываем значок.
  private func trackIcon() {
    withObservationTracking {
      _ = model.iconState
    } onChange: { [weak self] in
      Task { @MainActor in
        self?.updateIcon()
        self?.trackIcon()
      }
    }
    updateIcon()
  }

  private func updateIcon() {
    guard let button = statusItem?.button else { return }
    let state = model.iconState
    button.image = MenuBarGlyph.image(for: state.badge)
    button.setAccessibilityLabel(state.accessibilityLabel)
  }

  // MARK: Окно

  @objc private func togglePanel() {
    if isOpen { close() } else { open() }
  }

  private func makePanel() -> MenuPanel {
    let root = MainView(model: model)
      .fixedSize()
      .onGeometryChange(for: CGSize.self) {
        $0.size
      } action: { [weak self] size in
        self?.contentDidResize(to: size)
      }
      .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
    let panel = MenuPanel(content: root)
    panel.delegate = self
    panel.onCancel = { [weak self] in self?.close() }
    return panel
  }

  private func open() {
    guard !isOpen, let button = statusItem?.button else { return }
    let panel = self.panel ?? makePanel()
    self.panel = panel
    isOpen = true
    if contentSize == .zero { contentSize = panel.fittingContentSize }
    place(panel, animated: false)
    button.highlight(true)
    // Строка меню в полноэкранном режиме не прячется, пока окно открыто (как у меню).
    DistributedNotificationCenter.default().post(name: .beginMenuTracking, object: nil)
    panel.makeKeyAndOrderFront(nil)
    startOutsideClickMonitor()
    NotificationCenter.default.post(name: Self.didOpenNotification, object: nil)
  }

  /// Флаг ставится до orderOut: orderOut снимает фокус, и windowDidResignKey зовёт close() снова.
  private func close() {
    guard isOpen else { return }
    isOpen = false
    stopOutsideClickMonitor()
    DistributedNotificationCenter.default().post(name: .endMenuTracking, object: nil)
    statusItem?.button?.highlight(false)
    panel?.orderOut(nil)
  }

  private func contentDidResize(to size: CGSize) {
    guard size != contentSize, size.width > 0, size.height > 0 else { return }
    contentSize = size
    guard isOpen, let panel else { return }
    place(panel, animated: true)
  }

  /// Рамка — от рамки значка, а не от прежнего места окна (`MenuPanelLayout`).
  private func place(_ panel: NSPanel, animated: Bool) {
    guard let statusWindow = statusItem?.button?.window else { return }
    let screens = NSScreen.screens.map {
      MenuPanelLayout.Screen(frame: $0.frame, visible: $0.visibleFrame)
    }
    let anchor = statusWindow.frame
    let frame = MenuPanelLayout.frame(
      content: contentSize, statusItem: anchor,
      screen: MenuPanelLayout.screen(for: anchor, among: screens))
    guard frame != panel.frame else { return }
    panel.setFrame(frame, display: true, animate: animated)
    panel.invalidateShadow()
  }

  // MARK: Закрытие как у меню

  func windowDidResignKey(_ notification: Notification) { close() }

  private func installLocalMonitors() {
    // Клик по значку открывает и закрывает окно. Событие гасим, чтобы кнопка осталась подсвеченной.
    if let monitor = NSEvent.addLocalMonitorForEvents(
      matching: [.leftMouseDown, .rightMouseDown],
      handler: { [weak self] event in
        guard let self, let button = self.statusItem?.button, event.window == button.window
        else { return event }
        self.togglePanel()
        return nil
      })
    {
      monitors.append(monitor)
    }
    // Esc закрывает окно и из поля ввода: там NSTextView понимает Esc как «дополнить».
    if let monitor = NSEvent.addLocalMonitorForEvents(
      matching: .keyDown,
      handler: { [weak self] event in
        guard let self, event.keyCode == 53, let panel = self.panel, panel.isKeyWindow,
          event.window == panel
        else { return event }
        self.close()
        return nil
      })
    {
      monitors.append(monitor)
    }
  }

  /// Клик в другом приложении или по чужому значку строки меню закрывает окно.
  private func startOutsideClickMonitor() {
    guard outsideClickMonitor == nil else { return }
    outsideClickMonitor = NSEvent.addGlobalMonitorForEvents(
      matching: [.leftMouseDown, .rightMouseDown]
    ) { [weak self] _ in
      MainActor.assumeIsolated { self?.close() }
    }
  }

  private func stopOutsideClickMonitor() {
    if let outsideClickMonitor { NSEvent.removeMonitor(outsideClickMonitor) }
    outsideClickMonitor = nil
  }
}

/// Панель как меню: без рамки и заголовка, не главное окно, нет в Mission Control и в Cmd-`,
/// не активирует приложение, но принимает ввод с клавиатуры (поле ссылки, Enter).
final class MenuPanel: NSPanel {
  static let cornerRadius: CGFloat = 14
  var onCancel: (() -> Void)?
  private let hosting: NSView

  init(content: some View) {
    let hosting = NSHostingView(rootView: content)
    // Размер окна ставит MenuBarController, а не NSHostingView.
    hosting.sizingOptions = []
    self.hosting = hosting
    super.init(
      contentRect: CGRect(x: 0, y: 0, width: 380, height: 300),
      styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
    isFloatingPanel = true
    level = .statusBar
    hidesOnDeactivate = false
    isReleasedWhenClosed = false
    isMovable = false
    animationBehavior = .none
    collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary, .transient, .ignoresCycle]
    isOpaque = false
    backgroundColor = .clear
    hasShadow = true
    contentView = Self.background(around: hosting)
  }

  /// Подложка как у окна MenuBarExtra: стекло на macOS 26 и новее, иначе материал всплывающего окна.
  private static func background(around hosting: NSView) -> NSView {
    if #available(macOS 26.0, *) {
      let glass = NSGlassEffectView()
      glass.cornerRadius = cornerRadius
      glass.contentView = hosting
      return glass
    }
    let effect = NSVisualEffectView()
    effect.material = .popover
    effect.blendingMode = .behindWindow
    effect.state = .active
    effect.wantsLayer = true
    effect.layer?.cornerRadius = cornerRadius
    effect.layer?.masksToBounds = true
    hosting.frame = effect.bounds
    hosting.autoresizingMask = [.width, .height]
    effect.addSubview(hosting)
    return effect
  }

  /// Размер содержимого до первого сообщения SwiftUI: идеальный размер вида.
  var fittingContentSize: CGSize { hosting.fittingSize }

  override var canBecomeKey: Bool { true }
  override var canBecomeMain: Bool { false }

  override func cancelOperation(_ sender: Any?) { onCancel?() }
}

extension Notification.Name {
  /// Не документировано, но так делают меню и FluidMenuBarExtra: строка меню в полноэкранном
  /// режиме не уезжает, пока окно открыто.
  fileprivate static let beginMenuTracking = Notification.Name(
    "com.apple.HIToolbox.beginMenuTrackingNotification")
  fileprivate static let endMenuTracking = Notification.Name(
    "com.apple.HIToolbox.endMenuTrackingNotification")
}
