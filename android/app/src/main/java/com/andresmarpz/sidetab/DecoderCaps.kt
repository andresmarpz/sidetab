package com.andresmarpz.sidetab

import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaCodecList
import android.media.MediaFormat
import android.os.Build
import android.os.SystemClock
import android.util.Log
import kotlin.math.ceil
import kotlin.math.roundToInt

/** Picks the H.264 decoder to use and the stream sizes it can sustain on this panel. */
object DecoderCaps {

    private const val TAG = "Sidetab"
    private const val MIME = MediaFormat.MIMETYPE_VIDEO_AVC
    private const val VENDOR_LOW_LATENCY = "vendor.qti-ext-dec-low-latency.enable"
    private const val VENDOR_PICTURE_ORDER = "vendor.qti-ext-dec-picture-order.enable"

    /** Grids to try when the screen size is past the decoder's limit, in this order. */
    private val GRIDS = listOf(2 to 1, 1 to 2, 2 to 2, 3 to 2, 2 to 3, 3 to 3)

    /** Macroblocks in a 1920x1080 frame, used to turn a measured 1080p rate into MB/s. */
    private const val HD_MACROBLOCKS = 8160

    private class Candidate(
        val info: MediaCodecInfo,
        val hardware: Boolean,
        val lowLatency: Boolean,
        val video: MediaCodecInfo.VideoCapabilities?,
    )

    fun probe(
        screenWidth: Int,
        screenHeight: Int,
        panelFps: Int,
        allowTiling: Boolean = true,
    ): DecoderProfile {
        val started = SystemClock.elapsedRealtime()
        val screenW = maxOf(screenWidth, screenHeight)
        val screenH = minOf(screenWidth, screenHeight)
        val candidates = ArrayList<Candidate>()
        val codecs = try {
            MediaCodecList(MediaCodecList.REGULAR_CODECS).codecInfos
        } catch (t: Throwable) {
            Log.i(TAG, "codec list failed: ${t.message}")
            emptyArray<MediaCodecInfo>()
        }
        for (info in codecs) {
            if (info.isEncoder) continue
            if (info.supportedTypes.none { it.equals(MIME, true) }) continue
            val capabilities = capabilities(info)
            val video = capabilities?.videoCapabilities
            val hardware = isHardware(info)
            val lowLatency = Build.VERSION.SDK_INT >= 30 &&
                capabilities?.isFeatureSupported(
                    MediaCodecInfo.CodecCapabilities.FEATURE_LowLatency,
                ) == true
            Log.i(
                TAG,
                "decoder ${info.name} hw=$hardware lowLatency=$lowLatency " +
                    "points=${performancePoints(video)} " +
                    "hd1080=${frameRateRange(video, 1920, 1080)}",
            )
            candidates.add(Candidate(info, hardware, lowLatency, video))
        }

        val ordered = candidates.sortedWith(
            compareByDescending<Candidate> { it.hardware && it.lowLatency }
                .thenByDescending { it.hardware },
        )
        var chosen: Candidate? = null
        var modes: List<StreamMode> = emptyList()
        for (candidate in ordered) {
            val built = modesFor(candidate.video, screenW, screenH, panelFps, allowTiling)
            if (built.isNotEmpty()) {
                chosen = candidate
                modes = built
                break
            }
        }
        if (chosen == null) chosen = ordered.firstOrNull()

        val name = chosen?.info?.name
        val vendorParameters = if (name != null) vendorParameters(name) else emptyList()
        val vendorKeys = name != null &&
            (
                isQualcomm(name) ||
                    VENDOR_LOW_LATENCY in vendorParameters ||
                    VENDOR_PICTURE_ORDER in vendorParameters
                )
        Log.i(
            TAG,
            "probe ${SystemClock.elapsedRealtime() - started} ms screen=${screenW}x$screenH " +
                "panel=$panelFps tiling=$allowTiling",
        )
        Log.i(
            TAG,
            "chosen decoder=$name hw=${chosen?.hardware} lowLatency=${chosen?.lowLatency} " +
                "vendorKeys=$vendorKeys vendorParams=$vendorParameters",
        )
        Log.i(
            TAG,
            "modes=${modes.joinToString(",") { modeLog(it) }}",
        )

        return DecoderProfile(
            name = name,
            hardware = chosen?.hardware == true,
            lowLatency = chosen?.lowLatency == true,
            vendorKeys = vendorKeys,
            modes = modes,
        )
    }

