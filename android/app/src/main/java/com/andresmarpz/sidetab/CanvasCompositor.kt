package com.andresmarpz.sidetab

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.SurfaceTexture
import android.opengl.EGL14
import android.opengl.EGL15
import android.opengl.EGLConfig
import android.opengl.EGLContext
import android.opengl.EGLDisplay
import android.opengl.EGLExt
import android.opengl.EGLSync
import android.opengl.EGLSurface
import android.opengl.GLES11Ext
import android.opengl.GLES20
import android.opengl.GLUtils
import android.os.Handler
import android.os.HandlerThread
import android.os.Process
import android.os.SystemClock
import android.util.Log
import android.view.Surface
import java.nio.Buffer
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.FloatBuffer
import java.util.TreeMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/** A region drawn from its own tile: has the frame and it is newer than the scaled frame. */
internal const val REGION_TILE = 0

/** A region drawn from the scaled picture, upscaled to the region's canvas rect. */
internal const val REGION_SCALED = 1

/** A region with no frame yet. */
internal const val REGION_BLACK = 2

/**
 * Which source a canvas region draws: its tile while that tile is the newest picture there, the
 * scaled frame otherwise, and black until any frame arrives.
 */
internal fun regionSource(hasTile: Boolean, tilePts: Long, hasScaled: Boolean, scaledPts: Long): Int =
    when {
        hasTile && tilePts > scaledPts -> REGION_TILE
        hasScaled -> REGION_SCALED
        else -> REGION_BLACK
    }

/** Front present is only for small lossless updates; video and large damage stay queued. */
internal fun frontAllowed(visibleVideoChange: Boolean, damagePixels: Long, maxPixels: Long): Boolean =
    !visibleVideoChange && damagePixels <= maxPixels

/** 0..255 mask value of a fade that started at [startMs] and lasts [fadeMs]. */
internal fun fadeValue(startMs: Long, nowMs: Long, fadeMs: Long): Int {
    if (fadeMs <= 0L) return 255
    val elapsed = nowMs - startMs
    if (elapsed <= 0L) return 0
    if (elapsed >= fadeMs) return 255
    return (elapsed * 255L / fadeMs).toInt()
}

/**
 * Presents the tablet picture as one SurfaceView: one native tile per region where that tile has
 * the newest frame, the scaled stream upscaled everywhere else, and the lossless stills as a layer
 * over both.
 *
 * The classic [TileCompositor] draws only tiles at 1:1. This one also holds the scaled stream and
 * the still book, so a still, the video that replaced it and the next set all land in the same
 * buffer: no flash of an old still or of a soft frame.
 *
 * Decoders render into [tileSurfaces] and [scaledSurface]; frames latch as they arrive. A set is
 * drawn once every included source has latched its frame, or after a short deadline. Still PNGs
 * decode on two threads and are uploaded in arrival order on the compose thread. The mask bytes are
 * cleared at the swap that carries the video replacing them.
 */
