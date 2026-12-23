package com.andresmarpz.sidetab

/**
 * A stream size, and the highest of 120/60/30 fps the decoder can sustain at it. A tiled mode
 * keeps the full picture size and splits it into tilesX by tilesY independent streams.
 */
data class StreamMode(
    val widthPx: Int,
    val heightPx: Int,
    val maxFps: Int,
    val tilesX: Int = 1,
    val tilesY: Int = 1,
) {
    val tiles: Int
        get() = tilesX * tilesY
}

/** One size of the scaled stream, and the highest frame rate the decoder can sustain at it. */
data class ScaledRung(val widthPx: Int, val heightPx: Int, val maxFps: Int)

/** The hybrid stream a CONFIG carries: the native picture, the scaled rungs, or both. */
data class HybridConfig(val native: Boolean, val scaled: List<ScaledRung>)

/** The decoder chosen for this device, and the sizes it can decode. */
data class DecoderProfile(
    val name: String?,
    val hardware: Boolean,
    val lowLatency: Boolean,
    val vendorKeys: Boolean,
    val modes: List<StreamMode>,
    /** Sizes for the scaled stream of a hybrid session, largest first; empty when unsupported. */
    val scaled: List<ScaledRung> = emptyList(),
    /** The decoder supports FEATURE_AdaptivePlayback. */
    val adaptive: Boolean = false,
)

data class DeviceInfo(
    val name: String,
    val widthPx: Int,
    val heightPx: Int,
    val densityDpi: Int,
    val maxFps: Int,
    val decoder: DecoderProfile?,
)

data class VideoConfig(
    val widthPx: Int,
    val heightPx: Int,
    val fps: Int,
    val host: String,
    val tilesX: Int = 1,
    val tilesY: Int = 1,
    /** The host wants a PRESENTED_ACK for every set shown (CONFIG `"acks": true`). */
    val acks: Boolean = false,
    /** The host runs a hybrid stream, or null when it sends only the native picture. */
    val hybrid: HybridConfig? = null,
    /** The negotiated REGION codec (0 raw, 1 zstd, 2 lz4), or null when the host runs no regions. */
    val regionsCodec: Int? = null,
    /** CONFIG `regions.copy`: REGIONs may carry COPY ops and fine rects (spec 04 §3). */
    val regionsCopy: Boolean = false,
    /** The host asked for front-buffer present (CONFIG `"present":"front"`). */
    val frontBuffer: Boolean = false,
    /** CONFIG `"pacing":"ready"`: send READY when a frame is accepted, not when it is visible. */
    val pacingReady: Boolean = false,
) {
    val tiles: Int
        get() = tilesX * tilesY
}

/** A rectangle in full-picture pixels, block-aligned on the wire. */
data class PixelRect(val x: Int, val y: Int, val width: Int, val height: Int)

/** Exact pixels of one settled region, as a PNG of [width] x [height]. */
class StillRegion(
    val ptsUs: Long,
    val x: Int,
    val y: Int,
    val width: Int,
    val height: Int,
    val png: ByteArray,
)

/** Regions that the video frame or tile set with [ptsUs] replaces. */
data class DirtyUpdate(val ptsUs: Long, val rects: List<PixelRect>)

/**
 * One COPY op of a REGION (docs/specs/04-region-copy.md §4.2): the canvas pixels at
 * ([sx], [sy]) move to ([dx], [dy]), both rectangles [width] by [height] pixels.
 */
data class RegionCopy(
    val sx: Int,
    val sy: Int,
    val dx: Int,
    val dy: Int,
    val width: Int,
    val height: Int,
)

/**
 * One REGION message: exact RGB24 pixels for [rects], in order, decompressed from [chunks].
 * [chunks] holds (rawLen, compLen) pairs; the bytes start at [dataOffset] in the payload.
 * [copies] moves canvas pixels before the rects are uploaded.
 */
class RegionUpdate(
    val ptsUs: Long,
    val refresh: Boolean,
    val codec: Int,
    val rects: List<PixelRect>,
    val chunks: IntArray,
    val dataOffset: Int,
    /** Σ rawLen: 3 bytes per pixel across every rectangle. */
    val rawBytes: Int,
    val copies: List<RegionCopy> = emptyList(),
)

