import AppKit
import Foundation

struct CLIOptions {
    var workload = "drag"
    var duration: Double = 15.0
    var durationExplicit = false
    var serial = ProcessInfo.processInfo.environment["ANDROID_SERIAL"] ?? ""
    var socketPath = (NSHomeDirectory() as NSString).appendingPathComponent("Library/Application Support/Sidetab/telemetry.sock")
    var screencapDir: String? = nil
    var saveTracePath: String? = nil
    var crispnessCheck = false
    var warmupSec: Double = 0.6
    var settleSec: Double = 1.5
    var surfaceFlinger = true
}

func parseCLI() -> CLIOptions {
    var opts = CLIOptions()
    let args = CommandLine.arguments
    var i = 1
    while i < args.count {
        let a = args[i]
        func next() -> String? {
            i += 1
            return i < args.count ? args[i] : nil
        }
        switch a {
        case "--workload", "-w":
            if let v = next() { opts.workload = v }
        case "--duration", "-d":
            if let v = next(), let d = Double(v) {
                opts.duration = d
                opts.durationExplicit = true
            }
        case "--serial", "-s":
            if let v = next() { opts.serial = v }
        case "--socket":
            if let v = next() { opts.socketPath = v }
        case "--screencap-dir":
            if let v = next() { opts.screencapDir = v }
        case "--save-trace":
            if let v = next() { opts.saveTracePath = v }
        case "--no-sf":
            opts.surfaceFlinger = false
        case "--crispness":
            opts.crispnessCheck = true
        case "--warmup":
            if let v = next(), let d = Double(v) { opts.warmupSec = d }
        case "--help", "-h":
            print("""
            Usage: sidetab-bench [options]
              --workload drag|scroll|hscroll|full|cgdrag|cursor|transitions|crispness|video|fullvideo|youtube|typing|typing-spinner|onset  (default: drag)
              --duration <sec>        Workload duration in seconds (default: 15; fullvideo: 300)
              --serial <adb-serial>   Android adb serial (default: adb device)
              --socket <path>         Engine telemetry.sock path
              --screencap-dir <dir>   Save mid-motion & post-motion tablet screencaps
              --save-trace <path>     Save raw NDJSON telemetry trace
              --crispness             Run idle crispness MAE check after workload settles
              --no-sf                 Skip sampling SurfaceFlinger present fences over adb
            """)
            exit(0)
        default:
            break
        }
        i += 1
    }
    if !opts.durationExplicit && opts.workload == "fullvideo" {
        opts.duration = 300
    }
    return opts
}

@inline(__always)
func nowUptimeUs() -> UInt64 {
    DispatchTime.now().uptimeNanoseconds / 1000
}

/// One-shot result written from a background capture queue and read on the main thread.
final class AsyncResult<T> {
    private let lock = NSLock()
    private var value: T?
    private let ready = DispatchSemaphore(value: 0)

    func set(_ v: T) {
        lock.lock()
        value = v
        lock.unlock()
        ready.signal()
    }

    func wait(_ seconds: Double) -> T? {
        _ = ready.wait(timeout: .now() + seconds)
        lock.lock()
        defer { lock.unlock() }
        return value
    }
}

let opts = parseCLI()
let app = NSApplication.shared
app.setActivationPolicy(.accessory)

guard let display = findSidetabDisplay() else {
    fputs("ERROR: Sidetab display not found in NSScreen.screens\n", stderr)
    exit(1)
}
fputs("Found Sidetab display id=\(display.displayID) screencapture=-D\(display.captureIndex) frame=\(display.appKitFrame) cgBounds=\(display.cgBounds)\n", stderr)

let runner = WorkloadRunner(display: display)

signal(SIGINT, SIG_IGN)
let sigint = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
sigint.setEventHandler {
    runner.teardown()
    exit(130)
}
sigint.resume()

if opts.workload == "crispness" {
    runner.showBackdrop()
    DispatchQueue.main.asyncAfter(deadline: .now() + opts.settleSec) {
        let outDir = opts.screencapDir ?? "/tmp/sidetab-crispness"
        do {
            let res = try ScreenCheck.measureCrispness(
                displayIndex1Based: display.captureIndex,
                serial: opts.serial,
                outDir: outDir,
                tag: "crispness"
            )
            print(String(format: "Crispness (%dx%d): MAE=%.4f%% diffPx=%.2f%% diffPx>4=%.2f%% maxChannelDiff=%d badBlocks>16=%d/%d",
                         res.macWidth, res.macHeight, res.maePercent, res.diffPixelPercent, res.diffPixelOver4Percent, res.maxChannelDiff, res.badBlocks, res.countedBlocks))
            print("Saved: \(res.macPath) and \(res.tabPath)")
            runner.teardown()
            exit(0)
        } catch {
            fputs("ERROR crispness: \(error.localizedDescription)\n", stderr)
            runner.teardown()
            exit(1)
        }
    }
    app.run()
    exit(0)
}

let telemetry = TelemetryClient(socketPath: opts.socketPath, saveRaw: opts.saveTracePath != nil)
let sfSampler = opts.surfaceFlinger ? SurfaceFlingerSampler(serial: opts.serial) : nil
let windowSampler = opts.surfaceFlinger && opts.workload == "cursor"
    ? SurfaceFlingerSampler(serial: opts.serial, pattern: SurfaceFlingerSampler.windowLayer) : nil
do {
    try telemetry.connect()
} catch {
    fputs("ERROR: \(error.localizedDescription)\n", stderr)
    exit(1)
}

