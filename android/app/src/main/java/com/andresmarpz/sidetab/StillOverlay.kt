package com.andresmarpz.sidetab

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.PorterDuff
import android.graphics.PorterDuffXfermode
import android.graphics.Rect
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.view.View
import java.util.Arrays
import java.util.Locale
import java.util.TreeMap
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.ceil
import kotlin.math.floor

/**
 * Draws lossless stills over the video. The bitmap is at the CONFIG picture size and the view
 * covers exactly the picture, so the normal case is a 1:1 blit. A block is covered by a still
 * until the video frame or set that a DIRTY names has been presented; then its pixels are
 * cleared and the video shows through again.
 *
 * Bitmap mutations and the block bookkeeping run only on the main thread. PNG decoding runs on
 * one background thread, in message order. Every STILL belongs to the picture generation it was
 * received in, so a CONFIG change drops the decodes still in flight.
 */
class StillOverlay(context: Context) : View(context) {

    private val ui = Handler(Looper.getMainLooper())
    private val decodeThread: ExecutorService = Executors.newSingleThreadExecutor { task ->
        Thread(task, "sidetab-still").apply { isDaemon = true }
    }

    private val drawPaint = Paint().apply {
        isAntiAlias = false
        isDither = false
        isFilterBitmap = false
    }
    private val copyPaint = Paint().apply {
        isAntiAlias = false
        isDither = false
        isFilterBitmap = false
    }
    private val clearPaint = Paint().apply {
        isAntiAlias = false
        xfermode = PorterDuffXfermode(PorterDuff.Mode.CLEAR)
    }
    private val sourceRect = Rect()
    private val targetRect = Rect()

    @Volatile
    private var pictureWidth = 0

    @Volatile
    private var pictureHeight = 0
    private var blocksX = 0
    private var blocksY = 0

    /** Still pts that owns each block's pixels, or [NONE] when the overlay shows video there. */
    private var stillPts = LongArray(0)

    /** Newest DIRTY pts that touched each block, so a still decoded late cannot resurrect it. */
    private var dirtyPts = LongArray(0)

    private var bitmap: Bitmap? = null
    private var bitmapCanvas: Canvas? = null

    /** Reused by the decode thread when a PNG carries an alpha channel. */
    private var pixelBuffer = IntArray(0)

    @Volatile
    private var generation = 0L

    @Volatile
    private var released = false

    /** Highest pts reported by a presented frame or set; guarded by volatile, written off-thread. */
    @Volatile
    private var presentedPts = NONE

    private val pending = TreeMap<Long, ArrayList<PixelRect>>()

    @Volatile
    private var pendingDirty = false
    private val presentedQueued = AtomicBoolean(false)
    private var settledCount = 0

    private val stillsTotal = AtomicLong()
    private val bytesTotal = AtomicLong()
    private var decodeSamples = 0L
    private var decodeMsAvg = -1.0
    private var clearsTotal = 0L

    private var windowStills = 0L
    private var windowBytes = 0L
    private var windowClears = 0L

    private val logger = object : Runnable {
        override fun run() {
            logWindow()
            ui.postDelayed(this, LOG_INTERVAL_MS)
        }
    }

    init {
        isClickable = false
        isFocusable = false
        isFocusableInTouchMode = false
    }

    /**
     * Points the overlay at a new picture. CONFIG always clears the overlay, even when the size
     * did not change, because the host resets every block to unsettled on its side.
     */
    fun setPicture(width: Int, height: Int) {
        if (width <= 0 || height <= 0) return
        if (Looper.myLooper() != Looper.getMainLooper()) {
            ui.post { setPicture(width, height) }
            return
        }
        if (released) return
        generation++
        if (width == pictureWidth && height == pictureHeight && bitmap != null) {
            resetPicture()
            return
        }
        pictureWidth = width
        pictureHeight = height
        blocksX = (width + Protocol.BLOCK - 1) / Protocol.BLOCK
        blocksY = (height + Protocol.BLOCK - 1) / Protocol.BLOCK
        stillPts = LongArray(blocksX * blocksY) { NONE }
        dirtyPts = LongArray(blocksX * blocksY) { NONE }
        pending.clear()
        pendingDirty = false
        presentedQueued.set(false)
        presentedPts = NONE
        settledCount = 0
        val previous = bitmap
        val created = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
        bitmap = created
        bitmapCanvas = Canvas(created)
        previous?.recycle()
        invalidate()
    }

