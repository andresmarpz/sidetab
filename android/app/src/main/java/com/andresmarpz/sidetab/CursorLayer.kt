package com.andresmarpz.sidetab

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.PixelFormat
import android.graphics.PorterDuff
import android.graphics.Rect
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.view.Surface
import android.view.SurfaceControl
import android.view.View
import java.time.Duration
import java.util.concurrent.Executor
import java.util.concurrent.Executors
import java.util.function.Consumer
import kotlin.math.roundToInt

/**
 * The client-side pointer on its own SurfaceControl layer (Android 12+). The image lives in one
 * small layer buffer, and every move only changes that layer's position with a transaction
 * posted straight from the reader thread, so it never touches the UI thread or RenderThread.
 *
 * The View overlay ([CursorOverlay]) stays as the fallback on older releases or when the layer
 * cannot be created.
 */
class CursorLayer(
    private val root: View,
    private val videoLayer: View,
    private val onShown: (Long, Long) -> Unit,
    private val onUnavailable: () -> Unit,
    private val traceSf: Boolean = false,
) {
    private val main = Handler(Looper.getMainLooper())
    private val lock = Any()
    private val txLock = Any()
    private val paint = Paint(Paint.FILTER_BITMAP_FLAG)
    private val retryRebuild = Runnable { if (!failed) rebuildLayer() }

    private var bitmap: Bitmap? = null
    private var hotX = 0
    private var hotY = 0
    private var pictureWidth = 0
    private var displayW = 0
    private var displayH = 0
    private var originX = 0
    private var originY = 0
    private var pictureW = 0
    private var pictureH = 0

    private var control: SurfaceControl? = null
    private var surface: Surface? = null
    private var failed = false
    private var attachRetries = 0
    private var active = true
    private var obscured = false

    private var hasPosition = false
    private var pendingVisible = false
    private var pendingX = 0f
    private var pendingY = 0f
    private var pendingSampleUs = 0L

    private var lastNormX = 0f
    private var lastNormY = 0f
    private var lastSampleUs = 0L

    /** Optional one-display-period lead, off by default. */
    var predict = false

    private val sfExecutor: Executor by lazy {
        Executors.newSingleThreadExecutor { r ->
            Thread(r, "sidetab-cursor-sf").apply { isDaemon = true }
        }
    }

    private val layoutListener = View.OnLayoutChangeListener { _, _, _, _, _, _, _, _, _ ->
        refreshLayout()
    }

    init {
        videoLayer.addOnLayoutChangeListener(layoutListener)
        main.post { refreshLayout() }
    }

    fun setPicture(widthPx: Int) {
        synchronized(lock) {
            if (pictureWidth == widthPx) return
            pictureWidth = widthPx
        }
        main.post { refreshLayout() }
    }

    fun setActive(active: Boolean) {
        synchronized(lock) { this.active = active }
        main.post { applyVisibility() }
    }

    fun setObscured(obscured: Boolean) {
        synchronized(lock) { this.obscured = obscured }
        main.post { applyVisibility() }
    }

    /** Reader thread: a new pointer image, hotspot in image pixels. */
    fun submitShape(hotspotX: Int, hotspotY: Int, png: ByteArray) {
        if (failed) return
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
        main.post { applyShape(hotspotX, hotspotY, decoded) }
    }

    /** Reader thread: the pointer moved (normalized inside the picture) or left the display. */
    fun submitPosition(visible: Boolean, x: Float, y: Float, sampleUs: Long) {
        if (failed) return
        synchronized(lock) {
            pendingVisible = visible
            pendingX = x
            pendingY = y
            pendingSampleUs = sampleUs
            hasPosition = true
        }
        if (!visible) {
            applyVisibility()
            return
        }
        var px = x
        var py = y
        if (predict) {
            val dt = (sampleUs - lastSampleUs).coerceIn(0L, 2_000_000L)
            if (dt in 4_000L..20_000L && lastSampleUs > 0L && sampleUs > lastSampleUs) {
                val vx = (x - lastNormX) / dt
                val vy = (y - lastNormY) / dt
                val lead = (sampleUs - lastSampleUs).coerceAtMost(MAX_PREDICT_US).toFloat()
                val dx = vx * lead
                val dy = vy * lead
                if (dx * dx + dy * dy <= MAX_PREDICT_PX * MAX_PREDICT_PX) {
                    px = (x + dx).coerceIn(0f, 1f)
                    py = (y + dy).coerceIn(0f, 1f)
                }
            }
        }
        lastNormX = x
        lastNormY = y
        lastSampleUs = sampleUs
        applyPosition(px, py, visible, sampleUs)
    }

    fun clear() {
        synchronized(lock) {
            hasPosition = false
            pendingVisible = false
        }
        applyVisibility()
    }

    fun release() {
        videoLayer.removeOnLayoutChangeListener(layoutListener)
        main.removeCallbacks(retryRebuild)
        if (Looper.myLooper() == Looper.getMainLooper()) releaseLayer() else main.post { releaseLayer() }
    }

    private fun refreshLayout() {
        val loc = IntArray(2)
        videoLayer.getLocationInWindow(loc)
        val rootLoc = IntArray(2)
        root.getLocationInWindow(rootLoc)
        val w = videoLayer.width
        val h = videoLayer.height
        var needLayer = false
        synchronized(lock) {
            val ox = loc[0] - rootLoc[0]
            val oy = loc[1] - rootLoc[1]
            if (ox != originX || oy != originY || w != pictureW || h != pictureH) {
                originX = ox
                originY = oy
                pictureW = w
                pictureH = h
            }
            if (bitmap != null && w > 0 && h > 0) {
                val scale = scaleOf()
                val dw = (bitmap!!.width * scale).roundToInt().coerceAtLeast(1)
                val dh = (bitmap!!.height * scale).roundToInt().coerceAtLeast(1)
                if (dw != displayW || dh != displayH || control == null) {
                    displayW = dw
                    displayH = dh
                    needLayer = true
                }
            }
        }
        if (needLayer) {
            rebuildLayer()
        } else {
            applyVisibility()
        }
    }

    private fun applyShape(hotspotX: Int, hotspotY: Int, decoded: Bitmap) {
        if (failed) return
        var previous: Bitmap? = null
        var needLayer = false
        synchronized(lock) {
            previous = bitmap
            bitmap = decoded
            hotX = hotspotX
            hotY = hotspotY
            val scale = scaleOf()
            val dw = (decoded.width * scale).roundToInt().coerceAtLeast(1)
            val dh = (decoded.height * scale).roundToInt().coerceAtLeast(1)
            if (dw != displayW || dh != displayH || control == null) {
                displayW = dw
                displayH = dh
                needLayer = true
            }
        }
        val old = previous
        old?.takeIf { it !== decoded }?.recycle()
        if (needLayer) {
            rebuildLayer()
        } else if (control != null) {
            drawCurrent()
            applyVisibility()
        }
    }

    private fun scaleOf(): Float {
        val streamWidth = if (pictureWidth > 0) pictureWidth else pictureW
        return if (streamWidth > 0) pictureW.toFloat() / streamWidth else 1f
    }

    private fun rebuildLayer() {
        if (failed) return
        var newBitmap: Bitmap? = null
        var w = 0
        var h = 0
        synchronized(lock) {
            newBitmap = bitmap
            w = displayW
            h = displayH
        }
        val image = newBitmap ?: return
        if (w <= 0 || h <= 0) return
        var built: SurfaceControl? = null
        var newSurface: Surface? = null
        try {
            built = SurfaceControl.Builder()
                .setName("SidetabCursor")
                .setBufferSize(w, h)
                .setFormat(PixelFormat.TRANSLUCENT)
                .setOpaque(false)
                .build()
            val attached = root.rootView.getRootSurfaceControl()
            if (attached == null) {
                built.release()
                retryAttach("no root surface control")
                return
            }
            val reparent = attached.buildReparentTransaction(built)
            if (reparent == null) {
                built.release()
                retryAttach("no reparent transaction")
                return
            }
            reparent.setBufferSize(built, w, h)
            reparent.setVisibility(built, false)
            reparent.apply()
            newSurface = Surface(built)
            if (!drawInto(newSurface, image, w, h)) {
                newSurface.release()
                built.release()
                retryAttach("first draw failed")
                return
            }
        } catch (t: Throwable) {
            newSurface?.release()
            built?.release()
            Log.w(TAG, "cursor layer unavailable: ${t.message}")
            fail()
            return
        }
        val newControl = built ?: return
        val newSurf = newSurface ?: return
        var oldControl: SurfaceControl? = null
        var oldSurface: Surface? = null
        synchronized(txLock) {
            synchronized(lock) {
                oldControl = control
                oldSurface = surface
                control = newControl
                surface = newSurf
            }
            var show = false
            var x = 0f
            var y = 0f
            var ox = 0
            var oy = 0
            var pw = 0
            var ph = 0
            var hx = 0
            var hy = 0
            var scale = 1f
            synchronized(lock) {
                x = pendingX
                y = pendingY
                ox = originX
                oy = originY
                pw = pictureW
                ph = pictureH
                hx = hotX
                hy = hotY
                scale = scaleOf()
                show = active && !obscured && hasPosition && pendingVisible
            }
            try {
                val tx = SurfaceControl.Transaction()
                if (show) {
                    tx.setPosition(newControl, ox + x * pw - hx * scale, oy + y * ph - hy * scale)
                    tx.setVisibility(newControl, true)
                } else {
                    tx.setVisibility(newControl, false)
                }
                if (oldControl != null && oldControl !== newControl) {
                    tx.setVisibility(oldControl, false)
                }
                tx.apply()
            } catch (t: Throwable) {
                Log.w(TAG, "cursor layer swap failed: ${t.message}")
            }
        }
        oldSurface?.release()
        if (oldControl != null && oldControl !== newControl) oldControl.release()
        attachRetries = 0
    }

    private fun drawCurrent() {
        var ctl: SurfaceControl? = null
        var surf: Surface? = null
        var image: Bitmap? = null
        var w = 0
        var h = 0
        synchronized(lock) {
            ctl = control
            surf = surface
            image = bitmap ?: return
            w = displayW
            h = displayH
        }
        val target = surf ?: return
        val picture = image ?: return
        if (ctl == null) return
        try {
            if (!drawInto(target, picture, w, h)) {
                main.post { rebuildLayer() }
            }
        } catch (t: Throwable) {
            Log.w(TAG, "cursor layer draw failed: ${t.message}")
        }
    }

    private fun drawInto(target: Surface, image: Bitmap, w: Int, h: Int): Boolean {
        val canvas: Canvas = try {
            val locked = target.lockCanvas(null)
            if (locked == null) {
                Log.w(TAG, "cursor layer lockCanvas returned null")
                return false
            }
            locked
        } catch (t: Throwable) {
            Log.w(TAG, "cursor layer lockCanvas failed: ${t.message}")
            return false
        }
        try {
            canvas.drawColor(Color.TRANSPARENT, PorterDuff.Mode.CLEAR)
            val dst = Rect(0, 0, w, h)
            canvas.drawBitmap(image, null, dst, paint)
        } finally {
            try {
                target.unlockCanvasAndPost(canvas)
            } catch (_: Throwable) {
            }
        }
        return true
    }

    private fun applyPosition(x: Float, y: Float, visible: Boolean, sampleUs: Long) {
        var shown = false
        synchronized(txLock) {
            var ctl: SurfaceControl? = null
            var ox = 0
            var oy = 0
            var pw = 0
            var ph = 0
            var hx = 0
            var hy = 0
            var scale = 1f
            var canShow = false
            synchronized(lock) {
                ctl = control
                ox = originX
                oy = originY
                pw = pictureW
                ph = pictureH
                hx = hotX
                hy = hotY
                scale = scaleOf()
                canShow = active && !obscured
            }
            val ctlNow = ctl
            if (ctlNow == null || !visible || !canShow) {
                if (ctlNow != null && (!visible || !canShow)) applyVisibilityLocked()
                return
            }
            val left = ox + x * pw - hx * scale
            val top = oy + y * ph - hy * scale
            try {
                val applyNs = System.nanoTime()
                val tx = SurfaceControl.Transaction()
                tx.setPosition(ctlNow, left, top)
                tx.setVisibility(ctlNow, true)
                if (traceSf && Build.VERSION.SDK_INT >= 35) {
                    try {
                        tx.addTransactionCompletedListener(sfExecutor, Consumer { stats ->
                            var present = -1L
                            var valid = false
                            var signaled = false
                            var error = ""
                            try {
                                val fence = stats.presentFence
                                valid = fence.isValid
                                signaled = if (valid) fence.await(Duration.ofMillis(60)) else false
                                present = if (signaled) fence.signalTime else -1L
                                fence.close()
                            } catch (t: Throwable) {
                                error = " err=${t.message}"
                            }
                            Log.println(
                                Log.DEBUG,
                                TAG_SF,
                                "m sample=$sampleUs apply=$applyNs latch=${stats.latchTimeNanos} " +
                                    "present=$present valid=$valid signaled=$signaled$error",
                            )
                        })
                    } catch (_: Throwable) {
                    }
                }
                tx.apply()
                shown = true
            } catch (t: Throwable) {
                Log.w(TAG, "cursor layer move failed: ${t.message}")
            }
        }
        if (shown) onShown(sampleUs, System.nanoTime() / 1000L)
    }

    private fun applyVisibility() {
        synchronized(txLock) { applyVisibilityLocked() }
    }

    /** Caller holds [txLock]. */
    private fun applyVisibilityLocked() {
        var ctl: SurfaceControl? = null
        var show = false
        var x = 0f
        var y = 0f
        var ox = 0
        var oy = 0
        var pw = 0
        var ph = 0
        var hx = 0
        var hy = 0
        var scale = 1f
        synchronized(lock) {
            ctl = control
            if (ctl == null) return
            val exists = hasPosition
            val visible = pendingVisible
            x = pendingX
            y = pendingY
            ox = originX
            oy = originY
            pw = pictureW
            ph = pictureH
            hx = hotX
            hy = hotY
            scale = scaleOf()
            show = active && !obscured && exists && visible
        }
        val control = ctl ?: return
        try {
            val tx = SurfaceControl.Transaction()
            if (show) {
                tx.setPosition(control, ox + x * pw - hx * scale, oy + y * ph - hy * scale)
            }
            tx.setVisibility(control, show)
            tx.apply()
        } catch (t: Throwable) {
            Log.w(TAG, "cursor layer visibility failed: ${t.message}")
        }
    }

    private fun retryAttach(what: String) {
        attachRetries += 1
        if (attachRetries <= 30) {
            if (attachRetries == 1) Log.w(TAG, "cursor layer waiting for window ($what)")
            main.removeCallbacks(retryRebuild)
            main.postDelayed(retryRebuild, 100)
        } else {
            Log.w(TAG, "cursor layer unavailable: $what")
            fail()
        }
    }

    private fun fail() {
        if (failed) return
        failed = true
        Log.w(TAG, "cursor layer failed, using the view fallback")
        if (Looper.myLooper() == Looper.getMainLooper()) {
            onUnavailable()
        } else {
            main.post { onUnavailable() }
        }
    }

    private fun releaseLayer() {
        val oldControl: SurfaceControl?
        val oldSurface: Surface?
        synchronized(txLock) {
            synchronized(lock) {
                oldControl = control
                oldSurface = surface
                control = null
                surface = null
                bitmap = null
            }
            if (oldControl != null) {
                try {
                    val hide = SurfaceControl.Transaction()
                    hide.setVisibility(oldControl, false)
                    hide.apply()
                } catch (_: Throwable) {
                }
            }
        }
        oldSurface?.release()
        oldControl?.release()
    }

    private companion object {
        const val TAG = "Sidetab"
        const val MAX_CURSOR_PX = 512
        const val MAX_PREDICT_US = 8_333L
        const val MAX_PREDICT_PX = 6f
        const val TAG_SF = "SidetabCursorSF"
    }
}
