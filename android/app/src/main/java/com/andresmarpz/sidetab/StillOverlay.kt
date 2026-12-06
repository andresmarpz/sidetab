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
import java.util.Locale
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

    private val book = StillBook()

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

    @Volatile
    private var pendingDirty = false
    private val presentedQueued = AtomicBoolean(false)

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
        book.reset(width, height)
        presentedPts = NONE
        pendingDirty = false
        presentedQueued.set(false)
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
        book.reset(pictureWidth, pictureHeight)
        presentedPts = NONE
        pendingDirty = false
        presentedQueued.set(false)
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
     * Hidden while the canvas compositor draws the stills: it owns the picture then, so this view
     * gives its full-size bitmap back instead of holding a second copy.
     */
    override fun onVisibilityChanged(changedView: View, visibility: Int) {
        super.onVisibilityChanged(changedView, visibility)
        if (this.visibility == View.VISIBLE) return
        bitmap?.recycle()
        bitmap = null
        bitmapCanvas = null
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
        if (book.settledCount <= 0) return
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

        val blocks = book.onStill(still.x, still.y, still.width, still.height, still.ptsUs)
        for (index in blocks.clear) {
            val blockX = index % book.blocksX
            clearBlock(canvas, blockX, index / book.blocksX, still.x, still.y, right, bottom)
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
        clearsTotal++
    }

    private fun enqueueDirty(dirty: DirtyUpdate) {
        // The book only learns presentations through applyPresented, which runs while a DIRTY is
        // pending; catch it up first so a DIRTY for an already-shown frame clears right away.
        if (presentedPts != NONE) clearBlocks(book.onPresented(presentedPts))
        clearBlocks(book.onDirty(dirty.ptsUs, dirty.rects))
        pendingDirty = book.hasPending
    }

    private fun applyPresented(ptsUs: Long) {
        clearBlocks(book.onPresented(ptsUs))
        pendingDirty = book.hasPending
    }

    private fun clearBlocks(blocks: IntArray) {
        if (blocks.isEmpty()) return
        val canvas = bitmapCanvas ?: return
        var left = Int.MAX_VALUE
        var top = Int.MAX_VALUE
        var right = 0
        var bottom = 0
        for (index in blocks) {
            val blockX = index % book.blocksX
            val blockY = index / book.blocksX
            val blockLeft = blockX * Protocol.BLOCK
            val blockTop = blockY * Protocol.BLOCK
            val blockRight = minOf(blockLeft + Protocol.BLOCK, pictureWidth)
            val blockBottom = minOf(blockTop + Protocol.BLOCK, pictureHeight)
            if (blockLeft >= blockRight || blockTop >= blockBottom) continue
            canvas.drawRect(
                blockLeft.toFloat(),
                blockTop.toFloat(),
                blockRight.toFloat(),
                blockBottom.toFloat(),
                clearPaint,
            )
            clearsTotal++
            left = minOf(left, blockLeft)
            top = minOf(top, blockTop)
            right = maxOf(right, blockRight)
            bottom = maxOf(bottom, blockBottom)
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
        const val LOG_INTERVAL_MS = 5000L
    }
}
