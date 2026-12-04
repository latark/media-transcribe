// swift-tools-version: 6.2
import PackageDescription

// Приложение строки меню. Режим Swift 6; по умолчанию всё в главном акторе,
// чистые типы и функции помечены `nonisolated`.
let isolation: [SwiftSetting] = [.defaultIsolation(MainActor.self)]

let package = Package(
    name: "MediaTranscribeBar",
    platforms: [.macOS(.v15)],
    products: [
        .executable(name: "MediaTranscribeBar", targets: ["MediaTranscribeBar"])
    ],
    targets: [
        .target(name: "MediaTranscribeKit", swiftSettings: isolation),
        .executableTarget(
            name: "MediaTranscribeBar",
            dependencies: ["MediaTranscribeKit"],
            swiftSettings: isolation),
        .testTarget(
            name: "MediaTranscribeKitTests",
            dependencies: ["MediaTranscribeKit"],
            swiftSettings: isolation),
    ])
