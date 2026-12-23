package com.andresmarpz.sidetab

import android.media.MediaCodec
import android.media.MediaFormat
import android.os.Build
import android.os.Process
import android.os.SystemClock
import android.util.Log
import android.view.Surface
import java.nio.ByteBuffer
import java.util.Locale

internal enum class SizeAction { SAME, ADAPTIVE_SWITCH, DROP_REQUEST_KEY, RECONFIGURE }

/** What a frame of [newWidth] x [newHeight] needs from a decoder last coded at the current size. */
internal fun sizeAction(
    curWidth: Int,
    curHeight: Int,
    newWidth: Int,
    newHeight: Int,
    keyframe: Boolean,
    adaptiveMaxWidth: Int,
    adaptiveMaxHeight: Int,
    adaptiveOk: Boolean,
): SizeAction = when {
    newWidth == curWidth && newHeight == curHeight -> SizeAction.SAME
    curWidth <= 0 || curHeight <= 0 -> SizeAction.RECONFIGURE
    adaptiveOk && adaptiveMaxWidth > 0 &&
        newWidth <= adaptiveMaxWidth && newHeight <= adaptiveMaxHeight ->
        if (keyframe) SizeAction.ADAPTIVE_SWITCH else SizeAction.DROP_REQUEST_KEY
    else -> SizeAction.RECONFIGURE
}

/**
 * H.264 decoder feeding a Surface. The first keyframe carries SPS/PPS, which configure the
 * codec. In a tiled stream the output goes to a [TilePresenter] instead of straight to the
 * Surface, so all tiles of one picture change together.
 *
 * The decoder owns one codec at a time. Its output thread is the only reader of decoded data;
 * the frame thread is the only writer of input. Teardown detaches the codec under the lock,
 * joins the output thread, then stops and releases it, so no MediaCodec call races the release.
 */
