import Foundation

/// The virtual display rate for a session and the capture governor that keeps a 120 Hz display
/// from overloading the tablet (`docs/specs/03-virtual-display-120hz.md` §3-4). Pure: tests run
/// these against `docs/test-vectors/regions-v1.json`.
struct RateGovernorConfig {
    var slowHz = 60
    /// Quiet time after the last motion frame before the session returns to the display rate.
    var exitUs: Int64 = 250_000
    /// Slow-mode spacing = 1e6/slowHz - marginUs: the slack absorbs capture jitter so a 60 Hz
    /// stream is not turned into a 50 Hz one by deferring every other frame.
    var marginUs: Int64 = 2_000
    /// One display interval at the display rate (1e6 / displayHz).
    var captureIntervalUs: Int64 = 8_333
    /// A change this large is motion: 7% of the canvas's blocks (66 of 950 on the TCL).
    var motionBlocks: Int

    init(motionBlocks: Int, captureIntervalUs: Int64 = 8_333) {
        self.motionBlocks = motionBlocks
        self.captureIntervalUs = captureIntervalUs
    }
}

enum RateMode: String {
    case fast
    case slow
}

enum Admit: Equatable {
    case process
    case deferUntil(Int64)
}

final class RateGovernor {
    let config: RateGovernorConfig
    private(set) var mode: RateMode = .fast
    private var lastProcessedUs: Int64?
    private var lastMotionUs: Int64 = 0

    init(config: RateGovernorConfig) {
        self.config = config
    }

    /// `SIDETAB_DISPLAY_HZ` and `SIDETAB_CAPTURE_FPS` override the result for experiments.
    static func displayHz(
        highRefresh: Bool,
        regionsActive: Bool,
        helloMaxFps: Int,
        settingsFps: Int,
        refused: Bool,
        streamFps: Int
    ) -> Int {
        guard highRefresh, regionsActive, helloMaxFps >= 120, settingsFps >= 60, !refused else {
            return streamFps
        }
        return 120
    }

    /// The video pacer for the region path on a 120 Hz display: at most one H.264 frame per 0.75
    /// stream intervals (12.5 ms at 60 fps). It is a guard behind the governor, so it must stay
    /// below the slow-mode spacing (14.67 ms): a stricter pacer would refuse frames the governor
    /// admitted, and capture jitter would turn 60 fps video into a stutter.
    static func shouldSubmitVideo(nowUs: Int64, lastUs: Int64, streamFps: Int) -> Bool {
        guard streamFps > 0 else { return true }
        return (nowUs - lastUs) * Int64(streamFps) * 4 >= 3_000_000
    }

    /// A hot set smaller than this is not motion: typing in one 64 px block, a caret, a spinner
    /// (spec 06 R2). Same boundary as the planner's `stickyMin`. A window drag is ~200+ blocks.
    static let hotMotionMin = 16

    /// Spec 03 §4 motion for one processed capture, from block counts.
    static func isMotion(
        hotNew: Int,
        sticky: Int,
        video: Int,
        changed: Int,
        copied: Bool,
        motionBlocks: Int
    ) -> (motion: Bool, why: String) {
        if hotNew >= hotMotionMin { return (true, "hot") }
        if sticky > 0 || video > 0 { return (true, "video") }
        // Spec 04: a frame that carries COPY rects is motion too.
        if copied { return (true, "copy") }
        if changed >= motionBlocks { return (true, "area") }
        return (false, "quiet")
    }

    private var spacingUs: Int64 {
        Int64(1_000_000 / max(1, config.slowHz)) - config.marginUs
    }

    /// Called for every capture with its display time and arrival time. In slow mode a capture
    /// that comes too soon is deferred past the next capture's arrival, so a steady stream drops
    /// it and admits the next one: deferral is a trailing-frame guard, not a delay. Only the last
    /// capture before the screen goes quiet is processed late.
    func admit(frameUs: Int64, nowUs: Int64) -> Admit {
        guard mode == .slow else { return .process }
        guard let last = lastProcessedUs, frameUs - last < spacingUs else { return .process }
        return .deferUntil(max(last + spacingUs, nowUs + config.captureIntervalUs + config.marginUs))
    }

    /// Called after a capture was processed (including ones with no change).
    /// Returns the new mode when it changed.
    func didProcess(frameUs: Int64, motion: Bool) -> RateMode? {
        lastProcessedUs = frameUs
        if motion {
            lastMotionUs = frameUs
            if mode == .fast {
                mode = .slow
                return .slow
            }
            return nil
        }
        if mode == .slow, frameUs - lastMotionUs >= config.exitUs {
            mode = .fast
            return .fast
        }
        return nil
    }

    func reset() {
        mode = .fast
        lastProcessedUs = nil
        lastMotionUs = 0
    }
}
