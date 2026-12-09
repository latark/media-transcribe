import AppKit
import MediaTranscribeKit
import SwiftUI

/// Держит верх окна MenuBarExtra у строки меню при любой смене высоты содержимого.
/// Окно меню меняет размер от нижнего края (начало координат NSWindow внизу), и без этого
/// после сворачивания «Ещё» между строкой меню и окном оставалась пустая полоса.
/// Ставится фоном в корень содержимого: `.background(WindowTopPin())`.
struct WindowTopPin: NSViewRepresentable {
  func makeNSView(context: Context) -> PinView { PinView() }
  func updateNSView(_ view: PinView, context: Context) {}

  final class PinView: NSView {
    private var anchor = WindowAnchor()
    /// Высота, при которой взят якорь: перемещение вместе с ресайзом якорем не считаем.
    private var anchoredHeight: CGFloat?
    private var tokens: [NSObjectProtocol] = []

    override func viewDidMoveToWindow() {
      super.viewDidMoveToWindow()
      stopObserving()
      guard let window else { return }
      func watch(
        _ name: Notification.Name, _ handler: @escaping @MainActor (PinView, NSWindow) -> Void
      ) {
        tokens.append(
          NotificationCenter.default.addObserver(forName: name, object: window, queue: .main) {
            [weak self] note in
            guard let self, let window = note.object as? NSWindow else { return }
            MainActor.assumeIsolated { handler(self, window) }
          })
      }
      // Показ и перемещение без смены размера задают якорь; скрытие его сбрасывает.
      watch(NSWindow.didBecomeKeyNotification) { pin, window in pin.capture(window) }
      watch(NSWindow.didMoveNotification) { pin, window in
        if window.frame.height == pin.anchoredHeight || pin.anchoredHeight == nil {
          pin.capture(window)
        }
      }
      watch(NSWindow.didResignKeyNotification) { pin, _ in pin.release() }
      watch(NSWindow.willCloseNotification) { pin, _ in pin.release() }
      // Смена размера: возвращаем верх. setFrameTopLeftPoint шлёт didMove, а не didResize — цикла нет.
      watch(NSWindow.didResizeNotification) { pin, window in
        guard let point = pin.anchor.correction(for: window.frame) else { return }
        pin.anchoredHeight = window.frame.height
        window.setFrameTopLeftPoint(point)
      }
      if window.isVisible { capture(window) }
    }

    private func capture(_ window: NSWindow) {
      anchor.capture(frame: window.frame)
      anchoredHeight = window.frame.height
    }

    private func release() {
      anchor.reset()
      anchoredHeight = nil
    }

    private func stopObserving() {
      tokens.forEach(NotificationCenter.default.removeObserver)
      tokens = []
    }

    isolated deinit { stopObserving() }
  }
}