class VideoDecoder(
    private val surface: Surface,
    private val decoderName: String?,
    private val vendorKeys: Boolean,
    val tile: Int = 0,
    private val presenter: OutputPresenter? = null,
    private val logStats: Boolean = true,
    private val onStartFailure: (() -> Unit)? = null,
    private val requestKeyframe: () -> Unit,
    private val onPresented: (Long) -> Unit = {},
    private val onPresentedReport: ((PresentReport) -> Unit)? = null,
    private val onReady: ((Long) -> Unit)? = null,
    private val adaptiveMaxWidth: Int = 0,
    private val adaptiveMaxHeight: Int = 0,
) : VideoPipeline {

    private class Teardown(val codec: MediaCodec, val thread: Thread?)

    private class Attempt(val format: MediaFormat, val rate: Int, val adaptive: Boolean)

    private class FrameMeta(
        val queuedAtMs: Long,
        val queuedAtUs: Long,
        val recvUs: Long,
        val inputWaitUs: Long,
        val keyframe: Boolean,
        val prime: Boolean,
    )

    private val lock = Any()

    private var fps = 60
    private var width = 0
    private var height = 0
    private var codec: MediaCodec? = null
    private var outputThread: Thread? = null
    private var released = false
    private var awaitingKeyframe = false
    private var maxInputSize = 0

    /** False once a codec rejects the adaptive keys, or when no adaptive max was given. */
    @Volatile
    private var adaptiveOk = adaptiveMaxWidth > 0

    @Volatile
    private var codecGeneration = 0L

    private val queued = HashMap<Long, FrameMeta>()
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

    override val needsKeyframe: Boolean
        get() = synchronized(lock) { !released && awaitingKeyframe && width > 0 && height > 0 }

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
                awaitingKeyframe = true
                reset = true
            }
        }
        if (reset) {
            val handle = detach()
            if (handle != null) scheduleRelease(handle)
            requestKeyframe()
        }
    }

    override fun onFrame(
        data: ByteArray,
        offset: Int,
        length: Int,
        ptsUs: Long,
        keyframe: Boolean,
        recvUs: Long,
    ) = submit(data, offset, length, ptsUs, keyframe, prime = false, recvUs)

    /**
     * A frame that carries its own coded size, as the scaled stream does. A new size inside the
     * adaptive maximum switches the running codec in place when it arrives as a keyframe.
     */
    fun onSizedFrame(
        data: ByteArray,
        offset: Int,
        length: Int,
        ptsUs: Long,
        keyframe: Boolean,
        prime: Boolean,
        recvUs: Long,
        width: Int,
        height: Int,
    ) {
        val action = synchronized(lock) {
            sizeAction(
                curWidth = this.width,
                curHeight = this.height,
                newWidth = width,
                newHeight = height,
                keyframe = keyframe,
                adaptiveMaxWidth = adaptiveMaxWidth,
                adaptiveMaxHeight = adaptiveMaxHeight,
                adaptiveOk = adaptiveOk,
            )
        }
        when (action) {
            SizeAction.SAME -> Unit
            SizeAction.DROP_REQUEST_KEY -> {
                dropped++
                requestKeyframe()
                return
            }
            SizeAction.ADAPTIVE_SWITCH -> synchronized(lock) {
                if (released) return
                this.width = width
                this.height = height
            }
            SizeAction.RECONFIGURE -> {
                synchronized(lock) {
                    if (released) return
                    this.width = width
                    this.height = height
                    awaitingKeyframe = true
                }
                val handle = detach()
                if (handle != null) scheduleRelease(handle)
                if (!keyframe) requestKeyframe()
            }
        }
        submit(data, offset, length, ptsUs, keyframe, prime, recvUs)
    }

    private fun submit(
        data: ByteArray,
        offset: Int,
        length: Int,
        ptsUs: Long,
        keyframe: Boolean,
        prime: Boolean,
        recvUs: Long,
    ) {
        // After a lost frame, later P-frames reference a picture this decoder never saw and
        // smear across the screen. Skip them until the requested keyframe arrives.
        if (!keyframe && synchronized(lock) { codec != null && awaitingKeyframe }) {
            dropped++
            return
        }
        if (!ensureCodec(data, offset, length, keyframe)) return
        when (tryQueue(data, offset, length, ptsUs, keyframe, prime, recvUs)) {
            QueueResult.OK -> if (keyframe) synchronized(lock) { awaitingKeyframe = false }
            QueueResult.OVERFLOW -> {
                if (!hasParameterSets(data, offset, length)) {
                    synchronized(lock) { awaitingKeyframe = true }
                    dropped++
                    requestKeyframe()
                    return
                }
                Log.w(TAG, "input buffer too small for $length bytes, growing")
                if (!growInputBuffer(length) || !ensureCodec(data, offset, length, keyframe = true)) {
                    dropped++
                    requestKeyframe()
                    return
                }
                if (tryQueue(data, offset, length, ptsUs, keyframe, prime, recvUs) != QueueResult.OK) {
                    dropped++
                    requestKeyframe()
                }
            }
            else -> Unit
        }
    }

    fun markDroppedAndRequestKeyframe() {
        synchronized(lock) {
            if (released) return
            awaitingKeyframe = true
        }
        dropped++
        requestKeyframe()
    }

    override fun takeDecodedCount(): Long {
        synchronized(lock) {
            val value = decodedCount
            decodedCount = 0
            return value
        }
    }

    override fun release() {
        val handle = synchronized(lock) {
            if (released) return
            released = true
            detach()
        }
        if (handle != null) scheduleRelease(handle)
    }

    private enum class QueueResult { OK, FULL, OVERFLOW, ERROR }

    private fun ensureCodec(data: ByteArray, offset: Int, length: Int, keyframe: Boolean): Boolean {
        var failedToStart = false
        synchronized(lock) {
            if (released) return false
            if (codec != null) return true
            if (!keyframe || width <= 0 || height <= 0) {
                dropped++
                return false
            }
            val parameterSets = findParameterSets(data, offset, length)
            if (parameterSets == null) {
                dropped++
                failedToStart = true
            } else {
                try {
                    startCodecLocked(parameterSets[0], parameterSets[1])
                    return true
                } catch (t: Throwable) {
                    dropped++
                    failedToStart = true
                    Log.w(TAG, "codec start failed for tile $tile: ${t.message}")
                }
            }
        }
        if (failedToStart) onStartFailure?.invoke()
        requestKeyframe()
        return false
    }

    private fun tryQueue(
        data: ByteArray,
        offset: Int,
        length: Int,
        ptsUs: Long,
        keyframe: Boolean,
        prime: Boolean,
        recvUs: Long,
    ): QueueResult {
        val active = synchronized(lock) { if (released) null else codec } ?: return QueueResult.ERROR
        // Wait for a free input buffer instead of dropping: blocking the reader pushes back on
        // the socket, and the Mac then skips frames before encoding them, which is harmless.
        // Dropping an encoded frame here breaks every frame after it until the next keyframe.
        // The lock is not held while waiting, so the output thread keeps freeing buffers.
        val waitStartUs = System.nanoTime() / 1000L
        val deadline = SystemClock.uptimeMillis() + INPUT_WAIT_MS
        var index: Int
        while (true) {
            index = try {
                active.dequeueInputBuffer(INPUT_TIMEOUT_US)
            } catch (t: Throwable) {
                onCodecError(active)
                return QueueResult.ERROR
            }
            if (index >= 0) break
            val gone = synchronized(lock) { released || codec !== active }
            if (gone) return QueueResult.ERROR
            if (SystemClock.uptimeMillis() >= deadline) {
                synchronized(lock) { awaitingKeyframe = true }
                dropped++
                requestKeyframe()
                return QueueResult.FULL
            }
        }
        val inputWaitUs = (System.nanoTime() / 1000L - waitStartUs).coerceAtLeast(0L)
        var broken: MediaCodec? = null
        var result = QueueResult.ERROR
        synchronized(lock) {
            if (released || codec !== active) {
                try {
                    active.queueInputBuffer(index, 0, 0, ptsUs, 0)
                } catch (_: Throwable) {
                }
                return QueueResult.ERROR
            }
            val buffer = try {
                active.getInputBuffer(index)
            } catch (t: Throwable) {
                broken = active
                null
            }
            if (broken != null) {
                result = QueueResult.ERROR
            } else if (buffer == null) {
                try {
                    active.queueInputBuffer(index, 0, 0, ptsUs, 0)
                } catch (_: Throwable) {
                }
                result = QueueResult.ERROR
            } else if (buffer.capacity() < length) {
                try {
                    active.queueInputBuffer(index, 0, 0, ptsUs, 0)
                } catch (_: Throwable) {
                }
                result = QueueResult.OVERFLOW
            } else {
                buffer.clear()
                buffer.put(data, offset, length)
                val now = SystemClock.uptimeMillis()
                val nowUs = System.nanoTime() / 1000L
                queued[ptsUs] = FrameMeta(now, nowUs, recvUs, inputWaitUs, keyframe, prime)
                // A frame the decoder discards never produces output; forget it after a while
                // so the queue depth stays truthful.
                queued.values.removeIf { now - it.queuedAtMs > STALE_QUEUED_MS }
                inFlight = queued.size
                try {
                    active.queueInputBuffer(index, 0, length, ptsUs, 0)
                    result = QueueResult.OK
                } catch (t: Throwable) {
                    queued.remove(ptsUs)
                    inFlight = queued.size
                    broken = active
                }
            }
        }
        val brokenCodec = broken
        if (brokenCodec != null) onCodecError(brokenCodec)
        return result
    }

    private fun startCodecLocked(sps: ByteArray, pps: ByteArray): MediaCodec {
        val useVendorKeys = vendorKeys || DecoderCaps.isQualcomm(decoderName)
        val size = inputSizeLocked()
        val maxRate = Short.MAX_VALUE.toInt()
        val fastRate = maxOf(fps * 4, 240)
        val attempts = ArrayList<Attempt>(8)
        if (adaptiveOk) {
            // Some codecs reject the maximum operating rate but take the adaptive keys.
            for (rate in intArrayOf(maxRate, fps)) {
                attempts.add(
                    Attempt(
                        codecFormat(
                            sps,
                            pps,
                            hints = true,
                            vendor = useVendorKeys,
                            maxInputSize = size,
                            operatingRate = rate,
                            adaptive = true,
                        ),
                        rate,
                        adaptive = true,
                    ),
                )
            }
        }
        val lastAdaptive = attempts.lastOrNull { it.adaptive }
        attempts.add(Attempt(codecFormat(sps, pps, hints = true, vendor = useVendorKeys, maxInputSize = size, operatingRate = maxRate), maxRate, false))
        if (presenter != null) {
            attempts.add(Attempt(codecFormat(sps, pps, hints = true, vendor = useVendorKeys, maxInputSize = size, operatingRate = fastRate), fastRate, false))
            attempts.add(Attempt(codecFormat(sps, pps, hints = true, vendor = useVendorKeys, maxInputSize = size, operatingRate = fps), fps, false))
        }
        if (useVendorKeys) {
            attempts.add(Attempt(codecFormat(sps, pps, hints = true, vendor = false, maxInputSize = size, operatingRate = maxRate), maxRate, false))
            if (presenter != null) {
                attempts.add(Attempt(codecFormat(sps, pps, hints = true, vendor = false, maxInputSize = size, operatingRate = fps), fps, false))
            }
        }
        attempts.add(Attempt(codecFormat(sps, pps, hints = false, vendor = false, maxInputSize = size, operatingRate = 0), 0, false))
        attempts.add(Attempt(codecFormat(sps, pps, hints = false, vendor = false, maxInputSize = 0, operatingRate = 0), 0, false))
        var failure: Throwable? = null
        for (attempt in attempts) {
            val created = try {
                createCodec()
            } catch (t: Throwable) {
                failure = t
                null
            } ?: continue
            try {
                created.configure(attempt.format, surface, null, 0)
                created.start()
                codec = created
                codecGeneration++
                activeName = created.name
                awaitingKeyframe = false
                maxInputSize = size
                startOutputThreadLocked(created, codecGeneration)
                Log.i(
                    TAG,
                    "codec ${created.name} ${width}x$height tile=$tile " +
                        "maxInput=$size capacity=${inputCapacity(created)} " +
                        "operatingRate=${attempt.rate}" +
                        if (attempt.adaptive) " adaptive=${adaptiveMaxWidth}x$adaptiveMaxHeight" else "",
                )
                return created
            } catch (t: Throwable) {
                failure = t
                if (attempt === lastAdaptive && adaptiveOk) {
                    adaptiveOk = false
                    Log.w(
                        TAG,
                        "tile $tile adaptive ${adaptiveMaxWidth}x$adaptiveMaxHeight rejected, " +
                            "reconfiguring on size changes: ${t.message}",
                    )
                }
                try {
                    created.release()
                } catch (_: Throwable) {
                }
            }
        }
        throw failure ?: IllegalStateException("no H.264 decoder")
    }

    private fun inputSizeLocked(): Int {
        if (maxInputSize > 0) return maxInputSize
        val w = maxOf(width, adaptiveMaxWidth)
        val h = maxOf(height, adaptiveMaxHeight)
        val frame = w.toLong() * h * 3 / 2
        return maxOf(frame, MIN_INPUT_SIZE).toInt()
    }

    /** Grows the input buffer to hold a frame that did not fit, and detaches the old codec. */
    private fun growInputBuffer(frameSize: Int): Boolean {
        val handle = detach()
        if (handle != null) releaseDetached(handle)
        synchronized(lock) {
            if (released) return false
            maxInputSize = maxOf(maxInputSize * 2, frameSize + INPUT_SLACK_BYTES)
            return true
        }
    }

    @Suppress("DEPRECATION")
    private fun inputCapacity(codec: MediaCodec): Int = try {
        codec.inputBuffers.firstOrNull()?.capacity() ?: -1
    } catch (t: Throwable) {
        -1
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
        maxInputSize: Int,
        operatingRate: Int,
        adaptive: Boolean = false,
    ): MediaFormat {
        val format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, width, height)
        format.setByteBuffer("csd-0", ByteBuffer.wrap(sps))
        format.setByteBuffer("csd-1", ByteBuffer.wrap(pps))
        if (hints) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                format.setInteger(MediaFormat.KEY_LOW_LATENCY, 1)
            }
            format.setInteger(MediaFormat.KEY_PRIORITY, 0)
            if (operatingRate > 0) {
                format.setInteger(MediaFormat.KEY_OPERATING_RATE, operatingRate)
            }
        }
        if (maxInputSize > 0) format.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, maxInputSize)
        if (adaptive) {
            format.setInteger(MediaFormat.KEY_MAX_WIDTH, adaptiveMaxWidth)
            format.setInteger(MediaFormat.KEY_MAX_HEIGHT, adaptiveMaxHeight)
        }
        if (vendor) {
            format.setInteger(VENDOR_LOW_LATENCY, 1)
            format.setInteger(VENDOR_PICTURE_ORDER, 1)
        }
        return format
    }

    private fun startOutputThreadLocked(active: MediaCodec, generation: Long) {
        val thread = Thread({
            try {
                Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_DISPLAY)
            } catch (_: Throwable) {
            }
            outputLoop(active, generation)
        }, "sidetab-decode-out-$tile")
        thread.isDaemon = true
        outputThread = thread
        thread.start()
    }

    private fun outputLoop(active: MediaCodec, generation: Long) {
        val info = MediaCodec.BufferInfo()
        var windowStart = SystemClock.uptimeMillis()
        var windowFrames = 0
        var outputWidth = -1
        var outputHeight = -1
        while (codecGeneration == generation) {
            val index = try {
                active.dequeueOutputBuffer(info, OUTPUT_TIMEOUT_US)
            } catch (t: Throwable) {
                onCodecError(active)
                return
            }
            if (codecGeneration != generation) {
                if (index >= 0) {
                    try {
                        active.releaseOutputBuffer(index, false)
                    } catch (_: Throwable) {
                    }
                }
                return
            }
            if (index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                val size = outputSize(active)
                if (size != null && (size[0] != outputWidth || size[1] != outputHeight)) {
                    outputWidth = size[0]
                    outputHeight = size[1]
                    Log.i(TAG, "output size ${size[0]}x${size[1]} tile=$tile")
                }
            }
            if (index >= 0) {
                val outUs = System.nanoTime() / 1000L
                val meta: FrameMeta?
                val decodeUs: Long
                synchronized(lock) {
                    decodedCount++
                    totalDecoded++
                    meta = queued.remove(info.presentationTimeUs)
                    inFlight = queued.size
                    if (meta != null) {
                        val sample = (SystemClock.uptimeMillis() - meta.queuedAtMs).toDouble()
                        averageDecodeMs = if (latencySamples == 0L) sample
                        else averageDecodeMs * 0.9 + sample * 0.1
                        latencySamples++
                        decodeUs = (outUs - meta.queuedAtUs).coerceAtLeast(0L)
                    } else {
                        decodeUs = 0L
                    }
                }
                try {
                    if (presenter != null) {
                        presenter.present(
                            active,
                            index,
                            info.presentationTimeUs,
                            tile,
                            recvUs = meta?.recvUs ?: 0L,
                            inputWaitUs = meta?.inputWaitUs ?: 0L,
                            decodeUs = decodeUs,
                            keyframe = meta?.keyframe == true,
                            prime = meta?.prime == true,
                        )
                    } else if (meta?.prime == true) {
                        // A prime frame only warms the codec: no ack, no report, no pacing.
                        active.releaseOutputBuffer(index, false)
                    } else {
                        // "Now", not the pts (Mac clock): see TilePresenter.release.
                        active.releaseOutputBuffer(index, System.nanoTime())
                        onReady?.invoke(info.presentationTimeUs)
                        val presentUs = System.nanoTime() / 1000L
                        onPresented(info.presentationTimeUs)
                        onPresentedReport?.invoke(
                            PresentReport(
                                ptsUs = info.presentationTimeUs,
                                tabletPresentUs = presentUs,
                                tabletRecvFirstUs = meta?.recvUs ?: 0L,
                                recvSpanUs = 0L,
                                inputWaitUs = meta?.inputWaitUs ?: 0L,
                                decodeUs = decodeUs,
                                presentHoldUs = 0L,
                                tabletDropped = dropped,
                                tabletIncomplete = 0L,
                                flags = if (meta?.keyframe == true) Protocol.PRESENTED_FLAG_KEYFRAME else 0,
                                tilesPresented = 1,
                                tilesExpected = 1,
                                inFlight = inFlight,
                            ),
                        )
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

    /** Coded size the codec reports for its output, or null when it reports none. */
    private fun outputSize(active: MediaCodec): IntArray? = try {
        val format = active.outputFormat
        if (format.containsKey(MediaFormat.KEY_WIDTH) && format.containsKey(MediaFormat.KEY_HEIGHT)) {
            intArrayOf(
                format.getInteger(MediaFormat.KEY_WIDTH),
                format.getInteger(MediaFormat.KEY_HEIGHT),
            )
        } else {
            null
        }
    } catch (_: Throwable) {
        null
    }

    private fun onCodecError(active: MediaCodec) {
        val handle = synchronized(lock) {
            if (released || codec !== active) null else detach()
        }
        if (handle != null) releaseDetached(handle)
        requestKeyframe()
    }

    /** Detaches the codec state so nothing touches it again. Caller must not hold the lock. */
    private fun detach(): Teardown? {
        synchronized(lock) {
            val active = codec ?: return null
            val thread = outputThread
            codec = null
            outputThread = null
            codecGeneration++
            awaitingKeyframe = true
            queued.clear()
            latencySamples = 0
            averageDecodeMs = -1.0
            activeName = null
            inFlight = 0
            return Teardown(active, thread)
        }
    }

    private fun releaseDetached(handle: Teardown) {
        val thread = handle.thread
        if (thread != null && thread !== Thread.currentThread()) {
            thread.interrupt()
            try {
                thread.join(JOIN_MS)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
            }
        }
        presenter?.onTileReset(tile, handle.codec)
        try {
            handle.codec.stop()
        } catch (t: Throwable) {
            Log.w(TAG, "tile $tile codec stop: ${t.javaClass.simpleName} ${t.message}")
        }
        try {
            handle.codec.release()
        } catch (t: Throwable) {
            Log.w(TAG, "tile $tile codec release: ${t.javaClass.simpleName} ${t.message}")
        }
    }

    /** Codec teardown joins a decode thread, so it must never run on the main thread. */
    private fun scheduleRelease(handle: Teardown) {
        val thread = Thread({ releaseDetached(handle) }, "sidetab-decoder-stop-$tile")
        thread.isDaemon = true
        thread.start()
    }

    /** SPS and PPS NAL units, start code included, or null when either is missing. */
    private fun findParameterSets(data: ByteArray, offset: Int, length: Int): Array<ByteArray>? {
        var sps: ByteArray? = null
        var pps: ByteArray? = null
        var start = -1
        var header = -1
        val end = offset + length
        var i = offset
        while (i + 2 < end) {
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
        if (start >= 0 && header >= 0 && header < end) {
            val type = data[header].toInt() and 0x1F
            if (type == 7 && sps == null) sps = data.copyOfRange(start, end)
            if (type == 8 && pps == null) pps = data.copyOfRange(start, end)
        }
        val s = sps ?: return null
        val p = pps ?: return null
        return arrayOf(s, p)
    }

    private fun hasParameterSets(data: ByteArray, offset: Int, length: Int): Boolean =
        findParameterSets(data, offset, length) != null

    private companion object {
        const val TAG = "Sidetab"
        const val VENDOR_LOW_LATENCY = "vendor.qti-ext-dec-low-latency.enable"
        const val VENDOR_PICTURE_ORDER = "vendor.qti-ext-dec-picture-order.enable"
        const val INPUT_TIMEOUT_US = 10_000L
        const val INPUT_WAIT_MS = 300L
        const val STALE_QUEUED_MS = 2_000L
        const val OUTPUT_TIMEOUT_US = 100_000L
        const val JOIN_MS = 500L
        const val MIN_INPUT_SIZE = 2 * 1024 * 1024L
        const val INPUT_SLACK_BYTES = 64 * 1024
    }
}
