package com.andresmarpz.sidetab

import android.media.MediaCodec
import android.media.MediaFormat
import android.os.Build
import android.os.SystemClock
import android.util.Log
import android.view.Surface
import java.nio.ByteBuffer
import java.util.Locale

/**
 * H.264 decoder feeding a Surface. The first keyframe carries SPS/PPS, which configure the
 * codec. In a tiled stream the output goes to a [TilePresenter] instead of straight to the
 * Surface, so all tiles of one picture change together.
 */
class VideoDecoder(
    private val surface: Surface,
    private val decoderName: String?,
    private val vendorKeys: Boolean,
    val tile: Int = 0,
    private val presenter: OutputPresenter? = null,
    private val logStats: Boolean = true,
    private val requestKeyframe: () -> Unit,
) : VideoPipeline {

    private val lock = Object()

    private var fps = 60
    private var width = 0
    private var height = 0
    private var codec: MediaCodec? = null
    private var outputThread: Thread? = null
    private var released = false

    private val queued = HashMap<Long, Long>()
    private var latencySamples = 0L

    @Volatile
    override var inFlight = 0
        private set

    @Volatile
    override var dropped = 0L
        private set

    @Volatile
    override var activeName: String? = null
        private set

    @Volatile
    override var averageDecodeMs = -1.0
        private set

    @Volatile
    var totalDecoded = 0L
        private set

    private var decodedCount = 0L

    override fun extraStats(): String? = null

    override fun onConfig(config: VideoConfig) {
        var reset = false
        synchronized(lock) {
            if (released) return
            val newFps = if (config.fps in 1..240) config.fps else 60
            if (config.widthPx != width || config.heightPx != height || newFps != fps) {
                fps = newFps
                width = config.widthPx
                height = config.heightPx
                stopCodecLocked()
                inFlight = 0
                reset = true
            }
        }
        if (reset) requestKeyframe()
    }

    override fun onFrame(data: ByteArray, ptsUs: Long, keyframe: Boolean) {
        val active: MediaCodec
        synchronized(lock) {
            if (released) return
            val current = codec
            if (current == null) {
                if (!keyframe) {
                    dropped++
                    return
                }
                if (width <= 0 || height <= 0) {
                    dropped++
                    return
                }
                val parameterSets = findParameterSets(data)
                if (parameterSets == null) {
                    dropped++
                    requestKeyframe()
                    return
                }
                val started = try {
                    startCodecLocked(parameterSets[0], parameterSets[1])
                } catch (t: Throwable) {
                    dropped++
                    null
                }
                if (started == null) {
                    requestKeyframe()
                    return
                }
                active = started
            } else {
                active = current
            }
        }
        queueFrame(active, data, ptsUs)
    }

    override fun takeDecodedCount(): Long {
        synchronized(lock) {
            val value = decodedCount
            decodedCount = 0
            return value
        }
    }

    override fun release() {
        synchronized(lock) {
            if (released) return
            released = true
            stopCodecLocked()
            inFlight = 0
        }
    }

    private fun queueFrame(active: MediaCodec, data: ByteArray, ptsUs: Long) {
        val index = try {
            active.dequeueInputBuffer(10_000)
        } catch (t: Throwable) {
            onCodecError(active)
            return
        }
        if (index < 0) {
            dropped++
            requestKeyframe()
            return
        }
        val buffer = try {
            active.getInputBuffer(index)
        } catch (t: Throwable) {
            null
        }
        if (buffer == null || buffer.capacity() < data.size) {
            try {
                active.queueInputBuffer(index, 0, 0, ptsUs, 0)
            } catch (_: Throwable) {
            }
            dropped++
            requestKeyframe()
            return
        }
        buffer.clear()
        buffer.put(data)
        val queuedAt = SystemClock.uptimeMillis()
        synchronized(lock) { inFlight++ }
        try {
            active.queueInputBuffer(index, 0, data.size, ptsUs, 0)
            synchronized(lock) { queued[ptsUs] = queuedAt }
        } catch (t: Throwable) {
            synchronized(lock) { if (inFlight > 0) inFlight-- }
            onCodecError(active)
        }
    }

    private fun startCodecLocked(sps: ByteArray, pps: ByteArray): MediaCodec {
        val useVendorKeys = vendorKeys || DecoderCaps.isQualcomm(decoderName)
        val attempts = ArrayList<MediaFormat>(3)
        attempts.add(codecFormat(sps, pps, hints = true, vendor = useVendorKeys))
        if (useVendorKeys) {
            attempts.add(codecFormat(sps, pps, hints = true, vendor = false))
        }
        attempts.add(codecFormat(sps, pps, hints = false, vendor = false))
        var failure: Throwable? = null
        for (format in attempts) {
            val created = try {
                createCodec()
            } catch (t: Throwable) {
                failure = t
                null
            } ?: continue
            try {
                created.configure(format, surface, null, 0)
                created.start()
                codec = created
                activeName = created.name
                startOutputThreadLocked(created)
                return created
            } catch (t: Throwable) {
                failure = t
                try {
                    created.release()
                } catch (_: Throwable) {
                }
            }
        }
        throw failure ?: IllegalStateException("no H.264 decoder")
    }

    private fun createCodec(): MediaCodec {
        val name = decoderName
        if (name != null) {
            try {
                return MediaCodec.createByCodecName(name)
            } catch (_: Throwable) {
            }
        }
        return MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
    }

    private fun codecFormat(
        sps: ByteArray,
        pps: ByteArray,
        hints: Boolean,
        vendor: Boolean,
    ): MediaFormat {
        val format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, width, height)
        format.setByteBuffer("csd-0", ByteBuffer.wrap(sps))
        format.setByteBuffer("csd-1", ByteBuffer.wrap(pps))
        if (hints) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                format.setInteger(MediaFormat.KEY_LOW_LATENCY, 1)
            }
            format.setInteger(MediaFormat.KEY_OPERATING_RATE, Short.MAX_VALUE.toInt())
        }
        if (vendor) {
            format.setInteger(VENDOR_LOW_LATENCY, 1)
            format.setInteger(VENDOR_PICTURE_ORDER, 1)
        }
        return format
    }

    private fun startOutputThreadLocked(active: MediaCodec) {
        val thread = Thread({ outputLoop(active) }, "sidetab-decode-out")
        thread.isDaemon = true
        outputThread = thread
        thread.start()
    }

    private fun outputLoop(active: MediaCodec) {
        val info = MediaCodec.BufferInfo()
        var windowStart = SystemClock.uptimeMillis()
        var windowFrames = 0
        while (true) {
            synchronized(lock) { if (codec !== active) return }
            val index = try {
                active.dequeueOutputBuffer(info, 10_000)
            } catch (t: Throwable) {
                onCodecError(active)
                return
            }
            if (index >= 0) {
                synchronized(lock) {
                    if (inFlight > 0) inFlight--
                    decodedCount++
                    totalDecoded++
                    val queuedAt = queued.remove(info.presentationTimeUs)
                    if (queuedAt != null) {
                        val sample = (SystemClock.uptimeMillis() - queuedAt).toDouble()
                        averageDecodeMs = if (latencySamples == 0L) sample
                        else averageDecodeMs * 0.9 + sample * 0.1
                        latencySamples++
                    }
                }
                try {
                    if (presenter != null) {
                        presenter.present(active, index, info.presentationTimeUs, tile)
                    } else {
                        active.releaseOutputBuffer(index, true)
                    }
                } catch (t: Throwable) {
                    onCodecError(active)
                    return
                }
                windowFrames++
                val now = SystemClock.uptimeMillis()
                if (logStats && now - windowStart >= 5000) {
                    Log.i(
                        TAG,
                        String.format(
                            Locale.US,
                            "decode %.1f fps avg %.1f ms drop %d queue %d",
                            windowFrames * 1000.0 / (now - windowStart),
                            averageDecodeMs,
                            dropped,
                            inFlight,
                        ),
                    )
                    windowStart = now
                    windowFrames = 0
                }
            }
        }
    }

    private fun onCodecError(active: MediaCodec) {
        val reset = synchronized(lock) {
            if (released || codec !== active) return
            stopCodecLocked()
            inFlight = 0
            true
        }
        if (reset) requestKeyframe()
    }

    private fun stopCodecLocked() {
        val active = codec
        val thread = outputThread
        codec = null
        outputThread = null
        presenter?.onTileReset(tile)
        queued.clear()
        latencySamples = 0
        averageDecodeMs = -1.0
        activeName = null
        if (active != null) {
            try {
                active.stop()
            } catch (_: Throwable) {
            }
            try {
                active.release()
            } catch (_: Throwable) {
            }
        }
        thread?.interrupt()
    }

    /** SPS and PPS NAL units, start code included, or null when either is missing. */
    private fun findParameterSets(data: ByteArray): Array<ByteArray>? {
        var sps: ByteArray? = null
        var pps: ByteArray? = null
        var start = -1
        var header = -1
        var i = 0
        val size = data.size
        while (i + 2 < size) {
            if (data[i].toInt() == 0 && data[i + 1].toInt() == 0 && data[i + 2].toInt() == 1) {
                if (start >= 0 && header >= 0) {
                    val type = data[header].toInt() and 0x1F
                    if (type == 7 && sps == null) sps = data.copyOfRange(start, i)
                    if (type == 8 && pps == null) pps = data.copyOfRange(start, i)
                }
                start = i
                header = i + 3
                i += 3
            } else {
                i++
            }
        }
        if (start >= 0 && header >= 0 && header < size) {
            val type = data[header].toInt() and 0x1F
            if (type == 7 && sps == null) sps = data.copyOfRange(start, size)
            if (type == 8 && pps == null) pps = data.copyOfRange(start, size)
        }
        val s = sps ?: return null
        val p = pps ?: return null
        return arrayOf(s, p)
    }

    private companion object {
        const val TAG = "Sidetab"
        const val VENDOR_LOW_LATENCY = "vendor.qti-ext-dec-low-latency.enable"
        const val VENDOR_PICTURE_ORDER = "vendor.qti-ext-dec-picture-order.enable"
    }
}
