package com.andresmarpz.sidetab

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Paint
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.view.View

/**
 * The computer's pointer, drawn by the tablet (client-side cursor, HELLO `"cursor":["png"]`).
 *
 * The host leaves the pointer out of the video and sends its image (CURSOR_SHAPE) and position
 * (CURSOR_POS) instead, so a pointer move shows after one network hop and one frame here rather
 * than a full capture, encode and decode. The view only holds the image; moves change its
 * translation, which redraws nothing but the window's composition.
 *
 * Shapes and positions arrive on the reader thread and are applied on the main thread; only the
 * newest position is kept.
 */
class CursorOverlay(context: Context) : View(context) {

    /** Called on the main thread after a position is applied: (host sample µs, tablet µs). */
    var onShown: ((Long, Long) -> Unit)? = null

    private val main = Handler(Looper.getMainLooper())
    private val paint = Paint(Paint.FILTER_BITMAP_FLAG)
    private var bitmap: Bitmap? = null
    private var hotX = 0
    private var hotY = 0
    private var pictureWidth = 0

    private val lock = Any()
    private var pendingX = 0f
    private var pendingY = 0f
    private var pendingVisible = false
    private var pendingSampleUs = 0L
    private var applyPosted = false
    private var hasPosition = false

    init {
        isClickable = false
        isFocusable = false
        importantForAccessibility = IMPORTANT_FOR_ACCESSIBILITY_NO
        visibility = INVISIBLE
    }

    /** Stream width in pixels, so the image (in stream pixels) is drawn at the picture's scale. */
    fun setPicture(widthPx: Int) {
        pictureWidth = widthPx
        main.post { applyNow() }
    }

    /** Reader thread: a new pointer image, hotspot in image pixels. */
    fun submitShape(hotspotX: Int, hotspotY: Int, png: ByteArray) {
        // A tiny PNG can declare a huge size; check the header before BitmapFactory allocates it.
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        try {
            BitmapFactory.decodeByteArray(png, 0, png.size, bounds)
        } catch (t: Throwable) {
            Log.w(TAG, "cursor shape: the PNG header did not decode")
            return
        }
        if (bounds.outWidth !in 1..MAX_CURSOR_PX || bounds.outHeight !in 1..MAX_CURSOR_PX) {
            Log.w(TAG, "ignored cursor shape: PNG declares ${bounds.outWidth}x${bounds.outHeight}")
            return
        }
        val decoded = try {
            BitmapFactory.decodeByteArray(png, 0, png.size)
        } catch (t: Throwable) {
            Log.w(TAG, "cursor shape: ${t.message}")
            null
        } ?: return
        main.post {
            bitmap?.recycle()
            bitmap = decoded
            hotX = hotspotX
            hotY = hotspotY
            requestLayout()
            invalidate()
            applyNow()
        }
    }

    /** Reader thread: the pointer moved (normalized inside the picture) or left the display. */
    fun submitPosition(visible: Boolean, x: Float, y: Float, sampleUs: Long) {
        synchronized(lock) {
            pendingVisible = visible
            pendingX = x
            pendingY = y
            pendingSampleUs = sampleUs
            hasPosition = true
            if (applyPosted) return
            applyPosted = true
        }
        main.post { applyNow() }
    }

    fun clear() {
        synchronized(lock) { hasPosition = false }
        main.post { visibility = INVISIBLE }
    }

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val image = bitmap
        val scale = scale()
        setMeasuredDimension(
            ((image?.width ?: 1) * scale).toInt().coerceAtLeast(1),
            ((image?.height ?: 1) * scale).toInt().coerceAtLeast(1),
        )
    }

    override fun onDraw(canvas: Canvas) {
        val image = bitmap ?: return
        val scale = scale()
        canvas.save()
        canvas.scale(scale, scale)
        canvas.drawBitmap(image, 0f, 0f, paint)
        canvas.restore()
    }

    private fun scale(): Float {
        val parentWidth = (parent as? View)?.width ?: 0
        return if (pictureWidth > 0 && parentWidth > 0) parentWidth.toFloat() / pictureWidth else 1f
    }

    private fun applyNow() {
        val visible: Boolean
        val x: Float
        val y: Float
        val sampleUs: Long
        synchronized(lock) {
            applyPosted = false
            if (!hasPosition) return
            visible = pendingVisible
            x = pendingX
            y = pendingY
            sampleUs = pendingSampleUs
        }
        val parentView = parent as? View ?: return
        if (!visible || bitmap == null || parentView.width <= 0) {
            visibility = INVISIBLE
            return
        }
        val scale = scale()
        translationX = x * parentView.width - hotX * scale
        translationY = y * parentView.height - hotY * scale
        visibility = VISIBLE
        onShown?.invoke(sampleUs, System.nanoTime() / 1000L)
    }

    private companion object {
        const val TAG = "Sidetab"

        /** Larger than any macOS pointer at the biggest accessibility size, in stream pixels. */
        const val MAX_CURSOR_PX = 512
    }
}
