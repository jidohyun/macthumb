// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "MacthumbMirror",
    platforms: [.macOS(.v13)],
    targets: [
        .executableTarget(
            name: "MacthumbMirror",
            path: "Sources/MacthumbMirror",
            linkerSettings: ["IOBluetooth", "CoreBluetooth", "Vision"].map { .linkedFramework($0) }
        ),
    ]
)
