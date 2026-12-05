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

/** The decoder chosen for this device, and the sizes it can decode. */
data class DecoderProfile(
    val name: String?,
    val hardware: Boolean,
    val lowLatency: Boolean,
    val vendorKeys: Boolean,
    val modes: List<StreamMode>,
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

/** Receives the decoded video pipeline's instructions. */
interface FrameSink {
    fun onConfig(config: VideoConfig)
    fun onFrame(data: ByteArray, ptsUs: Long, keyframe: Boolean)

    /** One tile of a tiled stream. A single-decoder sink shows tile 0 only. */
    fun onTile(data: ByteArray, ptsUs: Long, keyframe: Boolean, tileIndex: Int, tileMask: Int) {
        if (tileIndex == 0) onFrame(data, ptsUs, keyframe)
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

    /** Extra overlay line, or null for a single stream. */
    fun extraStats(): String?
}

data class Stats(
    val fps: Double,
    val mbps: Double,
    val rttMs: Double,
    val connected: Boolean,
)
