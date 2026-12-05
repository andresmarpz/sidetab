package com.andresmarpz.sidetab

import android.media.MediaCodec
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock

/** Decides when a decoded output buffer reaches its Surface. Called on the decoder's output thread. */
interface OutputPresenter {
    fun present(codec: MediaCodec, index: Int, ptsUs: Long, tile: Int)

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
) : OutputPresenter {

    private class Held(
        val codec: MediaCodec,
        val index: Int,
        val ptsUs: Long,
        val render: Boolean = true,
    )

    private class Pending(val ptsUs: Long) {
        var mask = 0
        val buffers = HashMap<Int, Held>()
        var firstMs = 0L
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
    private val thread = HandlerThread("sidetab-present").apply { start() }
    private val handler = Handler(thread.looper)

    private var released = false
    private var releasedPts = Long.MIN_VALUE
    private var completedSets = 0L
    private var incompleteSets = 0L
    private var lateBuffers = 0L
    private var latencySamples = 0L
    private var setLatencyMs = -1.0

    /** Remembers how many tiles this pts should have. TILE messages arrive before the decode. */
    fun register(ptsUs: Long, mask: Int) {
        synchronized(lock) {
            if (released) return
            pending.getOrPut(ptsUs) { Pending(ptsUs) }.mask = mask
        }
    }

    override fun present(codec: MediaCodec, index: Int, ptsUs: Long, tile: Int) {
        val now = SystemClock.uptimeMillis()
        val batch = ArrayList<Held>(tileCount)
        synchronized(lock) {
            if (released || ptsUs < releasedPts) {
                if (!released) lateBuffers++
                // A picture older than one already shown must not reach the Surface.
                batch.add(Held(codec, index, ptsUs, render = false))
            } else {
                val set = pending.getOrPut(ptsUs) { Pending(ptsUs) }
                val replaced = set.buffers.remove(tile)
                if (replaced != null) {
                    held[tile]--
                    batch.add(Held(replaced.codec, replaced.index, ptsUs, render = false))
                }
                set.buffers[tile] = Held(codec, index, ptsUs)
                held[tile]++
                if (set.buffers.size == 1) set.firstMs = now
                val expected = if (set.mask != 0) Integer.bitCount(set.mask) else tileCount
                if (set.buffers.size >= expected) {
                    takeSet(set, complete = true, now, batch)
                    takeOlderThan(ptsUs, now, batch)
                } else {
                    while (held[tile] >= MAX_HELD) {
                        val oldest = pending.values.firstOrNull { it.buffers.containsKey(tile) }
                        if (oldest == null || oldest === set) break
                        takeSet(oldest, oldest.buffers.size >= expectedOf(oldest), now, batch)
                    }
                }
                if (pending.containsKey(ptsUs) && scheduled.add(ptsUs)) {
                    handler.postDelayed({ flushIfExpired(ptsUs) }, FLUSH_MS)
                }
            }
        }
        release(batch)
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
                batch.add(Held(removed.codec, removed.index, PTS_NONE))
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
        synchronized(lock) {
            scheduled.remove(ptsUs)
            if (released) return
            val set = pending[ptsUs] ?: return
            if (now - set.firstMs < FLUSH_MS - 5) return
            takeSet(set, complete = false, now, batch)
            takeOlderThan(ptsUs, now, batch)
        }
        release(batch)
    }

    private fun expectedOf(set: Pending): Int =
        if (set.mask != 0) Integer.bitCount(set.mask) else tileCount

    private fun takeSet(
        set: Pending,
        complete: Boolean,
        now: Long,
        out: MutableList<Held>,
    ) {
        pending.remove(set.ptsUs)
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
    }

    private fun takeOlderThan(ptsUs: Long, now: Long, out: MutableList<Held>) {
        val older = pending.values.filter { it.ptsUs < ptsUs }
        for (set in older) takeSet(set, complete = false, now, out)
    }

    private fun release(batch: List<Held>) {
        for (buffer in batch) {
            try {
                buffer.codec.releaseOutputBuffer(buffer.index, buffer.render)
            } catch (_: Throwable) {
            }
            if (buffer.render && buffer.ptsUs != PTS_NONE) onPresented(buffer.ptsUs)
        }
    }

    private companion object {
        const val FLUSH_MS = 50L
        const val PTS_NONE = Long.MIN_VALUE

        /** Buffers kept in a codec's output queue per tile before older sets are forced out. */
        const val MAX_HELD = 3
    }
}