    /** Drops every still. The next video frame is the whole picture again. */
    fun clear() {
        if (Looper.myLooper() != Looper.getMainLooper()) {
            ui.post { clear() }
            return
        }
        generation++
        if (bitmap != null) resetPicture()
    }

    private fun resetPicture() {
        bitmap?.eraseColor(0)
        Arrays.fill(stillPts, NONE)
        Arrays.fill(dirtyPts, NONE)
        pending.clear()
        pendingDirty = false
        presentedQueued.set(false)
        presentedPts = NONE
        settledCount = 0
        invalidate()
    }

    /** A STILL message. Called on the reader thread; the PNG decodes in the background. */
    fun submitStill(still: StillRegion) {
        stillsTotal.incrementAndGet()
        bytesTotal.addAndGet(still.png.size.toLong())
        if (released || pictureWidth <= 0) return
        val gen = generation
        decodeThread.execute {
            val started = SystemClock.uptimeMillis()
            val decoded = decode(still)
            val decodeMs = (SystemClock.uptimeMillis() - started).toDouble()
            if (decoded == null) return@execute
            ui.post {
                if (gen == generation) {
                    applyStill(still, decoded, decodeMs)
                    decoded.recycle()
                } else {
                    decoded.recycle()
                }
            }
        }
    }

    /** A DIRTY message. Called on the reader thread. */
    fun submitDirty(dirty: DirtyUpdate) {
        if (released) return
        ui.post { if (!released) enqueueDirty(dirty) }
    }

    /**
     * The video frame or tile set with this pts has been released to its Surface. Called on a
     * decoder thread; the clear runs on the main thread with everything that queued before it.
     */
    fun onPresented(ptsUs: Long) {
        if (ptsUs > presentedPts) presentedPts = ptsUs
        if (!pendingDirty || released) return
        if (presentedQueued.compareAndSet(false, true)) {
            ui.post {
                presentedQueued.set(false)
                if (!released) applyPresented(presentedPts)
            }
        }
    }

    fun release() {
        released = true
        ui.removeCallbacksAndMessages(null)
        decodeThread.shutdownNow()
        bitmap?.recycle()
        bitmap = null
        bitmapCanvas = null
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        ui.postDelayed(logger, LOG_INTERVAL_MS)
    }

    override fun onDetachedFromWindow() {
        ui.removeCallbacks(logger)
        super.onDetachedFromWindow()
    }

    override fun onDraw(canvas: Canvas) {
        if (settledCount <= 0) return
        val current = bitmap ?: return
        if (current.width == width && current.height == height) {
            canvas.drawBitmap(current, 0f, 0f, drawPaint)
            return
        }
        if (width <= 0 || height <= 0) return
        sourceRect.set(0, 0, current.width, current.height)
        targetRect.set(0, 0, width, height)
        canvas.drawBitmap(current, sourceRect, targetRect, drawPaint)
    }

    private fun decode(still: StillRegion): Bitmap? {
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
        // A decoded PNG is not premultiplied, which a Canvas refuses to draw. Every alpha byte
        // is 255 by now, so relabelling it premultiplied is exact.
        decoded.setHasAlpha(false)
        return decoded
    }

