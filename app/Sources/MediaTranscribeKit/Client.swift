import Foundation
import Network
import OSLog

/// Пауза перед повторным подключением: растёт вдвое до потолка.
public nonisolated struct Backoff: Sendable, Equatable {
  public var initial: Double
  public var maximum: Double

  public init(initial: Double = 0.5, maximum: Double = 30) {
    self.initial = initial
    self.maximum = maximum
  }

  /// `attempt` считается с нуля: первая неудача — `initial`.
  public func delay(attempt: Int) -> Double {
    min(maximum, initial * pow(2, Double(min(max(attempt, 0), 30))))
  }
}

/// Версия протокола, которую говорит приложение (`hello.v`). Служба принимает клиентов от своей `min_v` до своей `v`.
public nonisolated let appProtocolVersion = 1

/// Текст экрана «Версии не совпадают», когда приложение старее самой старой версии, которую принимает служба.
public nonisolated func appTooOldMessage(minVersion: Int) -> String {
  "Приложение говорит на протоколе v\(appProtocolVersion), а служба принимает от v\(minVersion): обновите приложение"
}

public nonisolated enum ClientError: Error, Equatable {
  case notConnected
  case disconnected
  case timeout
  case noSocket
  case connectionFailed(String)
}

public nonisolated enum ClientEvent: Sendable, Equatable {
  /// Соединение есть, `hello` принят; `caps` — возможности службы (у старой службы пусто).
  case connected(serverVersion: String, caps: [String] = [])
  /// Соединения нет (служба не запущена или оборвалась); клиент сам переподключится.
  case disconnected
  /// Служба закрыла соединение с `VERSION`: версии протокола несовместимы.
  case versionMismatch(String)
  case server(ServerEvent)
}

/// Одно соединение по unix-сокету. Строки NDJSON режем сами: Network.framework потока не делит.
final class Connection {
  private let nw: NWConnection
  private var buffer = Data()
  private var readyContinuation: CheckedContinuation<Void, any Error>?
  private var closeWaiters: [CheckedContinuation<Void, Never>] = []
  private(set) var isClosed = false
  var onLine: ((Data) -> Void)?

  /// Строка без перевода строки не может быть длиннее: защита от мусора вместо протокола.
  static let maxLine = 16 * 1024 * 1024

  init(path: String) {
    nw = NWConnection(to: .unix(path: path), using: .tcp)
  }

  func connect() async throws {
    try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, any Error>) in
      readyContinuation = cont
      nw.stateUpdateHandler = { [weak self] state in
        MainActor.assumeIsolated { self?.handle(state) }
      }
      nw.start(queue: .main)
    }
  }

  private func handle(_ state: NWConnection.State) {
    switch state {
    case .ready:
      readyContinuation?.resume()
      readyContinuation = nil
      receive()
    case .waiting(let error), .failed(let error):
      // Без сокета NWConnection не падает, а «ждёт путь»: для нас это отказ.
      fail(ClientError.connectionFailed(String(describing: error)))
    case .cancelled:
      fail(ClientError.disconnected)
    default:
      break
    }
  }

  private func fail(_ error: ClientError) {
    if let cont = readyContinuation {
      readyContinuation = nil
      cont.resume(throwing: error)
    }
    close()
  }

  private func receive() {
    nw.receive(minimumIncompleteLength: 1, maximumLength: 65536) {
      [weak self] data, _, isComplete, error in
      MainActor.assumeIsolated {
        guard let self, !self.isClosed else { return }
        if let data { self.append(data) }
        if error != nil || isComplete {
          self.close()
        } else {
          self.receive()
        }
      }
    }
  }

  private func append(_ data: Data) {
    buffer.append(data)
    while let index = buffer.firstIndex(of: 0x0A) {
      let line = Data(buffer[buffer.startIndex..<index])
      buffer.removeSubrange(buffer.startIndex...index)
      if !line.isEmpty { onLine?(line) }
      if isClosed { return }
    }
    if buffer.count > Self.maxLine { close() }
  }

  func send(_ line: Data) {
    guard !isClosed else { return }
    nw.send(
      content: line + Data([0x0A]),
      completion: .contentProcessed { [weak self] error in
        if error != nil { MainActor.assumeIsolated { self?.close() } }
      })
  }

  func close() {
    guard !isClosed else { return }
    isClosed = true
    nw.stateUpdateHandler = nil
    nw.cancel()
    if let cont = readyContinuation {
      readyContinuation = nil
      cont.resume(throwing: ClientError.disconnected)
    }
    let waiters = closeWaiters
    closeWaiters = []
    for w in waiters { w.resume() }
  }

  func waitClosed() async {
    if isClosed { return }
    await withCheckedContinuation { closeWaiters.append($0) }
  }
}