// Wait briefly for initial clock-sync burst at idle before starting workload
DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
    if telemetry.syncCount() < 3 {
        telemetry.sendCommand("sync")
    }
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
        telemetry.resetWindowData()
        var windowStartUs = nowUptimeUs() + UInt64(opts.warmupSec * 1_000_000)

        let videoCheck = AsyncResult<CrispnessResult>()
        let midCap: (() -> Void)? = {
            if opts.workload == "video" {
                let dir = opts.screencapDir ?? "/tmp/sidetab-bench-video"
                return {
                    DispatchQueue.global(qos: .utility).async {
                        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
                        let layout = VideoLayout.make(for: display.appKitFrame)
                        do {
                            let res = try ScreenCheck.measureMaskedCrispness(
                                displayIndex1Based: display.captureIndex,
                                serial: opts.serial,
                                outDir: dir,
                                tag: "video_mid",
                                displaySize: display.appKitFrame.size,
                                excludeRects: [layout.panelRect, layout.chatRect]
                            )
                            videoCheck.set(res)
                        } catch {
                            fputs("WARN video mid-run MAE failed: \(error.localizedDescription)\n", stderr)
                        }
                    }
                }
            }
            return opts.screencapDir.map { dir in
                {
                    DispatchQueue.global(qos: .utility).async {
                        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
                        let path = (dir as NSString).appendingPathComponent("\(opts.workload)_mid.png")
                        try? ScreenCheck.captureTablet(serial: opts.serial, to: path)
                    }
                }
            }
        }()

        sfSampler?.start()
        windowSampler?.start()
        runner.startWorkload(
            opts.workload,
            durationSec: opts.duration,
            onMotionStart: {
                windowStartUs = nowUptimeUs() + UInt64(opts.warmupSec * 1_000_000)
            },
            onScreencapMid: midCap
        ) { activeSec in
            let windowEndUs = nowUptimeUs()
            sfSampler?.stop()
            windowSampler?.stop()
            // Wait 400ms for in-flight PRESENTED acks to return, then run a final idle sync
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                telemetry.sendCommand("sync")
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) {
                    let measuredMotionSec = max(0.1, activeSec - opts.warmupSec)
                    let summary = telemetry.summarize(
                        windowStartUs: windowStartUs,
                        windowEndUs: windowEndUs,
                        motionSeconds: measuredMotionSec,
                        sfRows: sfSampler?.snapshot().rows ?? [],
                        onsetOnsetsUs: runner.onsetOnsetsUs,
                        onsetStopsUs: runner.onsetStopsUs,
                        inputEventsUs: runner.inputEventsUs
                    )
                    if let sfSampler { fputs("SurfaceFlinger rows sampled: \(sfSampler.snapshot().rows.count)\n", stderr) }
                    if let windowSampler { fputs("SurfaceFlinger window rows sampled: \(windowSampler.snapshot().rows.count)\n", stderr) }
                    print(summary.formatReport(workload: opts.workload, durationSec: measuredMotionSec))
                    if opts.workload == "cursor" {
                        print(telemetry.cursorReport(
                            eventsUs: runner.cursorEventsUs.filter { $0 >= windowStartUs },
                            videoSF: sfSampler?.snapshot().rows ?? [],
                            windowSF: windowSampler?.snapshot().rows ?? []
                        ))
                    }
                    if opts.workload == "video" {
                        if let res = videoCheck.wait(3.0) {
                            print(String(format: "Static-region MAE (mid-run, %dx%d): %.4f%% over static area | diffPx=%.2f%% diffPx>4=%.2f%% maxChannelDiff=%d badBlocks>16=%d/%d | mask=animated panel + chat column",
                                         res.macWidth, res.macHeight, res.maePercent, res.diffPixelPercent, res.diffPixelOver4Percent, res.maxChannelDiff, res.badBlocks, res.countedBlocks))
                            print("Screencaps: \(res.macPath) and \(res.tabPath)")
                        } else {
                            print("Static-region MAE (mid-run): screencap failed")
                        }
                    }

                    if let tracePath = opts.saveTracePath {
                        try? telemetry.writeRawTrace(to: tracePath)
                        print("Trace saved: \(tracePath)")
                    }

                    if let dir = opts.screencapDir {
                        let postPath = (dir as NSString).appendingPathComponent("\(opts.workload)_post.png")
                        try? ScreenCheck.captureTablet(serial: opts.serial, to: postPath)
                        print("Screencaps saved in: \(dir)")
                    }

                    if opts.crispnessCheck {
                        // Wait for stills to settle while backdrop+window are still visible
                        DispatchQueue.main.asyncAfter(deadline: .now() + opts.settleSec) {
                            let dir = opts.screencapDir ?? "/tmp/sidetab-crispness"
                            do {
                                let res = try ScreenCheck.measureCrispness(
                                    displayIndex1Based: display.captureIndex,
                                    serial: opts.serial,
                                    outDir: dir,
                                    tag: "\(opts.workload)_idle"
                                )
                                print(String(format: "Post-motion idle crispness (%dx%d): MAE=%.4f%% diffPx=%.2f%% diffPx>4=%.2f%% maxChannelDiff=%d badBlocks>16=%d/%d",
                                             res.macWidth, res.macHeight, res.maePercent, res.diffPixelPercent, res.diffPixelOver4Percent, res.maxChannelDiff, res.badBlocks, res.countedBlocks))
                            } catch {
                                fputs("WARN crispness failed: \(error.localizedDescription)\n", stderr)
                            }
                            telemetry.closeConnection()
                            runner.teardown()
                            exit(0)
                        }
                    } else {
                        telemetry.closeConnection()
                        runner.teardown()
                        exit(0)
                    }
                }
            }
        }
    }
}

app.run()
