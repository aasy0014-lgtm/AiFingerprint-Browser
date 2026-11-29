// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "MacWebKitTest",
    platforms: [.macOS(.v13)],
    products: [
        .executable(name: "MacWebKitTest", targets: ["MacWebKitTest"])
    ],
    targets: [
        .executableTarget(name: "MacWebKitTest")
    ]
)