    /**
     * Writes 255 into every alpha byte while keeping the RGB values, so an RGBA PNG lands as
     * opaque pixels. Draw-time alpha blending cannot be turned off reliably for a decoded
     * bitmap, so the pixels themselves are made opaque.
     */
    private fun makeOpaque(bitmap: Bitmap) {
        val width = bitmap.width
        val height = bitmap.height
        val count = width * height
        if (pixelBuffer.size < count) pixelBuffer = IntArray(count)
        val pixels = pixelBuffer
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

    private fun applyStill(still: StillRegion, source: Bitmap, decodeMs: Double) {
        val canvas = bitmapCanvas ?: return
        val right = still.x + still.width
        val bottom = still.y + still.height
        if (still.x < 0 || still.y < 0 || still.width <= 0 || still.height <= 0 ||
            right > pictureWidth || bottom > pictureHeight
        ) {
            Log.w(TAG, "ignored STILL: rectangle outside the ${pictureWidth}x$pictureHeight picture")
            return
        }
        sourceRect.set(0, 0, still.width, still.height)
        targetRect.set(still.x, still.y, right, bottom)
        canvas.drawBitmap(source, sourceRect, targetRect, copyPaint)

        val blockX0 = still.x / Protocol.BLOCK
        val blockX1 = (right - 1) / Protocol.BLOCK
        val blockY0 = still.y / Protocol.BLOCK
        val blockY1 = (bottom - 1) / Protocol.BLOCK
        for (blockY in blockY0..blockY1) {
            for (blockX in blockX0..blockX1) {
                val index = blockY * blocksX + blockX
                if (dirtyPts[index] > still.ptsUs) {
                    // The block changed after this capture: the video for that change is newer.
                    clearBlock(canvas, blockX, blockY, still.x, still.y, right, bottom)
                } else {
                    if (stillPts[index] == NONE) settledCount++
                    stillPts[index] = still.ptsUs
                }
            }
        }
        decodeSamples++
        decodeMsAvg = if (decodeMsAvg < 0) decodeMs else decodeMsAvg * 0.9 + decodeMs * 0.1
        invalidatePicture(still.x, still.y, right, bottom)
    }

    private fun clearBlock(
        canvas: Canvas,
        blockX: Int,
        blockY: Int,
        clipLeft: Int,
        clipTop: Int,
        clipRight: Int,
        clipBottom: Int,
    ) {
        val left = maxOf(blockX * Protocol.BLOCK, clipLeft)
        val top = maxOf(blockY * Protocol.BLOCK, clipTop)
        val right = minOf((blockX + 1) * Protocol.BLOCK, clipRight)
        val bottom = minOf((blockY + 1) * Protocol.BLOCK, clipBottom)
        if (left >= right || top >= bottom) return
        canvas.drawRect(left.toFloat(), top.toFloat(), right.toFloat(), bottom.toFloat(), clearPaint)
        val index = blockY * blocksX + blockX
        if (stillPts[index] != NONE) {
            stillPts[index] = NONE
            if (settledCount > 0) settledCount--
        }
        clearsTotal++
    }

    private fun enqueueDirty(dirty: DirtyUpdate) {
        if (blocksX == 0) return
        for (rect in dirty.rects) {
            val right = minOf(rect.x + rect.width, pictureWidth)
            val bottom = minOf(rect.y + rect.height, pictureHeight)
            if (rect.x >= right || rect.y >= bottom) continue
            val blockX0 = rect.x / Protocol.BLOCK
            val blockX1 = (right - 1) / Protocol.BLOCK
            val blockY0 = rect.y / Protocol.BLOCK
            val blockY1 = (bottom - 1) / Protocol.BLOCK
            for (blockY in blockY0..blockY1) {
                for (blockX in blockX0..blockX1) {
                    val index = blockY * blocksX + blockX
                    if (dirty.ptsUs > dirtyPts[index]) dirtyPts[index] = dirty.ptsUs
                }
            }
        }
        if (dirty.ptsUs <= presentedPts) {
            // The frame that carried this change already reached its Surface.
            clearDirty(dirty.ptsUs, dirty.rects)
            return
        }
        pending.getOrPut(dirty.ptsUs) { ArrayList() }.addAll(dirty.rects)
        pendingDirty = true
        while (pending.size > MAX_PENDING) {
            val oldest = pending.firstEntry() ?: break
            clearDirty(oldest.key, oldest.value)
            pending.remove(oldest.key)
        }
    }

    private fun applyPresented(ptsUs: Long) {
        while (true) {
            val entry = pending.firstEntry() ?: break
            if (entry.key > ptsUs) break
            pending.remove(entry.key)
            clearDirty(entry.key, entry.value)
        }
        pendingDirty = pending.isNotEmpty()
    }

    private fun clearDirty(ptsUs: Long, rects: List<PixelRect>) {
        val canvas = bitmapCanvas ?: return
        var left = Int.MAX_VALUE
        var top = Int.MAX_VALUE
        var right = 0
        var bottom = 0
        for (rect in rects) {
            val rectRight = minOf(rect.x + rect.width, pictureWidth)
            val rectBottom = minOf(rect.y + rect.height, pictureHeight)
            if (rect.x >= rectRight || rect.y >= rectBottom) continue
            val blockX0 = rect.x / Protocol.BLOCK
            val blockX1 = (rectRight - 1) / Protocol.BLOCK
            val blockY0 = rect.y / Protocol.BLOCK
            val blockY1 = (rectBottom - 1) / Protocol.BLOCK
            for (blockY in blockY0..blockY1) {
                for (blockX in blockX0..blockX1) {
                    val index = blockY * blocksX + blockX
                    val currentStill = stillPts[index]
                    if (currentStill == NONE || currentStill >= ptsUs) continue
                    clearBlock(canvas, blockX, blockY, rect.x, rect.y, rectRight, rectBottom)
                    val blockLeft = blockX * Protocol.BLOCK
                    val blockTop = blockY * Protocol.BLOCK
                    val blockRight = minOf((blockX + 1) * Protocol.BLOCK, rectRight)
                    val blockBottom = minOf((blockY + 1) * Protocol.BLOCK, rectBottom)
                    left = minOf(left, maxOf(blockLeft, rect.x))
                    top = minOf(top, maxOf(blockTop, rect.y))
                    right = maxOf(right, blockRight)
                    bottom = maxOf(bottom, blockBottom)
                }
            }
        }
        if (right > left && bottom > top) invalidatePicture(left, top, right, bottom)
    }

    @Suppress("DEPRECATION")
    private fun invalidatePicture(left: Int, top: Int, right: Int, bottom: Int) {
        val current = bitmap ?: return
        if (current.width == width && current.height == height) {
            invalidate(left, top, right, bottom)
            return
        }
        if (width <= 0 || height <= 0) return
        val scaleX = width.toFloat() / current.width
        val scaleY = height.toFloat() / current.height
        invalidate(
            floor(left * scaleX).toInt(),
            floor(top * scaleY).toInt(),
            ceil(right * scaleX).toInt(),
            ceil(bottom * scaleY).toInt(),
        )
    }

    private fun logWindow() {
        val stills = stillsTotal.get()
        val bytes = bytesTotal.get()
        val windowStillCount = stills - windowStills
        val windowByteCount = bytes - windowBytes
        val windowClearCount = clearsTotal - windowClears
        windowStills = stills
        windowBytes = bytes
        windowClears = clearsTotal
        if (bitmap == null) return
        Log.i(
            TAG,
            String.format(
                Locale.US,
                "stills %d %.0f KB decode %.1f ms clears %d",
                windowStillCount,
                windowByteCount / 1024.0,
                decodeMsAvg,
                windowClearCount,
            ),
        )
    }

    private companion object {
        const val TAG = "Sidetab"
        const val NONE = Long.MIN_VALUE
        const val OPAQUE = -0x1000000
        const val MAX_PENDING = 512
        const val LOG_INTERVAL_MS = 5000L
    }
}
