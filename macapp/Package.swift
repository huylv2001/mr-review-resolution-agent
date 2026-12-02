// swift-tools-version:6.0
import PackageDescription

let package = Package(
    name: "MrAgentBar",
    platforms: [.macOS(.v14)],
    products: [.executable(name: "MrAgentBar", targets: ["MrAgentBar"])],
    targets: [
        .target(name: "MrAgentKit", swiftSettings: [.swiftLanguageMode(.v5)]),
        .executableTarget(name: "MrAgentBar", dependencies: ["MrAgentKit"], swiftSettings: [.swiftLanguageMode(.v5)]),
        .testTarget(name: "MrAgentKitTests", dependencies: ["MrAgentKit"],
                    resources: [.copy("Fixtures")], swiftSettings: [.swiftLanguageMode(.v5)]),
    ]
)
