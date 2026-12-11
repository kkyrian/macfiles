// swift-tools-version: 5.10
import PackageDescription

let package = Package(
    name: "macfiles-eventkit",
    platforms: [.macOS(.v14)],
    targets: [
        .target(name: "EventKitValues"),
        .executableTarget(
            name: "macfiles-eventkit",
            dependencies: ["EventKitValues"],
            linkerSettings: [.unsafeFlags([
                "-Xlinker", "-sectcreate", "-Xlinker", "__TEXT", "-Xlinker", "__info_plist",
                "-Xlinker", Context.packageDirectory + "/Info.plist",
            ])]
        ),
        .testTarget(name: "EventKitValuesTests", dependencies: ["EventKitValues"]),
    ]
)