    fun isQualcomm(name: String?): Boolean =
        name != null && (name.startsWith("c2.qti") || name.startsWith("OMX.qcom"))

    private fun modeLog(mode: StreamMode): String =
        "${mode.widthPx}x${mode.heightPx}@${mode.maxFps}" +
            if (mode.tiles > 1) "x${mode.tilesX}y${mode.tilesY}" else ""

    private fun modesFor(
        video: MediaCodecInfo.VideoCapabilities?,
        screenW: Int,
        screenH: Int,
        panelFps: Int,
        allowTiling: Boolean,
    ): List<StreamMode> {
        if (video == null) return emptyList()
        val rates = listOf(120, 60, 30).filter { it <= panelFps }
        val nativeFps = fpsAt(video, screenW, screenH, rates)
        val untiled = ArrayList<StreamMode>()
        for ((width, height) in candidateSizes(video, screenW, screenH)) {
            if (width == screenW && height == screenH) continue
            val fps = fpsAt(video, width, height, rates) ?: continue
            untiled.add(StreamMode(width, height, fps))
        }
        val tiled = if (nativeFps == null && allowTiling) {
            tiledMode(video, screenW, screenH, rates)
        } else {
            null
        }
        val modes = ArrayList<StreamMode>()
        tiled?.let { modes.add(it) }
        nativeFps?.let { modes.add(StreamMode(screenW, screenH, it)) }
        modes.addAll(untiled.sortedByDescending { it.widthPx.toLong() * it.heightPx })
        return modes
    }

    /**
     * The smallest grid whose tiles are even, accepted by the decoder, and whose combined
     * macroblock rate fits what the decoder was measured to sustain.
     */
    private fun tiledMode(
        video: MediaCodecInfo.VideoCapabilities,
        screenW: Int,
        screenH: Int,
        rates: List<Int>,
    ): StreamMode? {
        val capability = measuredMacroblocksPerSecond(video)
        for ((tilesX, tilesY) in GRIDS) {
            if (screenW % tilesX != 0 || screenH % tilesY != 0) continue
            val tileW = screenW / tilesX
            val tileH = screenH / tilesY
            if (tileW % 2 != 0 || tileH % 2 != 0) continue
            val sizeSupported = try {
                video.isSizeSupported(tileW, tileH)
            } catch (t: Throwable) {
                false
            }
            if (!sizeSupported) {
                Log.i(TAG, "tile ${tilesX}x$tilesY ${tileW}x$tileH size=no")
                continue
            }
            val fps = rates.firstOrNull { rate ->
                sizeAndRateSupported(video, tileW, tileH, rate) &&
                    aggregateSupports(tilesX * tilesY, tileW, tileH, rate, capability)
            }
            Log.i(
                TAG,
                "tile ${tilesX}x$tilesY ${tileW}x$tileH size=yes fps=${fps ?: "-"} " +
                    "needMb=${tilesX * tilesY * macroblocks(tileW, tileH)}/frame " +
                    "cap=$capability MB/s",
            )
            if (fps != null) return StreamMode(screenW, screenH, fps, tilesX, tilesY)
        }
        return null
    }

    /**
     * Total macroblocks per second the decoder was measured to handle, from its achievable
     * frame rate at 1080p. Null when the device does not report it.
     */
    private fun measuredMacroblocksPerSecond(video: MediaCodecInfo.VideoCapabilities): Long? {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return null
        val range = try {
            video.getAchievableFrameRatesFor(1920, 1080)
        } catch (t: Throwable) {
            null
        } ?: return null
        val upper = range.upper ?: return null
        if (!upper.isFinite() || upper <= 0.0) return null
        return (upper * HD_MACROBLOCKS).toLong()
    }

    /**
     * All tiles run at once on separate codec instances. Keep a little headroom under the
     * measured total, and accept 60 fps when the device reports no capability.
     */
    private fun aggregateSupports(
        tiles: Int,
        tileW: Int,
        tileH: Int,
        fps: Int,
        capability: Long?,
    ): Boolean {
        if (capability == null) return fps <= 60
        val needed = tiles.toLong() * macroblocks(tileW, tileH) * fps
        return needed * 10 <= capability * 9
    }

    private fun macroblocks(width: Int, height: Int): Long =
        (ceil(width / 16.0).toLong()) * (ceil(height / 16.0).toLong())

