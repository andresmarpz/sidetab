package com.andresmarpz.sidetab

import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaCodecList
import android.media.MediaFormat
import android.os.Build
import android.os.SystemClock
import android.util.Log
import kotlin.math.abs
import kotlin.math.roundToInt

/** Picks the H.264 decoder to use and the stream sizes it can sustain on this panel. */
object DecoderCaps {

    private const val TAG = "Sidetab"
    private const val MIME = MediaFormat.MIMETYPE_VIDEO_AVC
    private const val VENDOR_LOW_LATENCY = "vendor.qti-ext-dec-low-latency.enable"
    private const val VENDOR_PICTURE_ORDER = "vendor.qti-ext-dec-picture-order.enable"

    /** The scaled stream always runs at 60 fps, and never below 720 lines. */
    private const val HYBRID_FPS = 60
    private const val MIN_RUNG_HEIGHT = 720

    /** Grids to try when the screen size is past the decoder's limit, in this order. */
    private val GRIDS = listOf(2 to 1, 1 to 2, 2 to 2, 3 to 2, 2 to 3, 3 to 3)

    /** Pixels in a 1920x1080 frame, used to turn a measured 1080p rate into a pixel rate. */
    private const val HD_PIXELS = 1920.0 * 1080.0

    private class Candidate(
        val info: MediaCodecInfo,
        val hardware: Boolean,
        val lowLatency: Boolean,
        val instances: Int,
        val video: MediaCodecInfo.VideoCapabilities?,
        val adaptive: Boolean,
    )

    fun probe(
        screenWidth: Int,
        screenHeight: Int,
        panelFps: Int,
        allowTiling: Boolean = true,
        forcedTiles: Pair<Int, Int>? = null,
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
            val adaptive = capabilities?.isFeatureSupported(
                MediaCodecInfo.CodecCapabilities.FEATURE_AdaptivePlayback,
            ) == true
            Log.i(
                TAG,
                "decoder ${info.name} hw=$hardware lowLatency=$lowLatency " +
                    "instances=${capabilities?.maxSupportedInstances ?: -1} " +
                    "points=${performancePoints(video)} " +
                    "hd1080=${frameRateRange(video, 1920, 1080)}",
            )
            candidates.add(
                Candidate(
                    info,
                    hardware,
                    lowLatency,
                    capabilities?.maxSupportedInstances ?: 1,
                    video,
                    adaptive,
                ),
            )
        }

        val ordered = candidates.sortedWith(
            compareByDescending<Candidate> { it.hardware && it.lowLatency }
                .thenByDescending { it.hardware },
        )
        var chosen: Candidate? = null
        var modes: List<StreamMode> = emptyList()
        for (candidate in ordered) {
            val built = modesFor(candidate, screenW, screenH, panelFps, allowTiling)
            if (built.isNotEmpty()) {
                chosen = candidate
                modes = built
                break
            }
        }
        if (chosen == null) chosen = ordered.firstOrNull()

        // Test hook (`forceTiles` extra): offer every mode with that tile grid, so the tiled
        // presentation path can be exercised on a device that decodes the full frame natively.
        if (forcedTiles != null) {
            val (tilesX, tilesY) = forcedTiles
            if (tilesX in 1..8 && tilesY in 1..8) {
                modes = modes.map { mode ->
                    if (mode.widthPx % tilesX != 0 || mode.heightPx % tilesY != 0) mode
                    else StreamMode(mode.widthPx, mode.heightPx, mode.maxFps, tilesX, tilesY)
                }
            }
        }

        val name = chosen?.info?.name
        val scaled = scaledLadder(chosen, screenW, screenH)
        val adaptive = chosen?.adaptive == true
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
        Log.i(
            TAG,
            "scaled=${scaled.joinToString(",") { rungLog(it) }} adaptive=$adaptive",
        )

