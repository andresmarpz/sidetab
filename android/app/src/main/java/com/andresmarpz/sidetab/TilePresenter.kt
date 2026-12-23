package com.andresmarpz.sidetab

import android.media.MediaCodec
import android.os.Handler
import android.os.HandlerThread
import android.os.Process
import android.os.SystemClock

/** Decides when a decoded output buffer reaches its Surface. Called on the decoder's output thread. */
interface OutputPresenter {
    fun present(
        codec: MediaCodec,
        index: Int,
        ptsUs: Long,
        tile: Int,
        recvUs: Long = 0L,
        inputWaitUs: Long = 0L,
        decodeUs: Long = 0L,
        keyframe: Boolean = false,
        /** The frame only warms the codec. Tiles are never prime, so this is ignored. */
        prime: Boolean = false,
    )

    /** That codec is going away; the buffers it holds are released here. */
    fun onTileReset(tile: Int, codec: MediaCodec)
}

/**
 * Holds each tile's decoded output until every tile of the same pts has one, then renders the
 * whole set together, so tiles never tear against each other. A set that stays incomplete for
 * [FLUSH_MS] is shown as is; rendering is never held for longer, or the codecs starve.
 */
class TilePresenter(
    private val tileCount: Int,
    private val onPresented: (Long) -> Unit = {},
    private val onPresentedReport: ((PresentReport) -> Unit)? = null,
    private val onReady: ((Long) -> Unit)? = null,
) : OutputPresenter {

    private class Held(
        val codec: MediaCodec,
        val index: Int,
        val ptsUs: Long,
        val render: Boolean = true,
        val tile: Int = -1,
    )

    private class SetSummary(
        val ptsUs: Long,
        val recvFirstUs: Long,
        val recvSpanUs: Long,
        val maxInputWaitUs: Long,
        val maxDecodeUs: Long,
        val firstOutUs: Long,
        val incomplete: Boolean,
        val keyframe: Boolean,
        val late: Boolean,
        val tilesPresented: Int,
        val tilesExpected: Int,
        val incompleteTotal: Long,
    )

    private class Pending(val ptsUs: Long) {
        var mask = 0
        val buffers = HashMap<Int, Held>()
        var firstMs = 0L
        var firstOutUs = 0L
        var recvFirstUs = 0L
        var recvLastUs = 0L
        var maxInputWaitUs = 0L
        var maxDecodeUs = 0L
        var hadKeyframe = false
    }

    class Snapshot(
        val completed: Long,
        val incomplete: Long,
        val latencyMs: Double,
        val held: Int,
        val late: Long,
    )

    private val lock = Any()
    private val pending = LinkedHashMap<Long, Pending>()
    private val scheduled = HashSet<Long>()
    private val held = IntArray(tileCount)
    // Off the main thread: the UI thread also draws the stills overlay, and a late flush here
    // holds decoder output buffers, which stalls the decoders.
    private val thread = HandlerThread(
        "sidetab-present",
        Process.THREAD_PRIORITY_URGENT_DISPLAY,
    ).apply { start() }
    private val handler = Handler(thread.looper)

    /**
     * When set, rendered buffers go to the compositor's tile surfaces and a set counts as
     * presented once the compositor has drawn and queued it, not at release.
     */
    @Volatile
    var compositor: SetCompositor? = null

    private var released = false
    private var releasedPts = Long.MIN_VALUE
    private var completedSets = 0L
    private var incompleteSets = 0L
    private var lateBuffers = 0L
    private var latencySamples = 0L
    private var setLatencyMs = -1.0

    /** Remembers how many tiles this pts should have. TILE messages arrive before the decode. */
    fun register(ptsUs: Long, mask: Int, recvUs: Long = 0L) {
        synchronized(lock) {
            if (released) return
            val set = pending.getOrPut(ptsUs) { Pending(ptsUs) }
            set.mask = mask
            if (recvUs > 0L) {
                if (set.recvFirstUs == 0L || recvUs < set.recvFirstUs) set.recvFirstUs = recvUs
                if (recvUs > set.recvLastUs) set.recvLastUs = recvUs
            }
        }
    }

    override fun present(
        codec: MediaCodec,
        index: Int,
        ptsUs: Long,
        tile: Int,
        recvUs: Long,
        inputWaitUs: Long,
        decodeUs: Long,
        keyframe: Boolean,
        prime: Boolean,
    ) {
        val now = SystemClock.uptimeMillis()
        val nowUs = System.nanoTime() / 1000L
        val batch = ArrayList<Held>(tileCount)
        val reports = if (onPresentedReport != null) ArrayList<SetSummary>(2) else null
        synchronized(lock) {
            if (released || ptsUs < releasedPts) {
                if (!released) {
                    lateBuffers++
                    reports?.add(
                        SetSummary(
                            ptsUs = ptsUs,
                            recvFirstUs = recvUs,
                            recvSpanUs = 0L,
                            maxInputWaitUs = inputWaitUs,
                            maxDecodeUs = decodeUs,
                            firstOutUs = nowUs,
                            incomplete = true,
                            keyframe = keyframe,
                            late = true,
                            tilesPresented = 0,
                            tilesExpected = tileCount,
                            incompleteTotal = incompleteSets,
                        ),
                    )
                }
                // A picture older than one already shown must not reach the Surface.
                batch.add(Held(codec, index, ptsUs, render = false))
            } else {
                val set = pending.getOrPut(ptsUs) { Pending(ptsUs) }
                val replaced = set.buffers.remove(tile)
                if (replaced != null) {
                    held[tile]--
                    batch.add(Held(replaced.codec, replaced.index, ptsUs, render = false))
                }
                set.buffers[tile] = Held(codec, index, ptsUs, tile = tile)
                held[tile]++
                if (set.buffers.size == 1) {
                    set.firstMs = now
                    set.firstOutUs = nowUs
                }
                if (recvUs > 0L) {
                    if (set.recvFirstUs == 0L || recvUs < set.recvFirstUs) set.recvFirstUs = recvUs
                    if (recvUs > set.recvLastUs) set.recvLastUs = recvUs
                }
                if (inputWaitUs > set.maxInputWaitUs) set.maxInputWaitUs = inputWaitUs
                if (decodeUs > set.maxDecodeUs) set.maxDecodeUs = decodeUs
                if (keyframe) set.hadKeyframe = true
                val expected = if (set.mask != 0) Integer.bitCount(set.mask) else tileCount
                if (set.buffers.size >= expected) {
                    takeSet(set, complete = true, now, batch, reports)
                    takeOlderThan(ptsUs, now, batch, reports)
                } else {
                    while (held[tile] >= MAX_HELD) {
                        val oldest = pending.values.firstOrNull { it.buffers.containsKey(tile) }
                        if (oldest == null || oldest === set) break
                        takeSet(oldest, oldest.buffers.size >= expectedOf(oldest), now, batch, reports)
                    }
                }
                if (pending.containsKey(ptsUs) && scheduled.add(ptsUs)) {
                    handler.postDelayed({ flushIfExpired(ptsUs) }, FLUSH_MS)
                }
            }
        }
        release(batch, reports)
    }

    override fun onTileReset(tile: Int, codec: MediaCodec) {
        val batch = ArrayList<Held>()
        synchronized(lock) {
            val iterator = pending.values.iterator()
            while (iterator.hasNext()) {
                val set = iterator.next()
                val removed = set.buffers[tile] ?: continue
                if (removed.codec !== codec) continue
                set.buffers.remove(tile)
                held[tile]--
                batch.add(Held(removed.codec, removed.index, PTS_NONE, tile = tile))
                if (set.buffers.isEmpty()) iterator.remove()
            }
        }
        release(batch)
    }

    fun snapshot(): Snapshot = synchronized(lock) {
        Snapshot(
            completed = completedSets,
            incomplete = incompleteSets,
            latencyMs = setLatencyMs,
            held = held.sum(),
            late = lateBuffers,
        )
    }

    fun release() {
        val batch = ArrayList<Held>()
        synchronized(lock) {
            if (released) return
            released = true
            for (set in pending.values) {
                batch.addAll(set.buffers.values)
                for (tile in set.buffers.keys) held[tile]--
                set.buffers.clear()
            }
            pending.clear()
            scheduled.clear()
        }
        handler.removeCallbacksAndMessages(null)
        thread.quitSafely()
        release(batch)
    }

    private fun flushIfExpired(ptsUs: Long) {
        val now = SystemClock.uptimeMillis()
        val batch = ArrayList<Held>()
        val reports = if (onPresentedReport != null) ArrayList<SetSummary>(2) else null
        synchronized(lock) {
            scheduled.remove(ptsUs)
            if (released) return
            val set = pending[ptsUs] ?: return
            if (now - set.firstMs < FLUSH_MS - 5) return
            takeSet(set, complete = false, now, batch, reports)
            takeOlderThan(ptsUs, now, batch, reports)
        }
        release(batch, reports)
    }

    private fun expectedOf(set: Pending): Int =
        if (set.mask != 0) Integer.bitCount(set.mask) else tileCount

    private fun takeSet(
        set: Pending,
        complete: Boolean,
        now: Long,
        out: MutableList<Held>,
        reports: MutableList<SetSummary>? = null,
    ) {
        pending.remove(set.ptsUs)
        val presentedCount = set.buffers.size
        val expectedCount = expectedOf(set)
        for ((tile, buffer) in set.buffers) {
            held[tile]--
            out.add(buffer)
        }
        set.buffers.clear()
        releasedPts = maxOf(releasedPts, set.ptsUs)
        if (complete) {
            completedSets++
            val sample = (now - set.firstMs).toDouble()
            setLatencyMs = if (latencySamples == 0L) sample else setLatencyMs * 0.9 + sample * 0.1
            latencySamples++
        } else {
            incompleteSets++
        }
        if (reports != null && presentedCount > 0) {
            val span = if (set.recvFirstUs > 0L && set.recvLastUs >= set.recvFirstUs) {
                set.recvLastUs - set.recvFirstUs
            } else {
                0L
            }
            reports.add(
                SetSummary(
                    ptsUs = set.ptsUs,
                    recvFirstUs = set.recvFirstUs,
                    recvSpanUs = span,
                    maxInputWaitUs = set.maxInputWaitUs,
                    maxDecodeUs = set.maxDecodeUs,
                    firstOutUs = set.firstOutUs,
                    incomplete = !complete,
                    keyframe = set.hadKeyframe,
                    late = false,
                    tilesPresented = presentedCount,
                    tilesExpected = expectedCount,
                    incompleteTotal = incompleteSets,
                ),
            )
        }
    }

    private fun takeOlderThan(
        ptsUs: Long,
        now: Long,
        out: MutableList<Held>,
        reports: MutableList<SetSummary>? = null,
    ) {
        val older = pending.values.filter { it.ptsUs < ptsUs }
        for (set in older) takeSet(set, complete = false, now, out, reports)
    }

    private fun release(batch: List<Held>, reports: List<SetSummary>? = null) {
        // An explicit "now" timestamp, not the stream pts: the pts is on the Mac's clock, which
        // SurfaceFlinger can read as up to a second in the future and hold the frame. One
        // timestamp per batch keeps a set together.
        val renderNs = System.nanoTime()
        val composer = compositor
        val frames = if (composer != null) IntArray(tileCount) else null
        val shownPts = ArrayList<Long>(2)
        for (buffer in batch) {
            try {
                if (buffer.render) {
                    buffer.codec.releaseOutputBuffer(buffer.index, renderNs)
                } else {
                    buffer.codec.releaseOutputBuffer(buffer.index, false)
                }
            } catch (_: Throwable) {
                continue
            }
            if (!buffer.render) continue
            if (frames != null && buffer.tile in 0 until tileCount) frames[buffer.tile]++
            if (buffer.ptsUs != PTS_NONE && buffer.ptsUs !in shownPts) shownPts.add(buffer.ptsUs)
        }
        StageStats.add(StageStats.RELEASE, (System.nanoTime() - renderNs) / 1000L)
        if (composer != null && frames != null && frames.any { it > 0 }) {
            // The newest pts of the batch names the picture that replaces the stills.
            val ptsUs = shownPts.maxOrNull() ?: PTS_NONE
            composer.submit(frames, renderNs, ptsUs) { presentUs -> announce(shownPts, reports, presentUs) }
            if (onReady != null) {
                for (pts in shownPts) onReady.invoke(pts)
            }
        } else {
            if (onReady != null) {
                for (pts in shownPts) onReady.invoke(pts)
            }
            announce(shownPts, reports, System.nanoTime() / 1000L)
        }
    }

    private fun announce(shownPts: List<Long>, reports: List<SetSummary>?, presentUs: Long) {
        for (pts in shownPts) onPresented(pts)
        val callback = onPresentedReport
        if (callback != null && !reports.isNullOrEmpty()) {
            for (summary in reports) {
                val holdUs = if (summary.firstOutUs > 0L && presentUs >= summary.firstOutUs) {
                    presentUs - summary.firstOutUs
                } else {
                    0L
                }
                var flags = 0
                if (summary.incomplete) flags = flags or Protocol.PRESENTED_FLAG_INCOMPLETE
                if (summary.keyframe) flags = flags or Protocol.PRESENTED_FLAG_KEYFRAME
                if (summary.late) flags = flags or Protocol.PRESENTED_FLAG_LATE
                callback(
                    PresentReport(
                        ptsUs = summary.ptsUs,
                        tabletPresentUs = presentUs,
                        tabletRecvFirstUs = summary.recvFirstUs,
                        recvSpanUs = summary.recvSpanUs,
                        inputWaitUs = summary.maxInputWaitUs,
                        decodeUs = summary.maxDecodeUs,
                        presentHoldUs = holdUs,
                        tabletDropped = 0L,
                        tabletIncomplete = summary.incompleteTotal,
                        flags = flags,
                        tilesPresented = summary.tilesPresented,
                        tilesExpected = summary.tilesExpected,
                        inFlight = 0,
                    ),
                )
            }
        }
    }

    private companion object {
        const val FLUSH_MS = 50L
        const val PTS_NONE = Long.MIN_VALUE

        /** Buffers kept in a codec's output queue per tile before older sets are forced out. */
        const val MAX_HELD = 3
    }
}