    private fun fpsAt(
        video: MediaCodecInfo.VideoCapabilities,
        width: Int,
        height: Int,
        rates: List<Int>,
    ): Int? {
        val sizeSupported = try {
            video.isSizeSupported(width, height)
        } catch (t: Throwable) {
            false
        }
        val fps = if (!sizeSupported) null else
            rates.firstOrNull { rate -> sizeAndRateSupported(video, width, height, rate) }
        Log.i(TAG, "mode ${width}x$height size=$sizeSupported fps=${fps ?: "-"}")
        return fps
    }

    private fun candidateSizes(
        video: MediaCodecInfo.VideoCapabilities,
        screenW: Int,
        screenH: Int,
    ): List<Pair<Int, Int>> {
        val sizes = ArrayList<Pair<Int, Int>>()
        fun add(width: Int, height: Int) {
            if (width <= 0 || height <= 0) return
            if (width > screenW || height > screenH) return
            if (sizes.any { it.first == width && it.second == height }) return
            sizes.add(width to height)
        }
        add(screenW, screenH)
        val fit = nativeFit(video, screenW, screenH)
        if (fit != null) add(fit.first, fit.second)
        for (longest in intArrayOf(1920, 1600, 1280)) {
            val height = even((longest.toDouble() * screenH / screenW))
            add(longest, height)
        }
        return sizes
    }

    /**
     * Largest size at the screen's aspect ratio the decoder accepts. The reported width and
     * height ranges are often wider than the real limit, so this probes instead.
     */
    private fun nativeFit(
        video: MediaCodecInfo.VideoCapabilities,
        screenW: Int,
        screenH: Int,
    ): Pair<Int, Int>? {
        var low = 2
        var high = screenH and 1.inv()
        var best: Pair<Int, Int>? = null
        while (low <= high) {
            val height = ((low + high) / 2) and 1.inv()
            val width = even(height.toDouble() * screenW / screenH)
            val accepted = width in 1..screenW && height <= screenH && try {
                video.isSizeSupported(width, height)
            } catch (t: Throwable) {
                false
            }
            if (accepted) {
                best = width to height
                low = height + 2
            } else {
                high = height - 2
            }
        }
        return best
    }

    private fun even(value: Double): Int = (value / 2).roundToInt() * 2

    private fun sizeAndRateSupported(
        video: MediaCodecInfo.VideoCapabilities,
        width: Int,
        height: Int,
        fps: Int,
    ): Boolean {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val points = try {
                video.supportedPerformancePoints
            } catch (t: Throwable) {
                null
            }
            if (!points.isNullOrEmpty()) {
                val target = MediaCodecInfo.VideoCapabilities.PerformancePoint(width, height, fps)
                return points.any { point ->
                    try {
                        point.covers(target)
                    } catch (t: Throwable) {
                        false
                    }
                }
            }
        }
        return try {
            video.areSizeAndRateSupported(width, height, fps.toDouble())
        } catch (t: Throwable) {
            false
        }
    }

    private fun performancePoints(video: MediaCodecInfo.VideoCapabilities?): String {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q || video == null) return "n/a"
        val points = try {
            video.supportedPerformancePoints
        } catch (t: Throwable) {
            null
        } ?: return "n/a"
        if (points.isEmpty()) return "none"
        return points.joinToString(",") { it.toString() }
    }

    private fun frameRateRange(
        video: MediaCodecInfo.VideoCapabilities?,
        width: Int,
        height: Int,
    ): String {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q || video == null) return "n/a"
        val range = try {
            video.getAchievableFrameRatesFor(width, height)
        } catch (t: Throwable) {
            return "no"
        } ?: return "no"
        return "${range.lower}-${range.upper}"
    }

    private fun capabilities(info: MediaCodecInfo): MediaCodecInfo.CodecCapabilities? = try {
        info.getCapabilitiesForType(MIME)
    } catch (t: Throwable) {
        null
    }

    private fun isHardware(info: MediaCodecInfo): Boolean {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) return info.isHardwareAccelerated
        val name = info.name
        return !name.startsWith("OMX.google.") && !name.startsWith("c2.android.")
    }

    private fun vendorParameters(name: String): List<String> {
        if (Build.VERSION.SDK_INT < 31) return emptyList()
        var codec: MediaCodec? = null
        return try {
            codec = MediaCodec.createByCodecName(name)
            codec.supportedVendorParameters.toList()
        } catch (t: Throwable) {
            Log.i(TAG, "vendor params for $name failed: ${t.message}")
            emptyList()
        } finally {
            try {
                codec?.release()
            } catch (_: Throwable) {
            }
        }
    }
}
