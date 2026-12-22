import SidetabCore

enum Transport: String {
    case usb
    case wifi
}

enum Rep: String {
    case native = "n"
    case scaled = "s"
}

struct PolicyDecision {
    let rep: Rep
    let rung: Int?
    let reason: String
}

enum PolicyConstants {
    /// `REST_GAP` in core/motion_policy.blood.
    static let restGap: Int64 = 250_000
}

/// The dynamic hybrid motion policy. The logic is core/motion_policy.blood; this owns its state.
final class MotionPolicy {
    /// Indexed by the reason codes in core/motion_policy.blood. Zero means the call trapped.
    private static let reasons = [
        "", "fits", "near", "dwell", "onset", "down", "up", "hold", "motionEnded",
        "probe", "probeFailed", "probeOk", "probeEnd",
    ]

    private let state: UnsafeMutablePointer<sidetab_motion_policy_Policy>

    /// Only the 16 largest rungs are used.
    init(fps: Int, transport: Transport, hasNative: Bool, nativeTiles: Int, nativeUntiledMp: Double, rungMps: [Double]) {
        state = .allocate(capacity: 1)
        state.initialize(to: sidetab_motion_policy_Policy())
        let rungs = rungMps.prefix(16)
        checked(rungs.withUnsafeBufferPointer {
            sidetab_policy_init(state, UInt32(fps), transport == .wifi, hasNative, UInt32(nativeTiles), nativeUntiledMp, $0.baseAddress, $0.count)
        })
    }

    deinit {
        state.deallocate()
    }

    /// A trap in the core returns zero instead of stopping the process, so stop it here.
    private func checked(_ ok: Bool) {
        guard ok else { fatalError("motion policy: \(String(cString: blood_last_trap_msg()))") }
    }

    static func areaClass(_ a: Double) -> Int {
        Int(sidetab_policy_area_class(a))
    }

    func decide(now: Int64, p: Int, a: Double, unknown: Bool) -> PolicyDecision {
        let decision = sidetab_policy_decide(state, now, UInt32(p), a, unknown)
        checked(decision.reason != 0)
        let native = decision.rung < 0
        return PolicyDecision(rep: native ? .native : .scaled, rung: native ? nil : Int(decision.rung), reason: Self.reasons[Int(decision.reason)])
    }

    /// Whether the next decision starts from native (native now, or a rest gap will return
    /// it there). Read-only; for callers that refine inputs only at an onset.
    func startsNative(now: Int64) -> Bool {
        sidetab_policy_starts_native(state, now)
    }

    /// Flight-recorder view of the predictions behind a decision; reads state, changes nothing.
    /// `[tab, enc, lat, stage]` in µs for native at `p` tiles and for every rung, at class `cls`.
    func explainJSON(p: Int, cls: Int, unknown: Bool) -> String {
        func costs(scaled: Bool, _ unit: UInt32) -> String {
            var out = sidetab_motion_policy_Prediction()
            checked(sidetab_policy_predict(state, scaled, unit, UInt32(cls), &out))
            return "[\(out.tablet),\(out.encode),\(out.latency),\(out.stage)]"
        }
        let policy = state.pointee
        let native = policy.has_native ? costs(scaled: false, unknown ? policy.native_tiles : UInt32(p)) : "null"
        let rungs = (0..<policy.rung_count).map { costs(scaled: true, $0) }.joined(separator: ",")
        let wire = Int64((policy.wire_base + 0.5).rounded(.down))
        return "\"pN\":\(native),\"pS\":[\(rungs)],\"wire\":\(wire),\"skips\":\(policy.skip_count),\"blBad\":\(policy.backlog_bad_since != .min)"
    }

    /// The fixed budgets, for the recorder's pipeline line.
    var budgetsJSON: String {
        let budgets = state.pointee.budgets
        return "\"tabMax\":\(budgets.tab_max),\"tabUp\":\(budgets.tab_up),\"encMax\":\(budgets.enc_max),\"latMax\":\(budgets.lat_max)"
    }

    func onEncoded(rep: Rep, unit: Int, encodeUs: Int64, bytes _: Int64) {
        checked(sidetab_policy_on_encoded(state, rep == .scaled, UInt32(unit), encodeUs))
    }

    /// `clean` is false for a keyframe or a frame sent after a pause of at least `restGap`:
    /// it says nothing about steady motion cost, so it doesn't feed the tables. `decodeUs`
    /// (nil when unknown) splits the tablet time into its two pipelined stages.
    func onAck(now _: Int64, rep: Rep, unit: Int, cls: Int, tabletUs: Int64, turnaroundUs: Int64, bytes: Int64, clean: Bool = true, decodeUs: Int64? = nil) {
        checked(sidetab_policy_on_ack(state, rep == .scaled, UInt32(unit), UInt32(cls), tabletUs, turnaroundUs, bytes, clean, decodeUs ?? -1))
    }

    func onSkip(now: Int64) {
        checked(sidetab_policy_on_skip(state, now))
    }

    func onBacklog(now: Int64, bytes: Int64) {
        checked(sidetab_policy_on_backlog(state, now, bytes))
    }
}
