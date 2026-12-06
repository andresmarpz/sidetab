// swift-tools-version:5.10
import PackageDescription

let package = Package(
    name: "sidetab-engine",
    platforms: [.macOS(.v14)],
    targets: [
        .target(
            name: "CGVirtualDisplayPrivate",
            path: "Sources/CGVirtualDisplayPrivate",
            linkerSettings: [.linkedFramework("CoreGraphics"), .linkedFramework("Foundation")]
        ),
        .target(
            name: "CZstd",
            path: "Sources/CZstd",
            cSettings: [.unsafeFlags(["-O3"])]
        ),
        .executableTarget(
            name: "sidetab-engine",
            dependencies: ["CGVirtualDisplayPrivate", "CZstd"],
            path: "Sources/sidetab-engine",
            linkerSettings: [
                .linkedFramework("ScreenCaptureKit"),
                .linkedFramework("VideoToolbox"),
                .linkedFramework("CoreMedia"),
                .linkedFramework("CoreVideo"),
                .linkedFramework("Network"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("AppKit"),
                .linkedFramework("ImageIO"),
                .linkedFramework("UniformTypeIdentifiers"),
                .linkedFramework("Metal"),
            ]
        ),
    ],
    swiftLanguageVersions: [.v5]
)
