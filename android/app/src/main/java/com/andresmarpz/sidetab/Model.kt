package com.andresmarpz.sidetab

/** A stream size, and the highest of 120/60/30 fps the decoder can sustain at it. */
data class StreamMode(
    val widthPx: Int,
    val heightPx: Int,
    val maxFps: Int,
)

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
)

/** Receives the decoded video pipeline's instructions. */
interface FrameSink {
    fun onConfig(config: VideoConfig)
    fun onFrame(data: ByteArray, ptsUs: Long, keyframe: Boolean)
}

data class Stats(
    val fps: Double,
    val mbps: Double,
    val rttMs: Double,
    val connected: Boolean,
)
