// swift-tools-version: 5.10
import PackageDescription

let package = Package(
    name: "sidetab-bench",
    platforms: [.macOS(.v14)],
    targets: [
        .executableTarget(
            name: "sidetab-bench",
            path: "Sources/sidetab-bench",
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("CoreGraphics"),
                .linkedFramework("ImageIO"),
                .linkedFramework("QuartzCore"),
                .linkedFramework("WebKit"),
            ]
        ),
    ]
)