/// Клиент службы: одно постоянное соединение, запрос-ответ по `id`, события, переподключение.
public final class ServiceClient {
  /// События клиента и службы по порядку прихода.
  public let events: AsyncStream<ClientEvent>
  private let continuation: AsyncStream<ClientEvent>.Continuation
  private let socketPath: String
  private let clientName: String
  private let backoff: Backoff
  private let requestTimeout: Duration
  private let versionRetry: Duration
  private let versionRetryLimit: Int
  private static let log = Logger(
    subsystem: "com.latark.media-transcribe.bar", category: "client")

  private var runTask: Task<Void, Never>?
  private var connection: Connection?
  private var handshaken = false
  private var nextID = 1
  private var attempt = 0
  /// Последнее соединение закрыто из-за несовпадения версий.
  private var versionMismatched = false
  /// Сколько раз подряд соединение закрылось из-за версий; после предела ждём `reconnectNow()`.
  private var versionStrikes = 0
  private var sleepTask: Task<Void, Never>?
  private var pending: [Int: CheckedContinuation<Response, any Error>] = [:]
  private var timeouts: [Int: Task<Void, Never>] = [:]

  public init(
    socketPath: String, clientName: String = "bar", backoff: Backoff = Backoff(),
    requestTimeout: Duration = .seconds(10), versionRetry: Duration = .seconds(30),
    versionRetryLimit: Int = 5
  ) {
    self.socketPath = socketPath
    self.clientName = clientName
    self.backoff = backoff
    self.requestTimeout = requestTimeout
    self.versionRetry = versionRetry
    self.versionRetryLimit = versionRetryLimit
    (events, continuation) = AsyncStream.makeStream()
  }

  public var isConnected: Bool { handshaken }

  public func start() {
    guard runTask == nil else { return }
    runTask = Task { await self.loop() }
  }

  public func stop() {
    runTask?.cancel()
    runTask = nil
    connection?.close()
    continuation.finish()
  }

  /// Прервать паузу перед следующей попыткой и начать отсчёт заново: окно открыли, Mac проснулся.
  public func reconnectNow() {
    attempt = 0
    versionStrikes = 0
    sleepTask?.cancel()
  }

  private func loop() async {
    while !Task.isCancelled {
      versionMismatched = false
      await runOnce()
      if Task.isCancelled { break }
      let delay: Duration
      if versionMismatched {
        // Экран «Версии не совпадают» не затираем «службы нет»; ждём редко: пока не обновят, толку нет.
        // После нескольких попыток подряд не стучимся вовсе: окно открыли или Mac проснулся — `reconnectNow()`.
        versionStrikes += 1
        delay = versionStrikes >= versionRetryLimit ? .seconds(Int32.max) : versionRetry
      } else {
        versionStrikes = 0
        continuation.yield(.disconnected)
        delay = .seconds(backoff.delay(attempt: attempt))
        attempt += 1
      }
      let sleep = Task { _ = try? await Task.sleep(for: delay) }
      sleepTask = sleep
      await sleep.value
      sleepTask = nil
    }
  }

