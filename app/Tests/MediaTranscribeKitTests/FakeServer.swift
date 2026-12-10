import Darwin
import Foundation

@testable import MediaTranscribeKit

/// Поддельная служба на настоящем unix-сокете во временной папке. Работает в своих потоках,
/// поэтому вне главного актора. Всё содержимое — синтетика.
nonisolated final class FakeServer: @unchecked Sendable {
  struct Request: Sendable {
    var id: Int
    var op: String
    var args: JSONValue
  }

  let path: String
  private let dir: String
  private let lock = NSLock()
  private var listenFD: Int32 = -1
  private var clients: [Int32] = []
  private var requests: [Request] = []
  private var handler: @Sendable (Request) -> [String]

  /// `handler` возвращает строки, которые надо отправить в ответ (ответ и, при желании, события).
  init(handler: @escaping @Sendable (Request) -> [String] = FakeServer.defaultHandler) {
    self.handler = handler
    // Путь сокета в macOS не длиннее ~104 байт, поэтому папка короткая.
    dir = NSTemporaryDirectory() + "mt" + String(UInt32.random(in: 0...999_999))
    try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
    path = dir + "/mt.sock"
  }

  /// Начинает слушать. Можно вызвать позже, чтобы проверить подключение к ещё не запущенной службе.
  func start() {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(path.utf8CString)
    precondition(
      bytes.count <= MemoryLayout.size(ofValue: addr.sun_path), "путь сокета слишком длинный")
    withUnsafeMutableBytes(of: &addr.sun_path) { raw in
      for (i, b) in bytes.enumerated() { raw[i] = UInt8(bitPattern: b) }
    }
    let size = socklen_t(MemoryLayout<sockaddr_un>.size)
    let bound = withUnsafePointer(to: &addr) {
      $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, size) }
    }
    precondition(bound == 0 && listen(fd, 8) == 0, "не удалось поднять поддельный сервер")
    lock.withLock { listenFD = fd }
    Thread.detachNewThread { [self] in acceptLoop(fd) }
  }

  private func acceptLoop(_ fd: Int32) {
    while true {
      let client = accept(fd, nil, nil)
      if client < 0 { return }
      lock.withLock { clients.append(client) }
      Thread.detachNewThread { [self] in serve(client) }
    }
  }

  private func serve(_ fd: Int32) {
    var buffer = Data()
    var chunk = [UInt8](repeating: 0, count: 4096)
    while true {
      let n = read(fd, &chunk, chunk.count)
      if n <= 0 { return }
      buffer.append(contentsOf: chunk[0..<n])
      while let i = buffer.firstIndex(of: 0x0A) {
        let line = Data(buffer[buffer.startIndex..<i])
        buffer.removeSubrange(buffer.startIndex...i)
        guard let json = try? JSONDecoder().decode(JSONValue.self, from: line),
          case .int(let id)? = json["id"], let op = json["op"]?.stringValue
        else { continue }
        let request = Request(id: id, op: op, args: json["args"] ?? .null)
        let current = lock.withLock {
          requests.append(request)
          return handler
        }
        for reply in current(request) { write(fd, reply) }
      }
    }
  }

  private func write(_ fd: Int32, _ line: String) {
    let data = Array((line + "\n").utf8)
    var sent = 0
    while sent < data.count {
      let n = data[sent...].withUnsafeBytes { Darwin.write(fd, $0.baseAddress, $0.count) }
      if n <= 0 { return }
      sent += n
    }
  }

  var receivedRequests: [Request] { lock.withLock { requests } }
  var connectionCount: Int { lock.withLock { clients.count } }

  /// Событие всем подключённым клиентам.
  func push(_ line: String) {
    let all = lock.withLock { clients }
    for fd in all { write(fd, line) }
  }

  /// Обрыв: закрывает все соединения, слушающий сокет остаётся.
  func dropConnections() {
    let all = lock.withLock {
      let c = clients
      clients = []
      return c
    }
    for fd in all {
      shutdown(fd, SHUT_RDWR)
      close(fd)
    }
  }

  func stop() {
    dropConnections()
    let fd = lock.withLock { listenFD }
    if fd >= 0 {
      shutdown(fd, SHUT_RDWR)
      close(fd)
    }
    try? FileManager.default.removeItem(atPath: dir)
  }

  // MARK: Ответы по умолчанию

  static func ok(_ id: Int, _ result: String = "{}") -> String {
    #"{"id":\#(id),"ok":true,"result":\#(result)}"#
  }

  static func fail(_ id: Int, code: String, message: String) -> String {
    #"{"id":\#(id),"ok":false,"error":{"code":"\#(code)","message":"\#(message)"}}"#
  }

  /// Все возможности службы из `docs/reference/protocol.md` (`hello.caps`).
  static let allCaps = #"["check","decide","again","keep_media","lang","space_cached","show"]"#

  /// Как `defaultHandler`, но `hello` называет `caps` (JSON-массив) и `min_v`.
  static func handler(caps: String, minV: Int = 1) -> @Sendable (Request) -> [String] {
    { r in
      r.op == "hello"
        ? [ok(r.id, #"{"v":1,"min_v":\#(minV),"server":"0.2.0-test","caps":\#(caps)}"#)]
        : defaultHandler(r)
    }
  }

  @Sendable static func defaultHandler(_ r: Request) -> [String] {
    switch r.op {
    case "hello": [ok(r.id, #"{"v":1,"server":"0.1.0-test"}"#)]
    case "add": [ok(r.id, #"{"job":\#(Fixtures.job(id: 7, state: "queued")),"existing":false}"#)]
    case "status":
      [
        ok(
          r.id,
          #"{"queue":\#(Fixtures.queue()),"jobs":[\#(Fixtures.job(id: 1, state: "transcribing"))]}"#
        )
      ]
    case "krisp_space":
      [
        ok(
          r.id,
          #"{"used_bytes":1000,"limit_bytes":10000,"meetings":3,"checked":"2026-12-09T10:00:00+00:00"}"#
        )
      ]
    default: [ok(r.id)]
    }
  }
}

nonisolated enum Fixtures {
  static func job(
    id: Int, state: String, title: String = "Тестовая лекция", progress: String = "null",
    label: String = "Krisp расшифровывает"
  ) -> String {
    """
    {"id":\(id),"key":"youtube:abc\(id)","title":"\(title)","url":"https://example.com/v\(id)",\
    "state":"\(state)","step_progress":\(progress),"step_label":"\(label)","frames":"slides",\
    "attempt":0,"error":null,"created":"2026-12-04T10:00:00Z","updated":"2026-12-04T10:05:00.123Z",\
    "out_dir":null}
    """
  }

  static func queue(
    paused: Bool = false, reasons: String = "[]", running: Int = 1, queued: Int = 0,
    krispOK: Bool = true, krispSkipped: Bool = false
  ) -> String {
    """
    {"paused":\(paused),"pause_reasons":\(reasons),"running":\(running),"queued":\(queued),\
    "krisp":{"ok":\(krispOK),"last_probe":"2026-12-04T09:00:00Z"\(krispSkipped ? #","skipped":"нет""# : "")},"youtube":{"logged_in":null}}
    """
  }
}