class CanvasCompositor private constructor(
    private val canvasW: Int,
    private val canvasH: Int,
    private val tilesX: Int,
    private val tilesY: Int,
    private val nativePresent: Boolean,
    private val upscale: String,
    front: Boolean,
    frontCopy: String,
    private val surfaceFormat: Int,
    private val stillFadeMs: Long = STILL_FADE_MS,
    private val legacyFull: Boolean = false,
    private val testOutput: Boolean = false,
    fullRedraw: Boolean = false,
    private val forceFront: Boolean = false,
) : SetCompositor {
    private val tileCount = tilesX * tilesY
    private val regionCount = if (nativePresent) tileCount else 1
    private val tileWidth = if (nativePresent) canvasW / tilesX else canvasW
    private val tileHeight = if (nativePresent) canvasH / tilesY else canvasH
    private val catmull = upscale == "catmull5"
    private val frontMaxDamagePixels = canvasW.toLong() * canvasH / 4L

    private val thread = HandlerThread("sidetab-compose", Process.THREAD_PRIORITY_URGENT_DISPLAY).apply { start() }
    private val handler = Handler(thread.looper)
    private val decodeThread: ExecutorService = Executors.newFixedThreadPool(DECODE_THREADS) { task ->
        Thread({
            try {
                Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_DISPLAY)
            } catch (_: Throwable) {
            }
            task.run()
        }, "sidetab-still").apply { isDaemon = true }
    }

    private var eglDisplay: EGLDisplay = EGL14.EGL_NO_DISPLAY
    private var eglContext: EGLContext = EGL14.EGL_NO_CONTEXT
    private var eglSurface: EGLSurface = EGL14.EGL_NO_SURFACE

    private var extProg: TexProgram? = null
    private var fboProg: TexProgram? = null
    private var catmullProg: TexProgram? = null
    private var stillProg: StillProgram? = null
    private var copyProg: TexProgram? = null

    private val tileTextures = IntArray(tileCount)
    private val tileSurfaceTextures = arrayOfNulls<SurfaceTexture>(tileCount)
    private val tileSurfaceList = arrayOfNulls<Surface>(tileCount)
    private var scaledTexture = 0
    private var scaledSurfaceTexture: SurfaceTexture? = null
    private var scaledSurfaceRef: Surface? = null
    private var stillTexture = 0
    private var maskTexture = 0

    // COPY ops (spec 04 §6): a canvas-size scratch texture and one FBO per side, made lazily.
    // They share copyProg with the front-buffer copy pass.
    private var copyScratch = 0
    private var copyScratchFbo = 0
    private var stillFbo = 0
    private var copyTargetsFailed = false

    private var fbo = 0
    private var fboTexture = 0
    private var fboWidth = 0
    private var fboHeight = 0
    private var fboReady = false
    private var fboScaledPts = NONE
    private var upscaleFallback = false

    /** The full canvas, kept current by scissored draws and copied to the output surface. */
    private var canvasFbo = 0
    private var canvasFboTexture = 0
    private var canvasFboValid = false

    /** Replay tests draw into this persistent FBO instead of the window surface. */
    private var testOutputFbo = 0
    private var testOutputTexture = 0

    /** Forced full composition, for the replay test and the full-redraw comparison. */
    private var forceFullRedraw = fullRedraw

    /**
     * A CONFIG or the debug extra asks for front present. It drives the offscreen canvas; a failed
     * allocation or switch clears it and the compositor draws straight to the surface again.
     */
    @Volatile
    private var frontWanted = if (forceFront) front else false
    private var frontRequested = front
    private var frontSmallStreak = 0
    private val frontCopyMode = if (frontCopy == "full") "full" else "damage"

    /** Timing of the present-mode switch, for the switch cost/look tests. Render thread only. */
    private var frontSwitchStartNs = 0L
    private var frontSwitchTarget = false
    private var frontSwitchReason = ""
    private var frontOffPending = false

    /** The surface is single-buffered right now; read by the overlay and the telemetry threads. */
    @Volatile
    var frontActive = false
        private set

    /** EGL_RENDER_BUFFER in use, for the overlay and the self-test log. */
    @Volatile
    var frontRenderBuffer = EGL14.EGL_BACK_BUFFER
        private set

    /** What the overlay shows: the mode actually in use and the render buffer. */
    val frontStatus: String
        get() = (if (frontActive) "front $frontCopyMode" else "queue") +
            " 0x" + Integer.toHexString(frontRenderBuffer)

    private var eglConfigId = 0

    /** Set while a setFront(true) waits for the swap that applies it. Render thread only. */
    private var frontPending = false

    /** Changed canvas blocks waiting for the next copy. Render thread only. */
    private val damage = FrontDamage(canvasW, canvasH)
    private val frameRects = RectList()
    private val trackingDamage: Boolean
        get() = frontRequested || forceFront || testOutput

    private fun markRect(x: Int, y: Int, width: Int, height: Int) {
        if (trackingDamage) damage.addRect(x, y, width, height)
    }

    private fun markBlock(index: Int) {
        if (trackingDamage) damage.addBlock(index)
    }

    /** GL work counters: rasterized pixels, draw/clear calls and upload bytes. */
    private val glWork = GlWork(canvasW.toLong() * canvasH.toLong())
    private var scissorOn = false
    private var scissorLeft = 0
    private var scissorBottom = 0
    private var scissorWidth = 0
    private var scissorHeight = 0

    /** Per-region source before this draw's submissions, so changed regions are damaged. */
    private val oldSources = IntArray(regionCount)
    private val oldTilePts = LongArray(tileCount)

    private var lastCopyEndNs = 0L
    private val burstRedrawQueued = AtomicBoolean(false)

    private var fenceWaiter: FenceWaiter? = null
    private var loggedFenceTimeout = false
    private var fenceTimeouts = 0
    private var fenceWindowStartMs = 0L

    /** Per tile, the newest pts drawn from it. */
    private val tilePts = LongArray(tileCount) { NONE }

    /** The newest pts drawn from the scaled stream. */
    private var scaledPts = NONE
    private val hasFrame = BooleanArray(tileCount)
    private var hasScaled = false

    // Per source, the timestamp of the latched frame. Frames are latched as they arrive: the
    // decoders' queues drop a frame that a newer one replaces before it is acquired.
    private val latchedNs = LongArray(tileCount) { NONE }
    private var scaledLatchedNs = NONE
    private var scaledWidth = 0
    private var scaledHeight = 0

    private val book = StillBook()
    private var mask = ByteArray(0)
    private var maskBuffer: ByteBuffer? = null

    /** Per block, when its fade started, or [NO_FADE]. Compose thread only. */
    private var fadeStart = LongArray(0)
    private var fading = 0
    private var maskDirty = false

    /** RGBA targets for REGION decoding: three, allocated on first use. */
    private val regionBuffers = DirectBufferPool(REGION_POOL, canvasW * canvasH * 4)

    /** Called when a REGION could not decode or had no buffer; the pipeline asks for a refresh. */
    var onRegionError: (() -> Unit)? = null

    /** REGIONs shown and not yet acked, in application order. Compose thread only. */
    private val regionShown = ArrayList<ShownRegion>()

    /** Async still/region decodes that have not reached the compose queue yet (test idle check). */
    private val pendingDecode = java.util.concurrent.atomic.AtomicInteger(0)

    /** Decoded entries waiting for their turn, by sequence number. Compose thread only. */
    private val decoded = TreeMap<Long, DecodedEntry>()
    private var nextSeq = 0L

    /** Guards [generation] and [seqIssued], which the reader thread and a CONFIG both touch. */
    private val stillLock = Any()
    private var generation = 0L
    private var seqIssued = 0L

    private val texMatrix = FloatArray(16)
    private val rectMatrix = FloatArray(16)
    private val copyMatrix = FloatArray(16)
    private val combinedMatrix = FloatArray(16)
    private val quad: FloatBuffer = ByteBuffer.allocateDirect(QUAD.size * 4)
        .order(ByteOrder.nativeOrder()).asFloatBuffer().apply { put(QUAD).position(0) }

    private class DecodedStill(
        val x: Int,
        val y: Int,
        val width: Int,
        val height: Int,
        val ptsUs: Long,
        val bitmap: Bitmap?,
    ) : DecodedEntry()

    /** One decoded entry in the still sequence queue. */
    private sealed class DecodedEntry

    /** A REGION decoded into [buffer]; [offsets] index each rect's RGBA pixels. */
    private class DecodedRegion(
        val update: RegionUpdate,
        /** Null for a copy-only REGION: there are no pixels to decompress. */
        val buffer: ByteBuffer?,
        val offsets: IntArray,
        val decodeUs: Long,
        val onShown: (Long, Long) -> Unit,
    ) : DecodedEntry()

    private class DecodedPayload(val ok: Boolean, val buffer: ByteBuffer?, val decodeUs: Long)

    /** A REGION that failed to decode: the queue advances but nothing is applied or acked. */
    private object Skipped : DecodedEntry()

    /** A REGION applied to the texture, waiting for the swap that shows it. */
    private class ShownRegion(
        val ptsUs: Long,
        val decodeUs: Long,
        val onShown: (Long, Long) -> Unit,
    )

    /** A draw waiting for its sources' frames. [tiles] is null for a scaled submission. */
    private class Submission(
        val tiles: BooleanArray?,
        val renderNs: Long,
        val deadlineMs: Long,
        val ptsUs: Long,
        val width: Int,
        val height: Int,
        val onShown: (Long) -> Unit,
    )

    private class TexProgram(
        val id: Int,
        val position: Int,
        val texCoord: Int,
        val texMatrix: Int,
        val texture: Int,
        val texel: Int,
    )

    private class StillProgram(
        val id: Int,
        val position: Int,
        val still: Int,
        val mask: Int,
        val canvas: Int,
        val blocks: Int,
    )

    /** One front-buffer copy waiting for its GPU fence. */
    private class FenceJob(val sync: EGLSync, val swapStartNs: Long, val after: (Long) -> Unit)

    /** Draws waiting for their sources, oldest first. Touched only on the compose thread. */
    private val waiting = ArrayDeque<Submission>()
    private val foldedScratch = ArrayList<Submission>(4)
    private var released = false
    private val redrawQueued = AtomicBoolean(false)
    private var fadeQueued = false
    private var burstWaitNs = 0L

    private val forceDrainRunnable = Runnable { drain(force = true) }
    private val redrawRunnable = Runnable {
        redrawQueued.set(false)
        if (!released && waiting.isEmpty()) drawAndSwap(null)
    }
    private val fadeRunnable = Runnable {
        fadeQueued = false
        if (!released && waiting.isEmpty()) drawAndSwap(null) else if (!released) scheduleFade()
    }
    private val burstRedrawRunnable = Runnable {
        burstRedrawQueued.set(false)
        if (!released) {
            if (burstWaitNs > 0L) {
                // The deferred copy's slot is free now; redraw with the stills/fades if nothing waits.
                if (waiting.isEmpty()) requestRedraw() else drain()
            }
        }
    }

    /** One input Surface per tile, in tile order. Empty when the native picture is not drawn. */
    val tileSurfaces: List<Surface>
        get() = tileSurfaceList.filterNotNull()

    /** The input Surface of the scaled stream. Valid until [release]. */
    val scaledSurface: Surface
        get() = scaledSurfaceRef!!

    /**
     * A batch of buffers was released to [tileSurfaces] with timestamp [renderNs], [frames] per
     * tile. [ptsUs] is the newest pts in the batch; the still book decides at the swap which
     * blocks it clears.
     */
    override fun submit(frames: IntArray, renderNs: Long, ptsUs: Long, onShown: (Long) -> Unit) {
        if (!nativePresent) return
        val tiles = BooleanArray(tileCount) { frames.getOrElse(it) { 0 } > 0 }
        handler.post {
            if (released) return@post
            enqueue(Submission(tiles, renderNs, SystemClock.uptimeMillis() + FRAME_WAIT_MS, ptsUs, 0, 0, onShown))
        }
    }

    /** A buffer of the scaled stream was released with timestamp [renderNs]. */
    fun submitScaled(renderNs: Long, ptsUs: Long, width: Int, height: Int, onShown: (Long) -> Unit) {
        handler.post {
            if (released) return@post
            enqueue(Submission(null, renderNs, SystemClock.uptimeMillis() + FRAME_WAIT_MS, ptsUs, width, height, onShown))
        }
    }

    /** A STILL message. Called on the reader thread; the PNG decodes in the background. */
    fun submitStill(still: StillRegion) {
        if (released) return
        val gen: Long
        val seq: Long
        synchronized(stillLock) {
            gen = generation
            seq = seqIssued++
        }
        pendingDecode.incrementAndGet()
        try {
            decodeThread.execute {
                val bitmap = try {
                    decodeStill(still)
                } catch (t: Throwable) {
                    Log.w(TAG, "ignored STILL: ${t.message}")
                    null
                }
                handler.post {
                    pendingDecode.decrementAndGet()
                    if (released || gen != generation) {
                        bitmap?.recycle()
                        return@post
                    }
                    decoded[seq] = DecodedStill(still.x, still.y, still.width, still.height, still.ptsUs, bitmap)
                    requestRedraw()
                }
            }
        } catch (t: Throwable) {
            pendingDecode.decrementAndGet()
            Log.w(TAG, "still decode rejected: ${t.message}")
        }
    }

    /** A DIRTY message. Called on the reader thread. */
    fun submitDirty(dirty: DirtyUpdate) {
        if (released) return
        handler.post {
            if (released) return@post
            val cleared = book.onDirty(dirty.ptsUs, dirty.rects)
            if (cleared.isEmpty()) return@post
            for (index in cleared) clearBlock(index)
            requestRedraw()
        }
    }

    /**
     * A REGION message. Called on the reader thread; it decompresses on the still decode threads
     * into a pooled RGBA buffer and applies in the same sequence queue as STILLs.
     */
    fun submitRegion(
        update: RegionUpdate,
        payload: ByteArray,
        recvUs: Long,
        onShown: (presentUs: Long, decodeUs: Long) -> Unit,
    ) {
        if (released) return
        val gen: Long
        val seq: Long
        synchronized(stillLock) {
            gen = generation
            seq = seqIssued++
        }
        val offsets = regionOffsets(update.rects)
        val length = payload.size - update.dataOffset
        val accept: (DecodedPayload, Long, Long) -> Unit = { result, gen, seq ->
            val finished = result.buffer
            handler.post {
                pendingDecode.decrementAndGet()
                if (released || gen != generation) {
                    finished?.let { regionBuffers.release(it) }
                    return@post
                }
                val usable = result.ok && (finished != null || update.rects.isEmpty())
                decoded[seq] = if (usable) {
                    DecodedRegion(update, finished, offsets, result.decodeUs, onShown)
                } else {
                    finished?.let { regionBuffers.release(it) }
                    Skipped
                }
                if (!usable) onRegionError?.invoke()
                requestRedraw()
            }
        }
        pendingDecode.incrementAndGet()
        try {
            if (length in 0..INLINE_DECODE_BYTES) {
                // Small regions decode inline: a thread handoff costs more than the decode.
                val result = decodeRegionPayload(update, payload, length)
                accept(result, gen, seq)
            } else {
                decodeThread.execute {
                    val result = decodeRegionPayload(update, payload, length)
                    accept(result, gen, seq)
                }
            }
        } catch (t: Throwable) {
            pendingDecode.decrementAndGet()
            Log.w(TAG, "region decode rejected: ${t.message}")
            onRegionError?.invoke()
        }
    }

    private fun decodeRegionPayload(
        update: RegionUpdate,
        payload: ByteArray,
        length: Int,
    ): DecodedPayload {
        val startedNs = System.nanoTime()
        var buffer: ByteBuffer? = null
        var ok = false
        try {
            if (update.rects.isEmpty()) {
                // A copy-only REGION carries no chunk table and nothing to decompress.
                ok = true
            } else if (length >= 0) {
                buffer = regionBuffers.acquire()
                if (buffer != null) {
                    val written = RegionCodec.decode(
                        update.codec,
                        payload,
                        update.dataOffset,
                        length,
                        update.chunks,
                        buffer,
                    )
                    ok = written == update.rawBytes / 3 * 4
                }
            }
        } catch (t: Throwable) {
            ok = false
        }
        val decodeUs = (System.nanoTime() - startedNs) / 1000L
        return DecodedPayload(ok, buffer, decodeUs)
    }

    /** Drops every still and starts the book over at the canvas size. A CONFIG calls this. */
    fun clearStills() {
        if (released) return
        handler.post {
            if (released) return@post
            // Under the same lock as submitStill, so no sequence falls between the reset and the
            // stills that arrive after it.
            synchronized(stillLock) {
                generation++
                nextSeq = seqIssued
            }
            for (entry in decoded.values) {
                if (entry is DecodedStill) entry.bitmap?.recycle()
                if (entry is DecodedRegion) entry.buffer?.let { regionBuffers.release(it) }
            }
            decoded.clear()
            regionShown.clear()
            resetBook()
            markRect(0, 0, canvasW, canvasH)
            requestRedraw()
        }
    }

    fun release() {
        val done = CountDownLatch(1)
        handler.post {
            released = true
            fenceWaiter?.stop()
            fenceWaiter = null
            waiting.clear()
            decodeThread.shutdownNow()
            for (entry in decoded.values) {
                if (entry is DecodedStill) entry.bitmap?.recycle()
                if (entry is DecodedRegion) entry.buffer?.let { regionBuffers.release(it) }
            }
            decoded.clear()
            regionShown.clear()
            for (st in tileSurfaceTextures) st?.setOnFrameAvailableListener(null)
            for (surface in tileSurfaceList) surface?.release()
            for (st in tileSurfaceTextures) st?.release()
            scaledSurfaceTexture?.setOnFrameAvailableListener(null)
            scaledSurfaceRef?.release()
            scaledSurfaceTexture?.release()
            scaledSurfaceTexture = null
            scaledSurfaceRef = null
            if (eglDisplay != EGL14.EGL_NO_DISPLAY) {
                // Auto-refresh lives on the window, not the EGL surface: turn it off before the
                // surface goes, or the next compositor on this SurfaceView inherits it (spec 06 R4c).
                if (eglSurface != EGL14.EGL_NO_SURFACE &&
                    (frontWanted || frontActive || frontPending || FrontBuffer.cached() == true)
                ) {
                    val applied = FrontBuffer.apply(eglDisplay, eglSurface, false)
                    val renderBuffer = FrontBuffer.renderBuffer(eglDisplay, eglSurface)
                    val autoRefresh = FrontBuffer.autoRefresh(eglDisplay, eglSurface)
                    Log.i(
                        TAG,
                        "front teardown reset applied=$applied renderBuffer=0x${Integer.toHexString(renderBuffer)} " +
                            "autoRefresh=${autoRefresh ?: "unknown"}",
                    )
                }
                deleteGl()
                EGL14.eglMakeCurrent(eglDisplay, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT)
                if (eglSurface != EGL14.EGL_NO_SURFACE) EGL14.eglDestroySurface(eglDisplay, eglSurface)
                if (eglContext != EGL14.EGL_NO_CONTEXT) EGL14.eglDestroyContext(eglDisplay, eglContext)
                EGL14.eglReleaseThread()
                EGL14.eglTerminate(eglDisplay)
            }
            eglDisplay = EGL14.EGL_NO_DISPLAY
            eglContext = EGL14.EGL_NO_CONTEXT
            eglSurface = EGL14.EGL_NO_SURFACE
            done.countDown()
        }
        // The output Surface belongs to a SurfaceView being destroyed: let go of it before
        // surfaceDestroyed returns.
        done.await(RELEASE_WAIT_MS, TimeUnit.MILLISECONDS)
        thread.quitSafely()
    }

    private fun enqueue(submission: Submission) {
        waiting.addLast(submission)
        drain()
        if (waiting.isNotEmpty()) {
            handler.removeCallbacks(forceDrainRunnable)
            handler.postDelayed(forceDrainRunnable, FRAME_WAIT_MS)
        }
    }

    private fun onTileFrameAvailable(tile: Int) {
        if (released) return
        val st = tileSurfaceTextures[tile] ?: return
        val cbNs = System.nanoTime()
        if (!updateTexImage(st, tile)) return
        noteLatch(cbNs, st.timestamp)
        hasFrame[tile] = true
        latchedNs[tile] = st.timestamp
        drain()
    }

    private fun onScaledFrameAvailable() {
        if (released) return
        val st = scaledSurfaceTexture ?: return
        val cbNs = System.nanoTime()
        if (!updateTexImage(st, -1)) return
        noteLatch(cbNs, st.timestamp)
        hasScaled = true
        scaledLatchedNs = st.timestamp
        drain()
    }

    private var lastLatchNs = 0L

    private fun noteLatch(cbNs: Long, renderNs: Long) {
        val now = System.nanoTime()
        lastLatchNs = now
        if (renderNs in 1..cbNs) StageStats.add(StageStats.AVAIL, (cbNs - renderNs) / 1000L)
        StageStats.add(StageStats.TEX, (now - cbNs) / 1000L)
    }

    private fun updateTexImage(st: SurfaceTexture, tile: Int): Boolean = try {
        st.updateTexImage()
        true
    } catch (t: Throwable) {
        Log.w(TAG, "updateTexImage ${if (tile < 0) "scaled" else "tile $tile"}: ${t.message}")
        false
    }

    /** Draws the oldest waiting submission once its frames are in (or its deadline passed). */
    private fun drain(force: Boolean = false) {
        while (waiting.isNotEmpty()) {
            val next = waiting.first()
            val now = SystemClock.uptimeMillis()
            if (!isReady(next) && now < next.deadlineMs && !(force && now >= next.deadlineMs - 1)) return
            // Fold submissions queued behind it whose frames are also in: only the newest picture
            // matters, and the draw latches every arrived frame anyway.
            val async = frontWanted || frontActive
            val folded = if (async) ArrayList<Submission>(2) else foldedScratch
            folded.clear()
            folded.add(waiting.removeFirst())
            while (waiting.isNotEmpty() && isReady(waiting.first())) folded.add(waiting.removeFirst())
            if (!drawAndSwap(folded)) return
        }
    }

    private fun isReady(submission: Submission): Boolean {
        val tiles = submission.tiles ?: return scaledLatchedNs >= submission.renderNs
        for (tile in 0 until tileCount) {
            if (tiles[tile] && latchedNs[tile] < submission.renderNs) return false
        }
        return true
    }

    /** Draws the current textures and swaps. [folded] is null for a redraw with nothing new. */
    private fun drawAndSwap(folded: List<Submission>?): Boolean {
        if (deferDraw(folded)) return false
        val now = SystemClock.uptimeMillis()
        val drawStartNs = System.nanoTime()
        if (folded != null && lastLatchNs in 1..drawStartNs) {
            StageStats.add(StageStats.WAIT, (drawStartNs - lastLatchNs) / 1000L)
        }
        GLES20.glDisable(GLES20.GL_DITHER)

        var drawPts = NONE
        val trackDamage = trackingDamage
        val oldScaledPts = scaledPts
        if (trackDamage) {
            for (region in 0 until regionCount) {
                oldSources[region] = regionSource(hasFrame[region], tilePts[region], hasScaled, scaledPts)
            }
            for (tile in 0 until tileCount) oldTilePts[tile] = tilePts[tile]
        }
        var visibleVideoChange = false
        if (folded != null) {
            for (submission in folded) {
                if (submission.ptsUs > drawPts) drawPts = submission.ptsUs
                val tiles = submission.tiles
                if (tiles != null) {
                    for (tile in 0 until tileCount) {
                        if (tiles[tile] && submission.ptsUs > tilePts[tile]) tilePts[tile] = submission.ptsUs
                    }
                } else if (submission.ptsUs > scaledPts) {
                    scaledPts = submission.ptsUs
                    if (submission.width > 0 && submission.height > 0) {
                        scaledWidth = submission.width
                        scaledHeight = submission.height
                    }
                }
            }
            if (trackDamage) {
                for (region in 0 until regionCount) {
                    val source = regionSource(hasFrame[region], tilePts[region], hasScaled, scaledPts)
                    val changed = source != oldSources[region] ||
                        (source == REGION_TILE && tilePts[region] > oldTilePts[region]) ||
                        (source == REGION_SCALED && scaledPts > oldScaledPts)
                    if (changed && addRegionDamage(region)) visibleVideoChange = true
                }
            }
        }

        if (frontWanted && !ensureCanvasFbo()) fallBackToQueue("canvas FBO unavailable")

        applyQueuedStills(now, folded != null)
        // DIRTY at the swap: the blocks this picture replaces are cleared in the same buffer.
        if (drawPts != NONE) {
            for (index in book.onPresented(drawPts)) clearBlock(index)
        }
        advanceFades(now)
        if (maskDirty) {
            uploadMask()
            maskDirty = false
        }
        if (forceFullRedraw) {
            damage.addRect(0, 0, canvasW, canvasH)
            if (catmull) fboReady = false
        }
        // Front present is only for small lossless updates. Large changes and video base frames
        // stay in queue mode; after two small updates in a row the surface may switch back.
        val damagedBlocks = if (trackDamage) damage.damagedBlocks().toLong() else 0L
        val blockPixels = Protocol.BLOCK.toLong() * Protocol.BLOCK
        val smallEnough = frontAllowed(visibleVideoChange, damagedBlocks * blockPixels, frontMaxDamagePixels)
        if (!forceFront && !testOutput && !forceFullRedraw && frontRequested) {
            if (!smallEnough) {
                frontSmallStreak = 0
                if (frontWanted || frontActive || frontPending) {
                    fallBackToQueue("large or video update", keepRequested = true)
                }
            } else if (!frontWanted && !frontActive && FrontBuffer.cached() == true) {
                if (damagedBlocks > 0L) {
                    frontSmallStreak++
                    if (frontSmallStreak >= FRONT_ENTER_FRAMES) {
                        frontSmallStreak = 0
                        applyFront(true, "small update")
                    }
                }
            } else {
                frontSmallStreak = 0
            }
        } else {
            frontSmallStreak = 0
        }
        if (frontWanted || testOutput || forceFullRedraw) damage.mergeInto(frameRects) else frameRects.clear()
        val merged = frameRects
        val outputTarget = if (testOutput) testOutputFbo else 0
        if (legacyFull) {
            // The pre-damage path: full composition every frame, and the Catmull pass every frame.
            if (catmull) fboReady = false
            if (frontWanted && ensureCanvasFbo()) {
                composeRects(null, canvasFbo)
                canvasFboValid = true
                copyCanvas(!frontActive || frontCopyMode == "full" || forceFullRedraw, merged, outputTarget)
            } else {
                if (frontWanted) fallBackToQueue("canvas FBO unavailable")
                composeRects(null, outputTarget)
            }
        } else if (frontWanted) {
            if (!ensureCanvasFbo()) {
                fallBackToQueue("canvas FBO unavailable")
                composeRects(null, outputTarget)
            } else {
                if (!canvasFboValid) {
                    composeRects(null, canvasFbo)
                    canvasFboValid = true
                } else {
                    composeRects(merged, canvasFbo)
                }
                val full = !frontActive || frontCopyMode == "full" || forceFullRedraw
                copyCanvas(full, merged, outputTarget)
            }
        } else if (testOutput) {
            if (!ensureCanvasFbo()) {
                composeRects(null, outputTarget)
            } else {
                if (!canvasFboValid) {
                    composeRects(null, canvasFbo)
                    canvasFboValid = true
                } else {
                    composeRects(merged, canvasFbo)
                }
                copyCanvas(forceFullRedraw, merged, outputTarget)
            }
        } else {
            // Queue mode keeps the old full direct composition. Damage composition is front-only.
            composeRects(null, outputTarget)
        }
        damage.clear()
        val swapStartNs = System.nanoTime()
        // Presentation time orders queued buffers; a front-buffer copy is already in the buffer
        // being scanned out (spec 02 §5.4).
        if (testOutput) {
            // No window swap in the persistent-FBO replay mode.
        } else {
            if (!frontWanted) EGLExt.eglPresentationTimeANDROID(eglDisplay, eglSurface, swapStartNs)
            // Switch after the picture is drawn, so the switch does not wait on an empty buffer.
            if (frontPending && !FrontBuffer.apply(eglDisplay, eglSurface, true, autoRefresh = false)) {
                fallBackToQueue("surface attributes failed")
            }
            if (!EGL14.eglSwapBuffers(eglDisplay, eglSurface)) {
                Log.w(TAG, "eglSwapBuffers failed: 0x${Integer.toHexString(EGL14.eglGetError())}")
            }
        }
        val swapReturnUs = System.nanoTime() / 1000L
        if (!testOutput) {
            StageStats.add(StageStats.DRAW, (swapStartNs - drawStartNs) / 1000L)
            StageStats.add(StageStats.SWAP, swapReturnUs - swapStartNs / 1000L)
        }
        // Region ACKs fire after the picture shown, including for a redraw with no submission.
        val asyncPresent = frontActive && !testOutput
        if (asyncPresent) {
            val submissions = folded ?: emptyList()
            val shown = if (regionShown.isEmpty()) emptyList() else ArrayList(regionShown).also { regionShown.clear() }
            val afterPresent: (Long) -> Unit = { presentUs ->
                if (folded != null) {
                    for (submission in submissions) {
                        StageStats.add(StageStats.OUT_TO_SWAP, presentUs - submission.renderNs / 1000L)
                    }
                }
                for (submission in submissions) submission.onShown(presentUs)
                for (entry in shown) entry.onShown(presentUs, entry.decodeUs)
            }
            lastCopyEndNs = System.nanoTime()
            submitFence(swapStartNs, afterPresent)
        } else {
            val presentUs = swapReturnUs
            if (folded != null) {
                for (submission in folded) {
                    StageStats.add(StageStats.OUT_TO_SWAP, presentUs - submission.renderNs / 1000L)
                    submission.onShown(presentUs)
                }
            }
            for (index in 0 until regionShown.size) {
                val entry = regionShown[index]
                entry.onShown(presentUs, entry.decodeUs)
            }
            regionShown.clear()
        }
        if (frontPending) confirmFront()
        if (frontOffPending && !testOutput) {
            val renderBuffer = FrontBuffer.renderBuffer(eglDisplay, eglSurface)
            frontRenderBuffer = renderBuffer
            if (renderBuffer != EGL14.EGL_SINGLE_BUFFER) {
                endFrontSwitch(false, renderBuffer)
            }
        }
        if (fading > 0) scheduleFade()
        if (!decoded.isEmpty() && decoded.firstKey() == nextSeq) requestRedraw()
        return true
    }

    /**
     * A changed base source is only visible where the still mask is below 255. Blocks under an
     * opaque still keep their old base until the still clears, which damages them then.
     */
    private fun addRegionDamage(region: Int): Boolean {
        if (mask.isEmpty()) {
            damage.addRect(regionLeft(region), regionTop(region), regionWidth(region), regionHeight(region))
            return true
        }
        val left = regionLeft(region)
        val top = regionTop(region)
        val right = left + regionWidth(region)
        val bottom = top + regionHeight(region)
        val firstBlockX = left / Protocol.BLOCK
        val lastBlockX = minOf((right - 1) / Protocol.BLOCK, book.blocksX - 1)
        val firstBlockY = top / Protocol.BLOCK
        val lastBlockY = minOf((bottom - 1) / Protocol.BLOCK, book.blocksY - 1)
        var added = false
        for (blockY in firstBlockY..lastBlockY) {
            for (blockX in firstBlockX..lastBlockX) {
                val index = blockY * book.blocksX + blockX
                if (index in mask.indices && (mask[index].toInt() and 0xFF) < 255) {
                    damage.addBlock(index)
                    added = true
                }
            }
        }
        return added
    }

    /**
     * Front mode has no SurfaceFlinger deadline, so back-to-back copies of a picture the panel
     * cannot show yet only burn the GPU: at most one copy per 2 ms, with one delayed redraw.
     */
    private fun deferDraw(folded: List<Submission>?): Boolean {
        if (!frontWanted || lastCopyEndNs == 0L) return false
        val waitNs = MIN_COPY_INTERVAL_NS - (System.nanoTime() - lastCopyEndNs)
        if (waitNs <= 0L) return false
        if (folded != null) {
            for (index in folded.indices.reversed()) waiting.addFirst(folded[index])
        }
        if (burstRedrawQueued.compareAndSet(false, true)) {
            burstWaitNs = waitNs
            handler.postDelayed(burstRedrawRunnable, waitNs / 1_000_000L + 1L)
        }
        return true
    }

    /** The canvas copy's GPU completion: the moment a front frame reaches the composite buffer. */
    private fun submitFence(swapStartNs: Long, after: (Long) -> Unit) {
        val waiter = fenceWaiter
        val sync = if (eglDisplay != EGL14.EGL_NO_DISPLAY) {
            EGL15.eglCreateSync(eglDisplay, EGL15.EGL_SYNC_FENCE, longArrayOf(EGL14.EGL_NONE.toLong()), 0)
        } else {
            EGL15.EGL_NO_SYNC
        }
        if (waiter == null || sync == EGL15.EGL_NO_SYNC) {
            after(System.nanoTime() / 1000L)
            return
        }
        waiter.submit(sync, swapStartNs, after)
    }

    /** CONFIG asks for front present; small updates switch the surface when they arrive. */
    fun setFront(on: Boolean) {
        if (released) return
        handler.post {
            if (released) return@post
            frontRequested = on
            if (!on && (frontWanted || frontActive || frontPending)) applyFront(false)
        }
    }

    /** Immediate present-mode switch, for the switch cost/look tests. */
    internal fun switchFront(on: Boolean, reason: String = "test") {
        if (released) return
        handler.post { if (!released) applyFront(on, reason) }
    }

    private fun applyFront(on: Boolean, reason: String = "config") {
        frontRequested = on
        if (on && frontWanted && frontActive) return
        if (!on && !frontWanted && !frontActive) return
        if (eglDisplay == EGL14.EGL_NO_DISPLAY || eglSurface == EGL14.EGL_NO_SURFACE) {
            frontWanted = on
            return
        }
        if (on) {
            if (FrontBuffer.cached() != true) {
                Log.w(TAG, "front requested but the device probe did not pass")
                frontWanted = false
                frontActive = false
                frontRequested = false
                return
            }
            frontWanted = true
            beginFrontSwitch(true, reason)
            frontPending = true
            frontSmallStreak = 0
            canvasFboValid = false
            // The first copy after the switch must fill the whole buffer, whatever the damage says.
            damage.addRect(0, 0, canvasW, canvasH)
            if (!ensureCanvasFbo()) {
                fallBackToQueue("canvas FBO unavailable")
                return
            }
        } else {
            frontWanted = false
            frontActive = false
            frontPending = false
            canvasFboValid = false
            FrontBuffer.apply(eglDisplay, eglSurface, false)
            beginFrontSwitch(false, reason)
            damage.addRect(0, 0, canvasW, canvasH)
        }
        requestRedraw()
    }

    private fun beginFrontSwitch(on: Boolean, reason: String) {
        frontSwitchStartNs = System.nanoTime()
        frontSwitchTarget = on
        frontSwitchReason = reason
        frontOffPending = !on
        Log.i(TAG, "front switch request on=$on reason=$reason at=$frontSwitchStartNs")
    }

    private fun endFrontSwitch(on: Boolean, renderBuffer: Int) {
        if (frontSwitchStartNs == 0L) return
        val dtUs = (System.nanoTime() - frontSwitchStartNs) / 1_000L
        Log.i(
            TAG,
            "front switch done on=$on reason=$frontSwitchReason mode=${if (on) "front" else "queue"} " +
                "renderBuffer=0x${Integer.toHexString(renderBuffer)} dtUs=$dtUs",
        )
        frontSwitchStartNs = 0L
        frontOffPending = false
    }

    /** After the first swap following setFront(true): did the surface really go single-buffered? */
    private fun confirmFront() {
        frontPending = false
        val renderBuffer = FrontBuffer.renderBuffer(eglDisplay, eglSurface)
        frontRenderBuffer = renderBuffer
        if (renderBuffer == EGL14.EGL_SINGLE_BUFFER) {
            // Auto-refresh during the switching swap can show an older picture a buffer still holds.
            if (!FrontBuffer.startAutoRefresh(eglDisplay, eglSurface)) {
                fallBackToQueue("auto-refresh failed")
                return
            }
            if (!frontActive) {
                frontActive = true
                Log.i(
                    TAG,
                    "front active: copy=$frontCopyMode surface=0x${Integer.toHexString(surfaceFormat)} " +
                        "eglConfig=$eglConfigId renderBuffer=0x${Integer.toHexString(renderBuffer)}",
                )
            }
            if (frontSwitchTarget) endFrontSwitch(true, renderBuffer)
        } else {
            fallBackToQueue("render buffer = 0x${Integer.toHexString(renderBuffer)}")
        }
    }

    /** Stays in queue mode and draws straight to the surface again, from a clean full picture. */
    private fun fallBackToQueue(reason: String, keepRequested: Boolean = false) {
        if (frontWanted || frontActive) Log.w(TAG, "front disabled: $reason")
        frontWanted = false
        frontRequested = keepRequested
        frontActive = false
        frontPending = false
        frontSmallStreak = 0
        canvasFboValid = false
        damage.addRect(0, 0, canvasW, canvasH)
        if (eglDisplay != EGL14.EGL_NO_DISPLAY && eglSurface != EGL14.EGL_NO_SURFACE) {
            FrontBuffer.apply(eglDisplay, eglSurface, false)
        }
        if (frontSwitchStartNs == 0L) beginFrontSwitch(false, reason) else {
            frontSwitchTarget = false
            frontOffPending = true
            frontSwitchReason = reason
        }
        requestRedraw()
    }

    private fun noteFenceTimeout() {
        val now = SystemClock.uptimeMillis()
        if (now - fenceWindowStartMs > FENCE_WINDOW_MS) {
            fenceWindowStartMs = now
            fenceTimeouts = 0
        }
        fenceTimeouts++
        if (!loggedFenceTimeout) {
            loggedFenceTimeout = true
            Log.w(TAG, "front GPU fence timed out after ${FENCE_WAIT_NS / 1_000_000} ms")
        }
        if (fenceTimeouts > FENCE_MAX_TIMEOUTS) {
            fenceTimeouts = 0
            handler.post { if (!released) fallBackToQueue("GPU fence timeouts") }
        }
    }

    private inner class FenceWaiter {
        private val lock = Object()
        private val jobs = ArrayDeque<FenceJob>()
        private var running = true

        private val thread = Thread({ loop() }, "sidetab-fence").apply {
            isDaemon = true
            start()
        }

        fun submit(sync: EGLSync, swapStartNs: Long, after: (Long) -> Unit) {
            synchronized(lock) {
                if (!running) return
                jobs.addLast(FenceJob(sync, swapStartNs, after))
                lock.notifyAll()
            }
        }

        fun stop() {
            synchronized(lock) {
                running = false
                for (job in jobs) EGL15.eglDestroySync(eglDisplay, job.sync)
                jobs.clear()
                lock.notifyAll()
            }
            try {
                thread.join(200)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
            }
        }

        private fun loop() {
            try {
                Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_DISPLAY)
            } catch (_: Throwable) {
            }
            while (true) {
                val job: FenceJob
                synchronized(lock) {
                    while (running && jobs.isEmpty()) lock.wait()
                    if (!running) return
                    job = jobs.removeFirst()
                }
                if (eglDisplay == EGL14.EGL_NO_DISPLAY) {
                    EGL15.eglDestroySync(eglDisplay, job.sync)
                    continue
                }
                val status = EGL15.eglClientWaitSync(
                    eglDisplay,
                    job.sync,
                    EGL15.EGL_SYNC_FLUSH_COMMANDS_BIT,
                    FENCE_WAIT_NS,
                )
                val doneUs = System.nanoTime() / 1000L
                EGL15.eglDestroySync(eglDisplay, job.sync)
                if (status == EGL15.EGL_TIMEOUT_EXPIRED) noteFenceTimeout()
                StageStats.add(StageStats.FRONT_GPU, doneUs - job.swapStartNs / 1000L)
                job.after(doneUs)
            }
        }
    }

    /** Coalesced: draws the current textures with no updateTexImage and no ack. */
    private fun requestRedraw() {
        if (released) return
        if (!redrawQueued.compareAndSet(false, true)) return
        handler.post(redrawRunnable)
    }

    /** Redraws every [STILL_FADE_STEP_MS] until no block is fading. */
    private fun scheduleFade() {
        if (fadeQueued) return
        fadeQueued = true
        handler.postDelayed(fadeRunnable, STILL_FADE_STEP_MS)
    }

    /**
     * Applies decoded entries in sequence order. A REGION is never subject to the upload cap, but
     * a STILL before it in sequence still waits for its turn, so order is preserved.
     */
    private fun applyQueuedStills(now: Long, videoDraw: Boolean) {
        val cap = if (videoDraw || waiting.isNotEmpty()) UPLOAD_BUSY_BYTES else UPLOAD_IDLE_BYTES
        var used = 0L
        while (true) {
            val entry = decoded.firstEntry() ?: break
            if (entry.key != nextSeq) break
            when (val value = entry.value) {
                is DecodedRegion -> {
                    decoded.remove(entry.key)
                    nextSeq++
                    applyRegion(value)
                    continue
                }
                Skipped -> {
                    decoded.remove(entry.key)
                    nextSeq++
                    continue
                }
                is DecodedStill -> {
                    val bitmap = value.bitmap
                    val cost = if (bitmap == null) 0L else bitmap.width.toLong() * bitmap.height * 4L
                    // Always make progress: one region can be larger than the whole cap.
                    if (used > 0L && used + cost > cap) break
                    decoded.remove(entry.key)
                    nextSeq++
                    if (bitmap == null) continue
                    applyStill(value, bitmap, now)
                    bitmap.recycle()
                    used += cost
                }
            }
        }
    }

    /** Uploads a REGION's copies and rectangles per rect and settles their blocks at once (§5.5). */
    private fun applyRegion(region: DecodedRegion) {
        val update = region.update
        val buffer = region.buffer
        if (update.copies.isNotEmpty() && applyCopies(update.copies)) {
            // §4.4 step 2: every touched block is region-owned, so a copy settles it like a rect.
            for (copy in update.copies) {
                val result = book.onStill(copy.dx, copy.dy, copy.width, copy.height, update.ptsUs)
                for (block in result.settle) settleBlockNow(block)
                for (block in result.clear) clearBlock(block)
                markRect(copy.dx, copy.dy, copy.width, copy.height)
            }
        }
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, stillTexture)
        GLES20.glPixelStorei(GLES20.GL_UNPACK_ALIGNMENT, 4)
        if (buffer != null) {
            val uploads = mergeVerticalUploads(update.rects, region.offsets)
            for (upload in uploads) {
                if (upload.x < 0 || upload.y < 0 || upload.x + upload.width > canvasW ||
                    upload.y + upload.height > canvasH
                ) {
                    continue
                }
                buffer.position(upload.offset)
                GLES20.glTexSubImage2D(
                    GLES20.GL_TEXTURE_2D,
                    0,
                    upload.x,
                    upload.y,
                    upload.width,
                    upload.height,
                    GLES20.GL_RGBA,
                    GLES20.GL_UNSIGNED_BYTE,
                    buffer,
                )
                glWork.addUpload(upload.width.toLong() * upload.height * 4L)
                val result = book.onStill(upload.x, upload.y, upload.width, upload.height, update.ptsUs)
                for (block in result.settle) settleBlockNow(block)
                for (block in result.clear) clearBlock(block)
                markRect(upload.x, upload.y, upload.width, upload.height)
            }
        }
        buffer?.let { regionBuffers.release(it) }
        regionShown.add(ShownRegion(update.ptsUs, region.decodeUs, region.onShown))
    }

    /**
     * Moves each copy's source pixels to its destination on the canvas texture with the GPU
     * (spec 04 §6). Snapshot semantics: pass 1 blits every source into the scratch texture at the
     * same place, pass 2 blits each scratch rect to its destination, so a copy never reads a
     * destination an earlier copy wrote. False when the GL side is unavailable: the copies are
     * skipped and the host is asked for a refresh.
     */
    private fun applyCopies(copies: List<RegionCopy>): Boolean {
        if (copyTargetsFailed) return copyUnavailable()
        val prog = copyProg ?: texProgram(COPY_FRAGMENT_SHADER).also { copyProg = it }
        if (prog == null) return copyUnavailable("the passthrough program did not build")
        if (!ensureCopyTargets()) return copyUnavailable("the scratch texture did not set up")
        val startedNs = System.nanoTime()
        GLES20.glDisable(GLES20.GL_BLEND)
        GLES20.glUseProgram(prog.id)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glUniform1i(prog.texture, 0)
        bindQuad(prog.position, prog.texCoord)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, copyScratchFbo)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, stillTexture)
        for (copy in copies) {
            drawCopyRect(prog, copy.sx, copy.sy, copy.sx, copy.sy, copy.width, copy.height)
        }
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, stillFbo)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, copyScratch)
        for (copy in copies) {
            drawCopyRect(prog, copy.sx, copy.sy, copy.dx, copy.dy, copy.width, copy.height)
        }
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0)
        GLES20.glViewport(0, 0, canvasW, canvasH)
        StageStats.add(StageStats.COPY, (System.nanoTime() - startedNs) / 1000L)
        return true
    }

    /** One pass-through blit: texture rect ([sx], [sy], [width], [height]) to ([dx], [dy]). */
    private fun drawCopyRect(
        prog: TexProgram,
        sx: Int,
        sy: Int,
        dx: Int,
        dy: Int,
        width: Int,
        height: Int,
    ) {
        // Texture row 0 is canvas row 0 on both sides of a copy, so neither the sampling nor the
        // placement flips Y (spec 04 §6).
        java.util.Arrays.fill(copyMatrix, 0f)
        copyMatrix[0] = width.toFloat() / canvasW
        copyMatrix[5] = height.toFloat() / canvasH
        copyMatrix[10] = 1f
        copyMatrix[12] = sx.toFloat() / canvasW
        copyMatrix[13] = sy.toFloat() / canvasH
        copyMatrix[15] = 1f
        GLES20.glUniformMatrix4fv(prog.texMatrix, 1, false, copyMatrix, 0)
        GLES20.glViewport(dx, dy, width, height)
        countDraw(dx, dy, width, height)
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
    }

    /** COPY ops cannot run on this GPU: log once, give up on them and ask for a refresh. */
    private fun copyUnavailable(reason: String? = null): Boolean {
        if (reason != null && !copyTargetsFailed) Log.w(TAG, "COPY ops unavailable: $reason")
        copyTargetsFailed = true
        onRegionError?.invoke()
        return false
    }

    private fun applyStill(still: DecodedStill, bitmap: Bitmap, now: Long) {
        val right = still.x + bitmap.width
        val bottom = still.y + bitmap.height
        if (still.x < 0 || still.y < 0 || right > canvasW || bottom > canvasH) {
            Log.w(TAG, "ignored STILL: rectangle outside the ${canvasW}x$canvasH picture")
            return
        }
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, stillTexture)
        GLES20.glPixelStorei(GLES20.GL_UNPACK_ALIGNMENT, 4)
        GLUtils.texSubImage2D(GLES20.GL_TEXTURE_2D, 0, still.x, still.y, bitmap)
        glWork.addUpload(bitmap.width.toLong() * bitmap.height * 4L)
        val result = book.onStill(still.x, still.y, bitmap.width, bitmap.height, still.ptsUs)
        for (index in result.settle) settleBlock(index, now)
        for (index in result.clear) clearBlock(index)
        markRect(still.x, still.y, bitmap.width, bitmap.height)
    }

    /** A still settles a block: instant on a tile, a fade where the scaled picture shows. */
    private fun settleBlock(index: Int, now: Long) {
        val region = regionAt(index)
        val scaledHere = regionSource(hasFrame[region], tilePts[region], hasScaled, scaledPts) != REGION_TILE
        if (scaledHere && stillFadeMs > 0L && mask[index].toInt() == 0) {
            if (fadeStart[index] == NO_FADE) fading++
            fadeStart[index] = now
        } else if (scaledHere && stillFadeMs > 0L && fadeStart[index] != NO_FADE) {
            // Already fading in: keep going from the current value.
        } else {
            stopFade(index)
            setMask(index, 255)
        }
        markBlock(index)
    }

    /** A REGION settles a block at once: the pixels are exact, so there is nothing to fade in. */
    private fun settleBlockNow(index: Int) {
        stopFade(index)
        setMask(index, 255)
        markBlock(index)
    }

    /** The block shows video again. A clear wins over a fade in progress. */
    private fun clearBlock(index: Int) {
        stopFade(index)
        setMask(index, 0)
        markBlock(index)
    }

    private fun setMask(index: Int, value: Int) {
        if ((mask[index].toInt() and 0xFF) == value) return
        mask[index] = value.toByte()
        maskDirty = true
    }

    private fun stopFade(index: Int) {
        if (fadeStart[index] == NO_FADE) return
        fadeStart[index] = NO_FADE
        if (fading > 0) fading--
    }

    private fun advanceFades(now: Long) {
        if (fading <= 0) return
        for (index in mask.indices) {
            val start = fadeStart[index]
            if (start == NO_FADE) continue
            val value = fadeValue(start, now, stillFadeMs)
            mask[index] = value.toByte()
            maskDirty = true
            markBlock(index)
            if (value >= 255) stopFade(index)
        }
    }

    private fun regionAt(blockIndex: Int): Int {
        if (!nativePresent) return 0
        val blockX = blockIndex % book.blocksX
        val blockY = blockIndex / book.blocksX
        val column = minOf(blockX * Protocol.BLOCK / tileWidth, tilesX - 1)
        val row = minOf(blockY * Protocol.BLOCK / tileHeight, tilesY - 1)
        return row * tilesX + column
    }

    private fun regionLeft(region: Int): Int = if (nativePresent) (region % tilesX) * tileWidth else 0

    private fun regionTop(region: Int): Int = if (nativePresent) (region / tilesX) * tileHeight else 0

    private fun regionWidth(region: Int): Int = if (nativePresent) tileWidth else canvasW

    private fun regionHeight(region: Int): Int = if (nativePresent) tileHeight else canvasH

    /**
     * Composes [rects] into [target] (the canvas FBO, or 0 for the direct fallback). A null list
     * means the whole canvas. Each rectangle is cleared, then base and stills are drawn inside the
     * same scissor; pixels outside the rectangles stay untouched.
     */
    private fun composeRects(rects: RectList?, target: Int) {
        if (rects != null && rects.size == 0) return
        GLES20.glDisable(GLES20.GL_BLEND)
        GLES20.glDisable(GLES20.GL_SCISSOR_TEST)
        scissorOn = false
        if (target != 0) GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, target)
        if (catmull && needsUpscale(rects)) prepareUpscale(target)
        GLES20.glViewport(0, 0, canvasW, canvasH)
        GLES20.glClearColor(0f, 0f, 0f, 1f)
        if (rects == null) {
            // Full redraw keeps the pre-damage path: no scissor state around the full clear.
            glWork.addClear(canvasW.toLong() * canvasH)
            GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
            drawBaseRegions()
            drawStill()
            return
        }
        GLES20.glEnable(GLES20.GL_SCISSOR_TEST)
        for (index in 0 until rects.size) {
            composeOneRect(rects.x(index), rects.y(index), rects.width(index), rects.height(index))
        }
        GLES20.glDisable(GLES20.GL_SCISSOR_TEST)
        scissorOn = false
    }

    private fun composeOneRect(x: Int, y: Int, width: Int, height: Int) {
        val bottom = canvasH - (y + height)
        GLES20.glScissor(x, bottom, width, height)
        scissorOn = true
        scissorLeft = x
        scissorBottom = bottom
        scissorWidth = width
        scissorHeight = height
        glWork.addClear(width.toLong() * height)
        GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
        drawBaseRegions()
        drawStill()
    }

    private fun drawBaseRegions() {
        GLES20.glDisable(GLES20.GL_BLEND)
        GLES20.glViewport(0, 0, canvasW, canvasH)
        for (region in 0 until regionCount) {
            val left = regionLeft(region)
            val height = regionHeight(region)
            // GL's origin is bottom-left; regions count their rows from the top.
            val bottom = canvasH - (regionTop(region) + height)
            val width = regionWidth(region)
            if (!intersectsScissor(left, bottom, width, height)) continue
            when (regionSource(hasFrame[region], tilePts[region], hasScaled, scaledPts)) {
                REGION_TILE -> drawTile(region, left, bottom, width, height)
                REGION_SCALED -> drawScaledRegion(left, bottom, width, height)
            }
        }
    }

    private fun needsUpscale(rects: RectList?): Boolean {
        if (!catmull || !hasScaled || scaledWidth <= 0 || scaledHeight <= 0) return false
        if (fboReady && fboWidth == scaledWidth && fboHeight == scaledHeight && fboScaledPts == scaledPts) {
            return false
        }
        if (rects == null) return true
        for (region in 0 until regionCount) {
            if (regionSource(hasFrame[region], tilePts[region], hasScaled, scaledPts) != REGION_SCALED) continue
            val rx = regionLeft(region)
            val ry = regionTop(region)
            val rw = regionWidth(region)
            val rh = regionHeight(region)
            for (index in 0 until rects.size) {
                val x = rects.x(index)
                val y = rects.y(index)
                if (x < rx + rw && rx < x + rects.width(index) &&
                    y < ry + rh && ry < y + rects.height(index)
                ) {
                    return true
                }
            }
        }
        return false
    }

    private fun drawTile(region: Int, left: Int, bottom: Int, width: Int, height: Int) {
        val prog = extProg ?: return
        val st = tileSurfaceTextures[region] ?: return
        st.getTransformMatrix(texMatrix)
        GLES20.glUseProgram(prog.id)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glUniform1i(prog.texture, 0)
        GLES20.glUniformMatrix4fv(prog.texMatrix, 1, false, texMatrix, 0)
        bindQuad(prog.position, prog.texCoord)
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, tileTextures[region])
        GLES20.glViewport(left, bottom, width, height)
        countDraw(left, bottom, width, height)
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
    }

    private fun drawScaledRegion(left: Int, bottom: Int, width: Int, height: Int) {
        if (catmull && fboReady) {
            drawCatmullRegion(left, bottom, width, height)
            return
        }
        // The Catmull pass could not set its FBO up: smooth samples beat nearest ones there.
        if (catmull && !upscaleFallback) {
            upscaleFallback = true
            GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, scaledTexture)
            GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR)
            GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR)
        }
        val prog = extProg ?: return
        val st = scaledSurfaceTexture ?: return
        st.getTransformMatrix(texMatrix)
        setTexRect(left, bottom, width, height)
        multiply(combinedMatrix, texMatrix, rectMatrix)
        GLES20.glUseProgram(prog.id)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glUniform1i(prog.texture, 0)
        GLES20.glUniformMatrix4fv(prog.texMatrix, 1, false, combinedMatrix, 0)
        bindQuad(prog.position, prog.texCoord)
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, scaledTexture)
        GLES20.glViewport(left, bottom, width, height)
        countDraw(left, bottom, width, height)
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
    }

    /** Pass A: the scaled frame, 1:1, into an RGBA FBO of its own size. Restores [target]. */
    private fun prepareUpscale(target: Int) {
        val prog = fboProg ?: return
        val st = scaledSurfaceTexture ?: return
        if (!ensureFbo(scaledWidth, scaledHeight)) {
            GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, target)
            return
        }
        GLES20.glDisable(GLES20.GL_SCISSOR_TEST)
        scissorOn = false
        st.getTransformMatrix(texMatrix)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, fbo)
        GLES20.glViewport(0, 0, fboWidth, fboHeight)
        GLES20.glUseProgram(prog.id)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glUniform1i(prog.texture, 0)
        GLES20.glUniformMatrix4fv(prog.texMatrix, 1, false, texMatrix, 0)
        bindQuad(prog.position, prog.texCoord)
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, scaledTexture)
        glWork.addDraw(fboWidth.toLong() * fboHeight)
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, target)
        fboReady = true
        fboScaledPts = scaledPts
    }

    /** Pass B: the 5-tap Catmull-Rom upscale of the FBO into the region. */
    private fun drawCatmullRegion(left: Int, bottom: Int, width: Int, height: Int) {
        val prog = catmullProg ?: return
        setTexRect(left, bottom, width, height)
        GLES20.glUseProgram(prog.id)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glUniform1i(prog.texture, 0)
        GLES20.glUniformMatrix4fv(prog.texMatrix, 1, false, rectMatrix, 0)
        GLES20.glUniform2f(prog.texel, fboWidth.toFloat(), fboHeight.toFloat())
        bindQuad(prog.position, prog.texCoord)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, fboTexture)
        GLES20.glViewport(left, bottom, width, height)
        countDraw(left, bottom, width, height)
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
    }

    private fun drawStill() {
        val prog = stillProg ?: return
        if (!maskHasBytes()) return
        GLES20.glViewport(0, 0, canvasW, canvasH)
        GLES20.glUseProgram(prog.id)
        GLES20.glEnable(GLES20.GL_BLEND)
        GLES20.glBlendFunc(GLES20.GL_SRC_ALPHA, GLES20.GL_ONE_MINUS_SRC_ALPHA)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, stillTexture)
        GLES20.glUniform1i(prog.still, 0)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE1)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, maskTexture)
        GLES20.glUniform1i(prog.mask, 1)
        GLES20.glUniform2f(prog.canvas, canvasW.toFloat(), canvasH.toFloat())
        GLES20.glUniform2f(prog.blocks, book.blocksX.toFloat(), book.blocksY.toFloat())
        bindQuad(prog.position, -1)
        countDraw(0, 0, canvasW, canvasH)
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
        GLES20.glDisable(GLES20.GL_BLEND)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
    }

    private fun countDraw(left: Int, bottom: Int, width: Int, height: Int) {
        val area = if (!scissorOn) {
            width.toLong() * height
        } else {
            val x0 = maxOf(left, scissorLeft)
            val y0 = maxOf(bottom, scissorBottom)
            val x1 = minOf(left + width, scissorLeft + scissorWidth)
            val y1 = minOf(bottom + height, scissorBottom + scissorHeight)
            if (x1 > x0 && y1 > y0) (x1 - x0).toLong() * (y1 - y0) else 0L
        }
        glWork.addDraw(area)
    }

    private fun intersectsScissor(left: Int, bottom: Int, width: Int, height: Int): Boolean {
        if (!scissorOn) return true
        return left < scissorLeft + scissorWidth && scissorLeft < left + width &&
            bottom < scissorBottom + scissorHeight && scissorBottom < bottom + height
    }

    private fun maskHasBytes(): Boolean {
        for (value in mask) if (value.toInt() != 0) return true
        return false
    }

    private fun uploadMask() {
        val buffer = maskBuffer ?: return
        val blocksX = book.blocksX
        val blocksY = book.blocksY
        if (blocksX <= 0 || blocksY <= 0) return
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, maskTexture)
        GLES20.glPixelStorei(GLES20.GL_UNPACK_ALIGNMENT, 1)
        buffer.position(0)
        buffer.put(mask, 0, mask.size)
        buffer.position(0)
        GLES20.glTexSubImage2D(
            GLES20.GL_TEXTURE_2D,
            0,
            0,
            0,
            blocksX,
            blocksY,
            GLES20.GL_LUMINANCE,
            GLES20.GL_UNSIGNED_BYTE,
            buffer,
        )
        glWork.addUpload(blocksX.toLong() * blocksY)
        GLES20.glPixelStorei(GLES20.GL_UNPACK_ALIGNMENT, 4)
    }

    private fun ensureFbo(width: Int, height: Int): Boolean {
        if (fbo != 0 && fboWidth == width && fboHeight == height) return true
        deleteFbo()
        val texture = IntArray(1)
        GLES20.glGenTextures(1, texture, 0)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, texture[0])
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexImage2D(
            GLES20.GL_TEXTURE_2D,
            0,
            GLES20.GL_RGBA,
            width,
            height,
            0,
            GLES20.GL_RGBA,
            GLES20.GL_UNSIGNED_BYTE,
            null as Buffer?,
        )
        val target = IntArray(1)
        GLES20.glGenFramebuffers(1, target, 0)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, target[0])
        GLES20.glFramebufferTexture2D(
            GLES20.GL_FRAMEBUFFER,
            GLES20.GL_COLOR_ATTACHMENT0,
            GLES20.GL_TEXTURE_2D,
            texture[0],
            0,
        )
        val status = GLES20.glCheckFramebufferStatus(GLES20.GL_FRAMEBUFFER)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0)
        if (status != GLES20.GL_FRAMEBUFFER_COMPLETE) {
            Log.w(TAG, "upscale FBO incomplete: 0x${Integer.toHexString(status)}")
            GLES20.glDeleteFramebuffers(1, target, 0)
            GLES20.glDeleteTextures(1, texture, 0)
            return false
        }
        fbo = target[0]
        fboTexture = texture[0]
        fboWidth = width
        fboHeight = height
        return true
    }

    private fun deleteFbo() {
        if (fbo != 0) GLES20.glDeleteFramebuffers(1, intArrayOf(fbo), 0)
        if (fboTexture != 0) GLES20.glDeleteTextures(1, intArrayOf(fboTexture), 0)
        fbo = 0
        fboTexture = 0
        fboWidth = 0
        fboHeight = 0
        fboReady = false
        fboScaledPts = NONE
    }

    /** Makes the copy scratch texture and its two FBOs once (spec 04 §6). */
    private fun ensureCopyTargets(): Boolean {
        if (copyScratchFbo != 0 && stillFbo != 0) return true
        if (stillTexture == 0) return false
        val texture = IntArray(1)
        GLES20.glGenTextures(1, texture, 0)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, texture[0])
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexImage2D(
            GLES20.GL_TEXTURE_2D,
            0,
            GLES20.GL_RGBA,
            canvasW,
            canvasH,
            0,
            GLES20.GL_RGBA,
            GLES20.GL_UNSIGNED_BYTE,
            null as Buffer?,
        )
        val targets = IntArray(2)
        GLES20.glGenFramebuffers(2, targets, 0)
        val ok = attachFbo(targets[0], texture[0]) && attachFbo(targets[1], stillTexture)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0)
        if (!ok) {
            GLES20.glDeleteFramebuffers(2, targets, 0)
            GLES20.glDeleteTextures(1, texture, 0)
            return false
        }
        copyScratch = texture[0]
        copyScratchFbo = targets[0]
        stillFbo = targets[1]
        return true
    }

    private fun attachFbo(fbo: Int, texture: Int): Boolean {
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, fbo)
        GLES20.glFramebufferTexture2D(
            GLES20.GL_FRAMEBUFFER,
            GLES20.GL_COLOR_ATTACHMENT0,
            GLES20.GL_TEXTURE_2D,
            texture,
            0,
        )
        return GLES20.glCheckFramebufferStatus(GLES20.GL_FRAMEBUFFER) == GLES20.GL_FRAMEBUFFER_COMPLETE
    }

    private fun deleteCopyTargets() {
        if (copyScratchFbo != 0 || stillFbo != 0) {
            GLES20.glDeleteFramebuffers(2, intArrayOf(copyScratchFbo, stillFbo), 0)
        }
        if (copyScratch != 0) GLES20.glDeleteTextures(1, intArrayOf(copyScratch), 0)
        copyScratch = 0
        copyScratchFbo = 0
        stillFbo = 0
    }

    /**
     * Copies the canvas offscreen texture to the output surface, one scissored full-canvas quad
     * per rectangle. Whole rects only: a torn copy can mix the previous and the next exact picture
     * inside a damaged rect for one refresh, never a half-drawn one (§1, §5.2).
     */
    private fun copyCanvas(full: Boolean, rects: RectList?, target: Int) {
        val prog = copyProg ?: return
        if (!full && (rects == null || rects.size == 0)) return
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, target)
        GLES20.glViewport(0, 0, canvasW, canvasH)
        GLES20.glEnable(GLES20.GL_SCISSOR_TEST)
        GLES20.glUseProgram(prog.id)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glUniform1i(prog.texture, 0)
        GLES20.glUniformMatrix4fv(prog.texMatrix, 1, false, IDENTITY, 0)
        bindQuad(prog.position, prog.texCoord)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, canvasFboTexture)
        if (full) {
            GLES20.glScissor(0, 0, canvasW, canvasH)
            scissorOn = true
            scissorLeft = 0
            scissorBottom = 0
            scissorWidth = canvasW
            scissorHeight = canvasH
            countDraw(0, 0, canvasW, canvasH)
            GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
        } else {
            val list = rects ?: return
            for (index in 0 until list.size) {
                val x = list.x(index)
                val y = list.y(index)
                val width = list.width(index)
                val height = list.height(index)
                // GL's origin is bottom-left; damage rects count their rows from the top.
                val bottom = canvasH - (y + height)
                GLES20.glScissor(x, bottom, width, height)
                scissorOn = true
                scissorLeft = x
                scissorBottom = bottom
                scissorWidth = width
                scissorHeight = height
                countDraw(x, bottom, width, height)
                GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
            }
        }
        GLES20.glDisable(GLES20.GL_SCISSOR_TEST)
        scissorOn = false
        GLES20.glFlush()
    }

    private fun ensureCanvasFbo(): Boolean {
        if (canvasFbo != 0) return true
        if (copyProg == null) return false
        val texture = IntArray(1)
        GLES20.glGenTextures(1, texture, 0)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, texture[0])
        // Copied 1:1, so nearest sampling is exact.
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexImage2D(
            GLES20.GL_TEXTURE_2D,
            0,
            GLES20.GL_RGBA,
            canvasW,
            canvasH,
            0,
            GLES20.GL_RGBA,
            GLES20.GL_UNSIGNED_BYTE,
            null as Buffer?,
        )
        val target = IntArray(1)
        GLES20.glGenFramebuffers(1, target, 0)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, target[0])
        GLES20.glFramebufferTexture2D(
            GLES20.GL_FRAMEBUFFER,
            GLES20.GL_COLOR_ATTACHMENT0,
            GLES20.GL_TEXTURE_2D,
            texture[0],
            0,
        )
        val status = GLES20.glCheckFramebufferStatus(GLES20.GL_FRAMEBUFFER)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0)
        if (status != GLES20.GL_FRAMEBUFFER_COMPLETE) {
            Log.w(TAG, "canvas FBO incomplete: 0x${Integer.toHexString(status)}")
            GLES20.glDeleteFramebuffers(1, target, 0)
            GLES20.glDeleteTextures(1, texture, 0)
            return false
        }
        canvasFbo = target[0]
        canvasFboTexture = texture[0]
        canvasFboValid = false
        damage.addRect(0, 0, canvasW, canvasH)
        return true
    }

    private fun deleteCanvasFbo() {
        if (canvasFbo != 0) GLES20.glDeleteFramebuffers(1, intArrayOf(canvasFbo), 0)
        if (canvasFboTexture != 0) GLES20.glDeleteTextures(1, intArrayOf(canvasFboTexture), 0)
        canvasFbo = 0
        canvasFboTexture = 0
        canvasFboValid = false
    }

    private fun ensureTestOutputFbo(): Boolean {
        if (testOutputFbo != 0) return true
        val texture = IntArray(1)
        GLES20.glGenTextures(1, texture, 0)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, texture[0])
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexImage2D(
            GLES20.GL_TEXTURE_2D,
            0,
            GLES20.GL_RGBA,
            canvasW,
            canvasH,
            0,
            GLES20.GL_RGBA,
            GLES20.GL_UNSIGNED_BYTE,
            null as Buffer?,
        )
        val targets = IntArray(1)
        GLES20.glGenFramebuffers(1, targets, 0)
        val ok = attachFbo(targets[0], texture[0])
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0)
        if (!ok) {
            GLES20.glDeleteFramebuffers(1, targets, 0)
            GLES20.glDeleteTextures(1, texture, 0)
            return false
        }
        testOutputFbo = targets[0]
        testOutputTexture = texture[0]
        return true
    }

    private fun deleteTestOutputFbo() {
        if (testOutputFbo != 0) GLES20.glDeleteFramebuffers(1, intArrayOf(testOutputFbo), 0)
        if (testOutputTexture != 0) GLES20.glDeleteTextures(1, intArrayOf(testOutputTexture), 0)
        testOutputFbo = 0
        testOutputTexture = 0
    }

    // --- replay test hooks (not used by the streaming path) ---

    internal fun replayAwaitIdle(timeoutMs: Long = 2_000L): Boolean {
        val latch = CountDownLatch(1)
        var idle = false
        val deadline = SystemClock.uptimeMillis() + timeoutMs
        fun check() {
            if (released) {
                idle = true
                latch.countDown()
                return
            }
            val quiet = pendingDecode.get() == 0 && waiting.isEmpty() && decoded.isEmpty() &&
                !redrawQueued.get() && !fadeQueued && fading == 0 && !burstRedrawQueued.get() &&
                !book.hasPending
            if (quiet || SystemClock.uptimeMillis() >= deadline) {
                idle = quiet
                latch.countDown()
                return
            }
            handler.postDelayed({ check() }, 2L)
        }
        handler.post { check() }
        latch.await(timeoutMs + 1000L, TimeUnit.MILLISECONDS)
        return idle
    }

    internal fun replayReadOutput(): ByteArray? {
        val latch = CountDownLatch(1)
        var result: ByteArray? = null
        handler.post {
            if (!released && testOutputFbo != 0) {
                GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, testOutputFbo)
                val buffer = ByteBuffer.allocateDirect(canvasW * canvasH * 4).order(ByteOrder.nativeOrder())
                GLES20.glReadPixels(0, 0, canvasW, canvasH, GLES20.GL_RGBA, GLES20.GL_UNSIGNED_BYTE, buffer)
                val out = ByteArray(canvasW * canvasH * 4)
                buffer.position(0)
                buffer.get(out)
                result = out
                GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0)
            }
            latch.countDown()
        }
        latch.await(2_000L, TimeUnit.MILLISECONDS)
        return result
    }

    internal fun replayGlWork(): GlWork.Snapshot {
        val latch = CountDownLatch(1)
        var result: GlWork.Snapshot? = null
        handler.post {
            result = glWork.snapshot()
            glWork.clearAll()
            latch.countDown()
        }
        latch.await(1_000L, TimeUnit.MILLISECONDS)
        return result ?: glWork.snapshot()
    }

    internal fun replayResetGlWork() {
        val latch = CountDownLatch(1)
        handler.post {
            glWork.clearAll()
            latch.countDown()
        }
        latch.await(1_000L, TimeUnit.MILLISECONDS)
    }

    internal fun replaySetFullRedraw(on: Boolean) {
        val latch = CountDownLatch(1)
        handler.post {
            forceFullRedraw = on
            latch.countDown()
        }
        latch.await(1_000L, TimeUnit.MILLISECONDS)
    }

    /** [left], [bottom], [width], [height] as a canvas fraction, for the scaled sampling. */
    private fun setTexRect(left: Int, bottom: Int, width: Int, height: Int) {
        java.util.Arrays.fill(rectMatrix, 0f)
        rectMatrix[0] = width.toFloat() / canvasW
        rectMatrix[5] = height.toFloat() / canvasH
        rectMatrix[10] = 1f
        rectMatrix[12] = left.toFloat() / canvasW
        rectMatrix[13] = bottom.toFloat() / canvasH
        rectMatrix[15] = 1f
    }

    /** Column-major [out] = [a] * [b]. */
    private fun multiply(out: FloatArray, a: FloatArray, b: FloatArray) {
        for (column in 0 until 4) {
            for (row in 0 until 4) {
                var sum = 0f
                for (k in 0 until 4) sum += a[k * 4 + row] * b[column * 4 + k]
                out[column * 4 + row] = sum
            }
        }
    }

    private fun bindQuad(positionLoc: Int, texCoordLoc: Int) {
        quad.position(0)
        GLES20.glVertexAttribPointer(positionLoc, 2, GLES20.GL_FLOAT, false, 16, quad)
        GLES20.glEnableVertexAttribArray(positionLoc)
        if (texCoordLoc < 0) return
        quad.position(2)
        GLES20.glVertexAttribPointer(texCoordLoc, 2, GLES20.GL_FLOAT, false, 16, quad)
        GLES20.glEnableVertexAttribArray(texCoordLoc)
    }

    private fun resetBook() {
        book.reset(canvasW, canvasH)
        val blocks = book.blocksX * book.blocksY
        mask = ByteArray(blocks)
        maskBuffer = ByteBuffer.allocateDirect(blocks).order(ByteOrder.nativeOrder())
        fadeStart = LongArray(blocks) { NO_FADE }
        fading = 0
        maskDirty = true
    }

    private fun setUp(output: Surface, scaledMaxW: Int, scaledMaxH: Int): Boolean {
        eglDisplay = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
        if (eglDisplay == EGL14.EGL_NO_DISPLAY) return false
        val version = IntArray(2)
        if (!EGL14.eglInitialize(eglDisplay, version, 0, version, 1)) return false
        val attribs = intArrayOf(
            EGL14.EGL_RED_SIZE, 8,
            EGL14.EGL_GREEN_SIZE, 8,
            EGL14.EGL_BLUE_SIZE, 8,
            EGL14.EGL_ALPHA_SIZE, 0,
            EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
            // A mutable render buffer config is harmless while queueing, so one config serves both
            // modes and switching never recreates the context (spec 02 §5.1).
            EGL14.EGL_SURFACE_TYPE,
            EGL14.EGL_WINDOW_BIT or
                (if (FrontBuffer.cached() == true) FrontBuffer.MUTABLE_RENDER_BUFFER_BIT else 0),
            EGL14.EGL_NONE,
        )
        val configs = arrayOfNulls<EGLConfig>(1)
        val count = IntArray(1)
        if (!EGL14.eglChooseConfig(eglDisplay, attribs, 0, configs, 0, 1, count, 0) || count[0] < 1) return false
        val config = configs[0] ?: return false
        eglContext = EGL14.eglCreateContext(
            eglDisplay,
            config,
            EGL14.EGL_NO_CONTEXT,
            intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE),
            0,
        )
        if (eglContext == EGL14.EGL_NO_CONTEXT) return false
        eglSurface = EGL14.eglCreateWindowSurface(eglDisplay, config, output, intArrayOf(EGL14.EGL_NONE), 0)
        if (eglSurface == EGL14.EGL_NO_SURFACE) return false
        if (!EGL14.eglMakeCurrent(eglDisplay, eglSurface, eglSurface, eglContext)) return false
        // Never wait for vsync in eglSwapBuffers: SurfaceFlinger latches the newest buffer.
        EGL14.eglSwapInterval(eglDisplay, 0)
        // A compositor that died in front mode can leave shared-buffer and auto-refresh on this
        // window; reset both (the render-buffer half applies at the first swap) (spec 06 R4c).
        if (FrontBuffer.cached() == true) {
            val applied = FrontBuffer.apply(eglDisplay, eglSurface, false)
            val renderBuffer = FrontBuffer.renderBuffer(eglDisplay, eglSurface)
            val autoRefresh = FrontBuffer.autoRefresh(eglDisplay, eglSurface)
            Log.i(
                TAG,
                "front setup reset applied=$applied renderBuffer=0x${Integer.toHexString(renderBuffer)} " +
                    "autoRefresh=${autoRefresh ?: "unknown"}",
            )
        }
        eglConfigId = FrontBuffer.configId(eglDisplay, eglContext)

        val maxTexture = IntArray(1)
        GLES20.glGetIntegerv(GLES20.GL_MAX_TEXTURE_SIZE, maxTexture, 0)
        if (maxTexture[0] < maxOf(canvasW, canvasH)) {
            Log.w(TAG, "canvas ${canvasW}x$canvasH exceeds GL_MAX_TEXTURE_SIZE ${maxTexture[0]}")
            return false
        }

        extProg = texProgram(EXT_FRAGMENT_SHADER) ?: return false
        stillProg = stillProgram() ?: return false
        if (catmull) {
            fboProg = texProgram(EXT_FRAGMENT_SHADER) ?: return false
            catmullProg = texProgram(CATMULL_FRAGMENT_SHADER) ?: return false
        }
        // The canvas FBO copy runs in both present modes; the fence waiter is front-only.
        copyProg = texProgram(COPY_FRAGMENT_SHADER) ?: return false
        if (FrontBuffer.cached() == true) fenceWaiter = FenceWaiter()

        if (nativePresent) {
            GLES20.glGenTextures(tileCount, tileTextures, 0)
            for (tile in 0 until tileCount) {
                GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, tileTextures[tile])
                // Tiles are drawn 1:1, so nearest sampling is exact.
                GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_NEAREST)
                GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_NEAREST)
                GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
                GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
                val st = SurfaceTexture(tileTextures[tile])
                st.setDefaultBufferSize(tileWidth, tileHeight)
                st.setOnFrameAvailableListener({ onTileFrameAvailable(tile) }, handler)
                tileSurfaceTextures[tile] = st
                tileSurfaceList[tile] = Surface(st)
            }
        }

        val ids = IntArray(1)
        GLES20.glGenTextures(1, ids, 0)
        scaledTexture = ids[0]
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, scaledTexture)
        // The scaled picture is enlarged, so it is smoothed unless the Catmull pass does it.
        val filter = if (catmull) GLES20.GL_NEAREST else GLES20.GL_LINEAR
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MIN_FILTER, filter)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MAG_FILTER, filter)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
        val scaled = SurfaceTexture(scaledTexture)
        if (scaledMaxW > 0 && scaledMaxH > 0) scaled.setDefaultBufferSize(scaledMaxW, scaledMaxH)
        scaled.setOnFrameAvailableListener({ onScaledFrameAvailable() }, handler)
        scaledSurfaceTexture = scaled
        scaledSurfaceRef = Surface(scaled)

        GLES20.glGenTextures(1, ids, 0)
        stillTexture = ids[0]
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, stillTexture)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexImage2D(
            GLES20.GL_TEXTURE_2D,
            0,
            GLES20.GL_RGBA,
            canvasW,
            canvasH,
            0,
            GLES20.GL_RGBA,
            GLES20.GL_UNSIGNED_BYTE,
            null as Buffer?,
        )

        resetBook()
        GLES20.glGenTextures(1, ids, 0)
        maskTexture = ids[0]
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, maskTexture)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glPixelStorei(GLES20.GL_UNPACK_ALIGNMENT, 1)
        GLES20.glTexImage2D(
            GLES20.GL_TEXTURE_2D,
            0,
            GLES20.GL_LUMINANCE,
            book.blocksX,
            book.blocksY,
            0,
            GLES20.GL_LUMINANCE,
            GLES20.GL_UNSIGNED_BYTE,
            maskBuffer,
        )
        GLES20.glPixelStorei(GLES20.GL_UNPACK_ALIGNMENT, 4)
        maskDirty = false

        GLES20.glDisable(GLES20.GL_DEPTH_TEST)
        GLES20.glDisable(GLES20.GL_BLEND)
        GLES20.glDisable(GLES20.GL_DITHER)
        GLES20.glViewport(0, 0, canvasW, canvasH)
        GLES20.glClearColor(0f, 0f, 0f, 1f)
        GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
        if (testOutput) {
            if (!ensureCanvasFbo()) return false
            if (!ensureTestOutputFbo()) return false
            damage.addRect(0, 0, canvasW, canvasH)
        }
        EGL14.eglSwapBuffers(eglDisplay, eglSurface)
        if (forceFront && frontWanted) applyFront(true)
        glWork.clearAll()
        return true
    }

    private fun texProgram(fragment: String): TexProgram? {
        val id = buildProgram(VERTEX_SHADER, fragment)
        if (id == 0) return null
        return TexProgram(
            id = id,
            position = GLES20.glGetAttribLocation(id, "aPosition"),
            texCoord = GLES20.glGetAttribLocation(id, "aTexCoord"),
            texMatrix = GLES20.glGetUniformLocation(id, "uTexMatrix"),
            texture = GLES20.glGetUniformLocation(id, "uTexture"),
            texel = GLES20.glGetUniformLocation(id, "uTexel"),
        )
    }

    private fun stillProgram(): StillProgram? {
        val id = buildProgram(STILL_VERTEX_SHADER, STILL_FRAGMENT_SHADER)
        if (id == 0) return null
        return StillProgram(
            id = id,
            position = GLES20.glGetAttribLocation(id, "aPosition"),
            still = GLES20.glGetUniformLocation(id, "uStill"),
            mask = GLES20.glGetUniformLocation(id, "uMask"),
            canvas = GLES20.glGetUniformLocation(id, "uCanvas"),
            blocks = GLES20.glGetUniformLocation(id, "uBlocks"),
        )
    }

    private fun deleteGl() {
        if (tileTextures.any { it != 0 }) GLES20.glDeleteTextures(tileCount, tileTextures, 0)
        if (scaledTexture != 0) GLES20.glDeleteTextures(1, intArrayOf(scaledTexture), 0)
        if (stillTexture != 0) GLES20.glDeleteTextures(1, intArrayOf(stillTexture), 0)
        if (maskTexture != 0) GLES20.glDeleteTextures(1, intArrayOf(maskTexture), 0)
        deleteFbo()
        deleteCopyTargets()
        deleteCanvasFbo()
        deleteTestOutputFbo()
        extProg?.let { GLES20.glDeleteProgram(it.id) }
        fboProg?.let { GLES20.glDeleteProgram(it.id) }
        catmullProg?.let { GLES20.glDeleteProgram(it.id) }
        stillProg?.let { GLES20.glDeleteProgram(it.id) }
        copyProg?.let { GLES20.glDeleteProgram(it.id) }
        scaledTexture = 0
        stillTexture = 0
        maskTexture = 0
        extProg = null
        fboProg = null
        catmullProg = null
        stillProg = null
        copyProg = null
    }

    private fun buildProgram(vertex: String, fragment: String): Int {
        fun compile(type: Int, source: String): Int {
            val shader = GLES20.glCreateShader(type)
            GLES20.glShaderSource(shader, source)
            GLES20.glCompileShader(shader)
            val ok = IntArray(1)
            GLES20.glGetShaderiv(shader, GLES20.GL_COMPILE_STATUS, ok, 0)
            if (ok[0] == 0) {
                Log.w(TAG, "shader: ${GLES20.glGetShaderInfoLog(shader)}")
                GLES20.glDeleteShader(shader)
                return 0
            }
            return shader
        }
        val vs = compile(GLES20.GL_VERTEX_SHADER, vertex)
        val fs = compile(GLES20.GL_FRAGMENT_SHADER, fragment)
        if (vs == 0 || fs == 0) return 0
        val prog = GLES20.glCreateProgram()
        GLES20.glAttachShader(prog, vs)
        GLES20.glAttachShader(prog, fs)
        GLES20.glLinkProgram(prog)
        val ok = IntArray(1)
        GLES20.glGetProgramiv(prog, GLES20.GL_LINK_STATUS, ok, 0)
        if (ok[0] == 0) {
            Log.w(TAG, "program: ${GLES20.glGetProgramInfoLog(prog)}")
            return 0
        }
        return prog
    }

    private fun decodeStill(still: StillRegion): Bitmap? {
        // A tiny PNG can declare a huge size; check the header's size before BitmapFactory allocates it.
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        try {
            BitmapFactory.decodeByteArray(still.png, 0, still.png.size, bounds)
        } catch (t: Throwable) {
            Log.w(TAG, "ignored STILL: the PNG header did not decode")
            return null
        }
        if (bounds.outWidth != still.width || bounds.outHeight != still.height) {
            Log.w(
                TAG,
                "ignored STILL: PNG declares ${bounds.outWidth}x${bounds.outHeight}, " +
                    "expected ${still.width}x${still.height}",
            )
            return null
        }
        // Not premultiplied, so the alpha channel never darkens the RGB values, and mutable so
        // the alpha can be forced to 255. The protocol says alpha is ignored.
        val options = BitmapFactory.Options().apply {
            inPreferredConfig = Bitmap.Config.ARGB_8888
            inPremultiplied = false
            inScaled = false
            inMutable = true
        }
        val decoded = try {
            BitmapFactory.decodeByteArray(still.png, 0, still.png.size, options)
        } catch (t: Throwable) {
            null
        }
        if (decoded == null) {
            Log.w(TAG, "ignored STILL: the PNG did not decode")
            return null
        }
        if (decoded.width != still.width || decoded.height != still.height) {
            Log.w(
                TAG,
                "ignored STILL: PNG is ${decoded.width}x${decoded.height}, " +
                    "expected ${still.width}x${still.height}",
            )
            decoded.recycle()
            return null
        }
        if (decoded.hasAlpha()) makeOpaque(decoded)
        // Every alpha byte is 255 by now; the texture upload reads them as opaque.
        decoded.setHasAlpha(false)
        return decoded
    }

    /** Writes 255 into every alpha byte while keeping the RGB values. */
    private fun makeOpaque(bitmap: Bitmap) {
        val width = bitmap.width
        val height = bitmap.height
        val count = width * height
        val pixels = IntArray(count)
        bitmap.getPixels(pixels, 0, width, 0, 0, width, height)
        var changed = false
        for (index in 0 until count) {
            val value = pixels[index]
            if (value ushr 24 != 0xFF) {
                pixels[index] = value or OPAQUE
                changed = true
            }
        }
        if (changed) bitmap.setPixels(pixels, 0, width, 0, 0, width, height)
    }

    companion object {
        private const val TAG = "Sidetab"

        /** Longest a submission waits for its sources' frames before it is drawn as is. */
        private const val FRAME_WAIT_MS = 8L
        private const val RELEASE_WAIT_MS = 1000L
        private const val SETUP_WAIT_MS = 2000L
        private const val DECODE_THREADS = 2

        /** A block on the scaled base fades its still in over this long. */
        private const val STILL_FADE_MS = 100L
        private const val STILL_FADE_STEP_MS = 8L
        private const val NO_FADE = -1L

        /** Texels uploaded per draw while video submissions wait, and otherwise. */
        private const val UPLOAD_BUSY_BYTES = 512L * 1024L
        private const val UPLOAD_IDLE_BYTES = 1536L * 1024L

        /** Consecutive small lossless draws needed before switching a queue surface to front. */
        private const val FRONT_ENTER_FRAMES = 2

        /** RGBA decode targets: one decoding, one uploading, one spare. */
        private const val REGION_POOL = 3

        /** Compressed bytes at or below which a REGION decodes inline on the reader thread. */
        private const val INLINE_DECODE_BYTES = 32 * 1024

        /** Minimum gap between two front-buffer copies; the panel cannot show more (§5.4). */
        private const val MIN_COPY_INTERVAL_NS = 2_000_000L

        /** Longest a fence may take before its frame is reported late (§5.3). */
        private const val FENCE_WAIT_NS = 50_000_000L
        private const val FENCE_WINDOW_MS = 60_000L
        private const val FENCE_MAX_TIMEOUTS = 10

        private const val NONE = Long.MIN_VALUE
        private const val OPAQUE = -0x1000000

        // x, y, s, t: a full-viewport strip; the texture matrix maps s,t into the buffer.
        private val QUAD = floatArrayOf(
            -1f, -1f, 0f, 0f,
            1f, -1f, 1f, 0f,
            -1f, 1f, 0f, 1f,
            1f, 1f, 1f, 1f,
        )

        /** The identity texture matrix: the copy samples the canvas 1:1. */
        private val IDENTITY = floatArrayOf(
            1f, 0f, 0f, 0f,
            0f, 1f, 0f, 0f,
            0f, 0f, 1f, 0f,
            0f, 0f, 0f, 1f,
        )

        private const val VERTEX_SHADER = """
            attribute vec4 aPosition;
            attribute vec4 aTexCoord;
            uniform mat4 uTexMatrix;
            varying vec2 vTexCoord;
            void main() {
                gl_Position = aPosition;
                vTexCoord = (uTexMatrix * aTexCoord).xy;
            }
        """

        private const val EXT_FRAGMENT_SHADER = """
            #extension GL_OES_EGL_image_external : require
            precision highp float;
            varying vec2 vTexCoord;
            uniform samplerExternalOES uTexture;
            void main() {
                gl_FragColor = texture2D(uTexture, vTexCoord);
            }
        """

        private const val CATMULL_FRAGMENT_SHADER = """
            precision highp float;
            varying vec2 vTexCoord;
            uniform sampler2D uTexture;
            uniform vec2 uTexel;
            vec4 catmull5(sampler2D tex, vec2 uv, vec2 size) {
                vec2 p = uv * size;
                vec2 t1 = floor(p - 0.5) + 0.5;
                vec2 f = p - t1;
                vec2 w0 = f * (-0.5 + f * (1.0 - 0.5 * f));
                vec2 w1 = 1.0 + f * f * (-2.5 + 1.5 * f);
                vec2 w2 = f * (0.5 + f * (2.0 - 1.5 * f));
                vec2 w3 = f * f * (-0.5 + 0.5 * f);
                vec2 w12 = w1 + w2;
                vec2 t0 = (t1 - 1.0) / size;
                vec2 t3 = (t1 + 2.0) / size;
                vec2 t12 = (t1 + w2 / w12) / size;
                vec4 c = texture2D(tex, vec2(t12.x, t0.y)) * (w12.x * w0.y)
                       + texture2D(tex, vec2(t0.x, t12.y)) * (w0.x * w12.y)
                       + texture2D(tex, t12)               * (w12.x * w12.y)
                       + texture2D(tex, vec2(t3.x, t12.y)) * (w3.x * w12.y)
                       + texture2D(tex, vec2(t12.x, t3.y)) * (w12.x * w3.y);
                float w = w12.x * w0.y + w0.x * w12.y + w12.x * w12.y + w3.x * w12.y + w12.x * w3.y;
                return c / w;
            }
            void main() {
                gl_FragColor = catmull5(uTexture, vTexCoord, uTexel);
            }
        """

        /** Moves pixels 1:1: COPY ops (spec 04) and the front-buffer copy pass (spec 02). */
        private const val COPY_FRAGMENT_SHADER = """
            precision highp float;
            varying vec2 vTexCoord;
            uniform sampler2D uTexture;
            void main() {
                gl_FragColor = texture2D(uTexture, vTexCoord);
            }
        """

        private const val STILL_VERTEX_SHADER = """
            attribute vec4 aPosition;
            void main() {
                gl_Position = aPosition;
            }
        """

        private const val STILL_FRAGMENT_SHADER = """
            precision highp float;
            uniform sampler2D uStill;
            uniform sampler2D uMask;
            uniform vec2 uCanvas;
            uniform vec2 uBlocks;
            void main() {
                vec2 px = vec2(gl_FragCoord.x, uCanvas.y - gl_FragCoord.y);
                vec2 uv = px / uCanvas;
                // The last block column/row may be partial, so address the mask by 64 px block,
                // not by canvas fraction.
                float mask = texture2D(uMask, (floor(px / 64.0) + 0.5) / uBlocks).r;
                if (mask <= 0.0) discard;
                gl_FragColor = vec4(texture2D(uStill, uv).rgb, mask);
            }
        """

        /**
         * Builds a compositor drawing into [output] (sized canvasW by canvasH). Returns null when
         * EGL setup fails or the canvas does not fit a texture; the caller then falls back.
         */
        fun create(
            output: Surface,
            canvasW: Int,
            canvasH: Int,
            tilesX: Int,
            tilesY: Int,
            nativePresent: Boolean,
            scaledMaxW: Int,
            scaledMaxH: Int,
            upscale: String,
            front: Boolean = false,
            frontCopy: String = "damage",
            surfaceFormat: Int = 0,
            fadeMs: Long = STILL_FADE_MS,
            legacyFull: Boolean = false,
            testOutput: Boolean = false,
            fullRedraw: Boolean = false,
            forceFront: Boolean = false,
        ): CanvasCompositor? {
            if (canvasW <= 0 || canvasH <= 0 || tilesX <= 0 || tilesY <= 0) return null
            val compositor = CanvasCompositor(
                canvasW,
                canvasH,
                tilesX,
                tilesY,
                nativePresent,
                upscale,
                front,
                frontCopy,
                surfaceFormat,
                fadeMs,
                legacyFull,
                testOutput,
                fullRedraw,
                forceFront,
            )
            val latch = CountDownLatch(1)
            var ok = false
            compositor.handler.post {
                ok = try {
                    compositor.setUp(output, scaledMaxW, scaledMaxH)
                } catch (t: Throwable) {
                    Log.w(TAG, "canvas compositor setup failed: ${t.message}")
                    false
                }
                latch.countDown()
            }
            if (!latch.await(SETUP_WAIT_MS, TimeUnit.MILLISECONDS) || !ok) {
                Log.w(TAG, "canvas compositor unavailable; falling back")
                compositor.release()
                return null
            }
            Log.i(TAG, "canvas compositor ${canvasW}x$canvasH ${tilesX}x$tilesY native=$nativePresent upscale=$upscale")
            return compositor
        }
    }
}