  /// Одно соединение от подключения до обрыва.
  private func runOnce() async {
    guard FileManager.default.fileExists(atPath: socketPath) else { return }
    let conn = Connection(path: socketPath)
    connection = conn
    defer {
      handshaken = false
      connection = nil
      conn.close()
      failAllPending(ClientError.disconnected)
    }
    do { try await conn.connect() } catch { return }
    conn.onLine = { [weak self] line in self?.handle(line: line) }
    let hello = Task {
      do {
        let result = try await self.rawRequest(
          conn, "hello", ["v": .int(appProtocolVersion), "client": .string(self.clientName)])
        let hello: Hello = (try? result?.decoded()) ?? Hello()
        // Приложение старее самой старой версии, которую принимает служба: она закроет соединение сама,
        // но объясняем заранее и не считаем соединение рабочим.
        if appProtocolVersion < hello.minV {
          self.versionMismatched = true
          self.continuation.yield(.versionMismatch(appTooOldMessage(minVersion: hello.minV)))
          conn.close()
          return
        }
        self.handshaken = true
        self.attempt = 0
        self.continuation.yield(.connected(serverVersion: hello.server, caps: hello.caps))
      } catch let error as ServiceError {
        if error.code == "VERSION" {
          self.versionMismatched = true
          self.continuation.yield(.versionMismatch(error.message))
        }
        conn.close()
      } catch {
        conn.close()
      }
    }
    await conn.waitClosed()
    hello.cancel()
  }

  private func handle(line: Data) {
    let incoming: Incoming
    do {
      incoming = try decodeLine(line)
    } catch {
      // Строку пропускаем, но не молча: ответ на неё не придёт и запрос кончится таймаутом.
      Self.log.error(
        "не удалось разобрать строку службы (\(line.count) байт): \(String(describing: error), privacy: .public)"
      )
      return
    }
    switch incoming {
    case .event(let event):
      continuation.yield(.server(event))
    case .response(let response):
      timeouts.removeValue(forKey: response.id)?.cancel()
      pending.removeValue(forKey: response.id)?.resume(returning: response)
    }
  }

  private func failAllPending(_ error: ClientError) {
    let all = pending
    pending = [:]
    for t in timeouts.values { t.cancel() }
    timeouts = [:]
    for cont in all.values { cont.resume(throwing: error) }
  }

  private func rawRequest(
    _ conn: Connection, _ op: String, _ args: JSONValue, timeout: Duration? = nil
  ) async throws -> JSONValue? {
    let id = nextID
    nextID += 1
    let data = try encodeRequest(id: id, op: op, args: args)
    let response = try await withCheckedThrowingContinuation {
      (cont: CheckedContinuation<Response, any Error>) in
      pending[id] = cont
      timeouts[id] = Task { [limit = timeout ?? requestTimeout] in
        try? await Task.sleep(for: limit)
        if Task.isCancelled { return }
        self.timeouts[id] = nil
        self.pending.removeValue(forKey: id)?.resume(throwing: ClientError.timeout)
      }
      conn.send(data)
    }
    if response.ok { return response.result }
    throw response.error ?? ServiceError(code: "INTERNAL", message: "ответ без описания ошибки")
  }

  /// Запрос службе. Бросает `ServiceError` (ответ `ok:false`), `ClientError` (нет связи, таймаут).
  @discardableResult
  public func request(
    _ op: String, _ args: JSONValue = .object([:]), timeout: Duration? = nil
  ) async throws -> JSONValue {
    guard handshaken, let conn = connection else { throw ClientError.notConnected }
    return try await rawRequest(conn, op, args, timeout: timeout) ?? .object([:])
  }
}

extension JSONValue {
  nonisolated fileprivate var objectValue: [String: JSONValue] {
    if case .object(let o) = self { return o }
    return [:]
  }
}

extension JSONValue: ExpressibleByDictionaryLiteral {
  public nonisolated init(dictionaryLiteral elements: (String, JSONValue)...) {
    self = .object(Dictionary(uniqueKeysWithValues: elements))
  }
}