/** One paired computer as the host list and the switch overlay show it. */
data class HostEntry(
    val id: String,
    val name: String,
    val os: String,
    val online: Boolean,
    val transport: String,
    val active: Boolean,
    val connecting: Boolean,
    val conflict: Boolean,
)

/** A computer found by NSD, or an address the user added, that is not paired yet. */
data class AvailableEntry(
    val key: String,
    val name: String,
    val os: String,
    val detail: String,
    val pairing: Boolean,
    val pairable: Boolean = true,
    val manual: Boolean = false,
)

data class HostsState(
    val paired: List<HostEntry>,
    val available: List<AvailableEntry>,
    val activeId: String?,
)

/** The numeric-comparison prompt for a manual pairing. */
data class PairPrompt(
    val hostId: String,
    val name: String,
    val os: String,
    val code: String,
    val transport: String,
)

/** A known host id answered with a different static key. */
data class IdentityChange(val hostId: String, val name: String)

/** Per-frame presentation telemetry report sent when host telemetry is enabled. */
class PresentReport(
    val ptsUs: Long,
    val tabletPresentUs: Long,
    val tabletRecvFirstUs: Long,
    val recvSpanUs: Long,
    val inputWaitUs: Long,
    val decodeUs: Long,
    val presentHoldUs: Long,
    val tabletDropped: Long,
    val tabletIncomplete: Long,
    val flags: Int,
    val tilesPresented: Int,
    val tilesExpected: Int,
    val inFlight: Int,
)

/** The same report with PRESENTED bit 7 set when a front-buffer copy showed the frame. */
internal fun PresentReport.asFront(front: Boolean): PresentReport = if (!front) this else PresentReport(
    ptsUs = ptsUs,
    tabletPresentUs = tabletPresentUs,
    tabletRecvFirstUs = tabletRecvFirstUs,
    recvSpanUs = recvSpanUs,
    inputWaitUs = inputWaitUs,
    decodeUs = decodeUs,
    presentHoldUs = presentHoldUs,
    tabletDropped = tabletDropped,
    tabletIncomplete = tabletIncomplete,
    flags = flags or Protocol.PRESENTED_FLAG_FRONT,
    tilesPresented = tilesPresented,
    tilesExpected = tilesExpected,
    inFlight = inFlight,
)

/** Receives the decoded video pipeline's instructions. */
interface FrameSink {
    fun onConfig(config: VideoConfig)

    /** [data] holds one Annex-B access unit from [offset] to [offset]+[length]. */
    fun onFrame(
        data: ByteArray,
        offset: Int,
        length: Int,
        ptsUs: Long,
        keyframe: Boolean,
        recvUs: Long = 0L,
    )

    /** One tile of a tiled stream. A single-decoder sink shows tile 0 only. */
    fun onTile(
        data: ByteArray,
        offset: Int,
        length: Int,
        ptsUs: Long,
        keyframe: Boolean,
        tileIndex: Int,
        tileMask: Int,
        recvUs: Long = 0L,
    ) {
        if (tileIndex == 0) onFrame(data, offset, length, ptsUs, keyframe, recvUs)
    }

    /** One access unit of the scaled stream, for rung [rung] of the CONFIG hybrid ladder. */
    fun onScaledFrame(
        data: ByteArray,
        offset: Int,
        length: Int,
        ptsUs: Long,
        flags: Int,
        rung: Int,
        width: Int,
        height: Int,
        recvUs: Long = 0L,
    ) {
    }

    /** One REGION update. [payload] is a private copy the caller never reuses. */
    fun onRegion(update: RegionUpdate, payload: ByteArray, recvUs: Long = 0L) {
    }
}

/** A decoder pipeline fed by [FrameSink], plus the numbers the stats overlay shows. */
interface VideoPipeline : FrameSink {
    fun release()
    fun takeDecodedCount(): Long
    val inFlight: Int
    val dropped: Long
    val activeName: String?
    val averageDecodeMs: Double

    /** True while a decoder waits for its first keyframe and should ask for one again. */
    val needsKeyframe: Boolean

    /**
     * The KEYFRAME_REQUEST targets to retry, or null for the classic empty request that names
     * both streams. Zero when no decoder of a hybrid pipeline waits.
     */
    val keyframeTargets: Int?
        get() = null

    /** Extra overlay line, or null for a single stream. */
    fun extraStats(): String?
}

data class Stats(
    val fps: Double,
    val mbps: Double,
    val rttMs: Double,
    val connected: Boolean,
)
