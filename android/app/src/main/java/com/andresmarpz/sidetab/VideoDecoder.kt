package com.andresmarpz.sidetab

import android.media.MediaCodec
import android.media.MediaFormat
import android.os.Build
import android.view.Surface
import java.nio.ByteBuffer

/**
 * H.264 decoder feeding a Surface. The first keyframe carries SPS/PPS, which configure the
 * codec; every output buffer is rendered as soon as it is dequeued.
 */
class VideoDecoder(
    private val surface: Surface,
    private val requestKeyframe: () -> Unit,
) : FrameSink {

    private val lock = Object()

    private var fps = 60
    private var width = 0
    private var height = 0
    private var codec: MediaCodec? = null
    private var outputThread: Thread? = null
    private var released = false

    @Volatile
    var inFlight = 0
        private set

    @Volatile
    var dropped = 0L
        private set

    private var decodedCount = 0L

    override fun onConfig(config: VideoConfig) {
        var reset = false
        synchronized(lock) {
            if (released) return
            fps = if (config.fps in 1..240) config.fps else 60
            if (config.widthPx != width || config.heightPx != height) {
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

    fun takeDecodedCount(): Long {
        synchronized(lock) {
            val value = decodedCount
            decodedCount = 0
            return value
        }
    }

    fun release() {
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
        synchronized(lock) { inFlight++ }
        try {
            active.queueInputBuffer(index, 0, data.size, ptsUs, 0)
        } catch (t: Throwable) {
            synchronized(lock) { if (inFlight > 0) inFlight-- }
            onCodecError(active)
        }
    }

    private fun startCodecLocked(sps: ByteArray, pps: ByteArray): MediaCodec {
        val created = MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
        try {
            created.configure(codecFormat(sps, pps, withHints = true), surface, null, 0)
        } catch (t: Throwable) {
            created.reset()
            created.configure(codecFormat(sps, pps, withHints = false), surface, null, 0)
        }
        created.start()
        codec = created
        startOutputThreadLocked(created)
        return created
    }

    private fun codecFormat(sps: ByteArray, pps: ByteArray, withHints: Boolean): MediaFormat {
        val format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, width, height)
        format.setByteBuffer("csd-0", ByteBuffer.wrap(sps))
        format.setByteBuffer("csd-1", ByteBuffer.wrap(pps))
        if (withHints) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                format.setInteger(MediaFormat.KEY_LOW_LATENCY, 1)
            }
            format.setInteger(MediaFormat.KEY_PRIORITY, 0)
            format.setInteger(MediaFormat.KEY_OPERATING_RATE, fps)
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
        while (true) {
            synchronized(lock) { if (codec !== active) return }
            val index = try {
                active.dequeueOutputBuffer(info, 10_000)
            } catch (t: Throwable) {
                onCodecError(active)
                return
            }
            if (index >= 0) {
                try {
                    active.releaseOutputBuffer(index, true)
                } catch (t: Throwable) {
                    onCodecError(active)
                    return
                }
                synchronized(lock) {
                    if (inFlight > 0) inFlight--
                    decodedCount++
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
}
