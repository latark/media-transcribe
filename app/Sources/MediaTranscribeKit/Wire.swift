import Foundation

/// Ошибка, которую вернула служба: `{"code","message"}`.
public nonisolated struct ServiceError: Codable, Sendable, Equatable, Error {
  public var code: String
  public var message: String

  public init(code: String, message: String) {
    self.code = code
    self.message = message
  }
}

/// Ответ на запрос клиента.
public nonisolated struct Response: Sendable, Equatable {
  public var id: Int
  public var ok: Bool
  public var result: JSONValue?
  public var error: ServiceError?
}

/// Событие службы после `subscribe`.
public nonisolated enum ServerEvent: Sendable, Equatable {
  case jobUpdated(Job)
  case queueUpdated(Queue)
  case alert(Alert)
  /// Задание убрано из списка (`forget`): его номер.
  case jobRemoved(Int)
  /// Событие, которого эта версия приложения не знает: игнорируем, но не падаем.
  case unknown(String)
}

/// Одна строка NDJSON от службы.
public nonisolated enum Incoming: Sendable, Equatable {
  case response(Response)
  case event(ServerEvent)
}

public nonisolated enum WireError: Error, Equatable {
  case notAnObject
  case unknownShape
}

private nonisolated struct RawMessage: Decodable {
  var id: Int?
  var ok: Bool?
  var result: JSONValue?
  var error: ServiceError?
  var event: String?
  var data: JSONValue?
}

/// Разбирает одну строку протокола (без перевода строки).
public nonisolated func decodeLine(_ line: Data) throws -> Incoming {
  let raw: RawMessage
  do {
    raw = try JSONDecoder().decode(RawMessage.self, from: line)
  } catch DecodingError.typeMismatch {
    throw WireError.notAnObject
  }
  if let name = raw.event {
    guard let data = raw.data else { return .event(.unknown(name)) }
    switch name {
    case "job.updated": return .event(.jobUpdated(try data.decoded(Job.self)))
    case "queue.updated": return .event(.queueUpdated(try data.decoded(Queue.self)))
    case "alert": return .event(.alert(try data.decoded(Alert.self)))
    case "job.removed":
      guard case .int(let id)? = data["id"] else { throw WireError.unknownShape }
      return .event(.jobRemoved(id))
    default: return .event(.unknown(name))
    }
  }
  if let id = raw.id, let ok = raw.ok {
    return .response(Response(id: id, ok: ok, result: raw.result, error: raw.error))
  }
  throw WireError.unknownShape
}

/// Запрос клиента одной строкой, без перевода строки в конце.
public nonisolated func encodeRequest(id: Int, op: String, args: JSONValue = .object([:])) throws
  -> Data
{
  let message = JSONValue.object(["id": .int(id), "op": .string(op), "args": args])
  let encoder = JSONEncoder()
  encoder.outputFormatting = [.withoutEscapingSlashes]
  return try encoder.encode(message)
}