        return DecoderProfile(
            name = name,
            hardware = chosen?.hardware == true,
            lowLatency = chosen?.lowLatency == true,
            vendorKeys = vendorKeys,
            modes = modes,
            scaled = scaled,
            adaptive = adaptive,
        )
    }

    fun isQualcomm(name: String?): Boolean =
        name != null && (name.startsWith("c2.qti") || name.startsWith("OMX.qcom"))

    private fun modeLog(mode: StreamMode): String =
        "${mode.widthPx}x${mode.heightPx}@${mode.maxFps}" +
            if (mode.tiles > 1) "x${mode.tilesX}y${mode.tilesY}" else ""

    private fun rungLog(rung: ScaledRung): String =
        "${rung.widthPx}x${rung.heightPx}@${rung.maxFps}"

    private fun scaledLadder(
        candidate: Candidate?,
        screenW: Int,
        screenH: Int,
    ): List<ScaledRung> {
        val video = candidate?.video ?: return emptyList()
        val fit = nativeFit(video, screenW, screenH) ?: return emptyList()
        return ladderFor(screenW, screenH, fit.first, fit.second) { width, height ->
            sizeSupported(video, width, height) &&
                sizeAndRateSupported(video, width, height, HYBRID_FPS)
        }.map { ScaledRung(it.first, it.second, HYBRID_FPS) }
    }

    /**
     * Sizes at the screen's aspect ratio inside [capW] x [capH] that decode at 60 fps: the
     * largest, then the ones nearest 88% and 75% of its height. Both dimensions are 16-aligned,
     * or 8-aligned when no such size exists.
     */
    fun ladderFor(
        screenW: Int,
        screenH: Int,
        capW: Int,
        capH: Int,
        accepts: (Int, Int) -> Boolean,
    ): List<Pair<Int, Int>> {
        val top = minOf(capH, screenH - 1)
        var rungs = ladderCandidates(screenW, screenH, capW, top, 16, accepts)
        if (rungs.isEmpty()) rungs = ladderCandidates(screenW, screenH, capW, top, 8, accepts)
        if (rungs.isEmpty()) return emptyList()
        // Ascending, so a tie at the same distance from a target keeps the smaller size.
        val byHeight = rungs.sortedBy { it.second }
        val largest = byHeight.last()
        fun nearest(target: Double): Pair<Int, Int> =
            byHeight.minBy { abs(it.second - target) }
        return listOf(
            largest,
            nearest(0.88 * largest.second),
            nearest(0.75 * largest.second),
        ).distinct().take(3)
    }

    private fun ladderCandidates(
        screenW: Int,
        screenH: Int,
        capW: Int,
        top: Int,
        step: Int,
        accepts: (Int, Int) -> Boolean,
    ): List<Pair<Int, Int>> {
        val out = ArrayList<Pair<Int, Int>>()
        var height = (top / step) * step
        while (height >= MIN_RUNG_HEIGHT) {
            val width = (height.toDouble() * screenW / screenH / step).roundToInt() * step
            if (width <= capW &&
                abs(width.toDouble() * screenH - height.toDouble() * screenW) <=
                0.005 * height * screenW &&
                accepts(width, height)
            ) {
                out.add(width to height)
            }
            height -= step
        }
        return out
    }

    private fun modesFor(
        candidate: Candidate,
        screenW: Int,
        screenH: Int,
        panelFps: Int,
        allowTiling: Boolean,
    ): List<StreamMode> {
        val video = candidate.video ?: return emptyList()
        val rates = listOf(120, 60, 30).filter { it <= panelFps }
        val nativeFps = fpsAt(video, screenW, screenH, rates)
        val untiled = ArrayList<StreamMode>()
        for ((width, height) in candidateSizes(video, screenW, screenH)) {
            if (width == screenW && height == screenH) continue
            val fps = fpsAt(video, width, height, rates) ?: continue
            untiled.add(StreamMode(width, height, fps))
        }
        val tiled = if (nativeFps == null && allowTiling) {
            tiledMode(candidate, screenW, screenH, rates)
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
     * The smallest grid whose tiles are even, accepted by the decoder, fit the decoder's instance
     * limit, and whose combined pixel rate fits what the decoder was measured to sustain.
     */
    private fun tiledMode(
        candidate: Candidate,
        screenW: Int,
        screenH: Int,
        rates: List<Int>,
    ): StreamMode? {
        val video = candidate.video ?: return null
        val capability = measuredPixelRate(video)
        for ((tilesX, tilesY) in GRIDS) {
            val tiles = tilesX * tilesY
            if (screenW % tilesX != 0 || screenH % tilesY != 0) continue
            if (candidate.instances < tiles) {
                Log.i(TAG, "tile ${tilesX}x$tilesY instances=${candidate.instances} < $tiles")
                continue
            }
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
                    aggregateSupports(tiles, tileW, tileH, rate, capability)
            }
            Log.i(
                TAG,
                "tile ${tilesX}x$tilesY ${tileW}x$tileH size=yes fps=${fps ?: "-"} " +
                    "need=${pixelRate(tiles, tileW, tileH, fps ?: rates.first())} px/s " +
                    "cap=${capability?.toLong() ?: -1} px/s instances=${candidate.instances}",
            )
            if (fps != null) return StreamMode(screenW, screenH, fps, tilesX, tilesY)
        }
        return null
    }

    /**
     * Pixels per second the decoder was measured to handle, from its achievable frame rate at
     * 1080p. Null when the device does not report it.
     */
    private fun measuredPixelRate(video: MediaCodecInfo.VideoCapabilities): Double? {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return null
        val range = try {
            video.getAchievableFrameRatesFor(1920, 1080)
        } catch (t: Throwable) {
            null
        } ?: return null
        val upper = range.upper ?: return null
        if (!upper.isFinite() || upper <= 0.0) return null
        return upper * HD_PIXELS
    }

    private fun pixelRate(tiles: Int, tileW: Int, tileH: Int, fps: Int): Long =
        tiles.toLong() * tileW * tileH * fps

    /**
     * All tiles run at once on separate codec instances. The decoder's measured 1080p pixel rate
     * is the budget; no extra headroom is subtracted, or valid grids fall just under it.
     */
    private fun aggregateSupports(
        tiles: Int,
        tileW: Int,
        tileH: Int,
        fps: Int,
        capability: Double?,
    ): Boolean {
        if (capability == null) return fps <= 60
        return pixelRate(tiles, tileW, tileH, fps) <= capability
    }

    private fun fpsAt(
        video: MediaCodecInfo.VideoCapabilities,
        width: Int,
        height: Int,
        rates: List<Int>,
    ): Int? {
        val sizeSupported = sizeSupported(video, width, height)
        val fps = if (!sizeSupported) null else
            rates.firstOrNull { rate -> sizeAndRateSupported(video, width, height, rate) }
        Log.i(TAG, "mode ${width}x$height size=$sizeSupported fps=${fps ?: "-"}")
        return fps
    }

    private fun sizeSupported(
        video: MediaCodecInfo.VideoCapabilities,
        width: Int,
        height: Int,
    ): Boolean = try {
        video.isSizeSupported(width, height)
    } catch (t: Throwable) {
        false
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
