package com.andresmarpz.sidetab

data class DeviceInfo(
    val name: String,
    val widthPx: Int,
    val heightPx: Int,
    val densityDpi: Int,
    val maxFps: Int,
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
