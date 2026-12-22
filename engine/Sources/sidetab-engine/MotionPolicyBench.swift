import Foundation

/// Times `MotionPolicy` on generated sessions and hashes everything it returns, so two builds can
/// be compared for speed and for identical behaviour.
enum MotionPolicyBench {
    private struct Random {
        var state: UInt64

        mutating func next() -> UInt64 {
            state &+= 0x9E37_79B9_7F4A_7C15
            var z = state
            z = (z ^ (z >> 30)) &* 0xBF58_476D_1CE4_E5B9
            z = (z ^ (z >> 27)) &* 0x94D0_49BB_1331_11EB
            return z ^ (z >> 31)
        }

        mutating func below(_ bound: Int) -> Int { Int(next() % UInt64(bound)) }
        mutating func unit() -> Double { Double(next() >> 11) / 9_007_199_254_740_992 }
        mutating func chance(_ p: Double) -> Bool { unit() < p }
    }

    private struct Digest {
        var value: UInt64 = 0xCBF2_9CE4_8422_2325

        mutating func add(_ text: String) {
            for byte in text.utf8 { value = (value ^ UInt64(byte)) &* 0x100_0000_01B3 }
        }
    }

    private struct Frame {
        let now: Int64
        let p: Int
        let a: Double
        let unknown: Bool
        let backlog: Int64
        let skip: Bool
        let encodeUs: Int64
        let tabletUs: Int64
        let decodeUs: Int64?
        let wireUs: Int64
        let bytes: Int64
        let clean: Bool
    }

    private struct Scenario {
        let fps: Int
        let transport: Transport
        let hasNative: Bool
        let tiles: Int
        let rungs: [Double]
        let frames: [Frame]

        func makePolicy() -> MotionPolicy {
            MotionPolicy(
                fps: fps, transport: transport, hasNative: hasNative, nativeTiles: tiles,
                nativeTileMp: 3.84 / Double(tiles), nativeUntiledMp: tiles == 1 ? 3.84 : 0, rungMps: rungs
            )
        }
    }

    static func run(sessions: Int) -> Int32 {
        let scenarios = (0..<sessions).map(scenario)
        let frameCount = scenarios.reduce(0) { $0 + $1.frames.count }

        var digest = Digest()
        var reasons: [String: Int] = [:]
        for scenario in scenarios {
            let policy = scenario.makePolicy()
            digest.add(policy.budgetsJSON)
            for frame in scenario.frames {
                digest.add("\(policy.startsNative(now: frame.now))")
                let decision = step(policy, frame)
                reasons[decision.reason, default: 0] += 1
                let cls = frame.unknown ? 3 : MotionPolicy.areaClass(frame.a)
                digest.add("\(decision.rep.rawValue)\(decision.rung ?? -1)\(decision.reason)")
                digest.add(policy.explainJSON(p: frame.p, cls: cls, unknown: frame.unknown))
            }
        }

        var perFrame: [Double] = []
        for _ in 0..<15 {
            let policies = scenarios.map { $0.makePolicy() }
            var native = 0
            let start = DispatchTime.now().uptimeNanoseconds
            for (scenario, policy) in zip(scenarios, policies) {
                for frame in scenario.frames where step(policy, frame).rep == .native { native += 1 }
            }
            let elapsed = DispatchTime.now().uptimeNanoseconds - start
            precondition(native <= frameCount)
            perFrame.append(Double(elapsed) / Double(frameCount))
        }
        perFrame.sort()
        let reached = reasons.sorted { $0.key < $1.key }.map { "\($0.key)=\($0.value)" }.joined(separator: " ")
        print("POLICY BENCH \(sessions) sessions, \(frameCount) frames")
        print("  decisions: \(reached)")
        print(String(format: "  digest: %016llx", digest.value))
        print(String(format: "  ns/frame: min %.1f, median %.1f, max %.1f", perFrame[0], perFrame[7], perFrame[14]))
        return 0
    }

    /// The calls one captured frame makes in a session.
    private static func step(_ policy: MotionPolicy, _ frame: Frame) -> PolicyDecision {
        policy.onBacklog(now: frame.now, bytes: frame.backlog)
        let decision = policy.decide(now: frame.now, p: frame.p, a: frame.a, unknown: frame.unknown)
        if frame.skip {
            policy.onSkip(now: frame.now)
            return decision
        }
        let unit = decision.rung ?? frame.p
        policy.onEncoded(rep: decision.rep, unit: unit, encodeUs: frame.encodeUs, bytes: frame.bytes)
        policy.onAck(
            now: frame.now, rep: decision.rep, unit: unit,
            cls: frame.unknown ? 3 : MotionPolicy.areaClass(frame.a),
            tabletUs: frame.tabletUs, turnaroundUs: frame.tabletUs + frame.wireUs,
            bytes: frame.bytes, clean: frame.clean, decodeUs: frame.decodeUs
        )
        return decision
    }

    private static func scenario(_ seed: Int) -> Scenario {
        var random = Random(state: UInt64(seed))
        let fps = [30, 60, 120][random.below(3)]
        let tiles = [1, 2, 4, 8][random.below(4)]
        let ladder = [1.775616, 1.3824, 0.96, 0.6144]
        let rungs = Array(ladder.prefix(1 + random.below(ladder.count)))
        let period = Int64(1_000_000 / fps)
        // How slow this tablet, encoder and link are, so every branch gets reached.
        let tabletBase = 2_000 + random.unit() * 30_000
        let encodeBase = 1_000 + random.unit() * 16_000
        let wireBase = 500 + random.unit() * 20_000

        var frames: [Frame] = []
        var now: Int64 = 0
        while frames.count < 3_000 {
            // A phase of similar motion: a rest, light edits, or a heavy drag.
            let heavy = random.chance(0.6)
            let load = 0.3 + random.unit() * 1.4
            let congested = random.chance(0.15)
            if random.chance(0.4) { now += Int64(random.below(600_000)) }
            for _ in 0..<(30 + random.below(600)) {
                let a = heavy ? 0.4 + random.unit() * 0.6 : random.unit() * 0.55
                let tabletUs = Int64(tabletBase * load * (0.7 + random.unit() * 0.6))
                frames.append(Frame(
                    now: now,
                    p: 1 + random.below(tiles),
                    a: a,
                    unknown: random.chance(0.03),
                    backlog: congested && random.chance(0.9) ? 400_000 : Int64(random.below(200_000)),
                    skip: random.chance(congested ? 0.05 : 0.003),
                    encodeUs: Int64(encodeBase * load * (0.7 + random.unit() * 0.6)),
                    tabletUs: tabletUs,
                    decodeUs: random.chance(0.9) ? Int64(Double(tabletUs) * random.unit()) : nil,
                    wireUs: Int64(wireBase * random.unit() * 2),
                    bytes: Int64(random.below(120_000)),
                    clean: random.chance(0.95)
                ))
                now += period + Int64(random.below(2_000)) - 1_000
            }
        }
        return Scenario(fps: fps, transport: random.chance(0.5) ? .usb : .wifi, hasNative: random.chance(0.8), tiles: tiles, rungs: rungs, frames: frames)
    }
}
