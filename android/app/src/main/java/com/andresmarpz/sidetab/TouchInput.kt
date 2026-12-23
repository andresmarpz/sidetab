package com.andresmarpz.sidetab

import android.os.Build
import android.os.SystemClock
import android.util.Log
import android.view.MotionEvent
import android.view.View
import kotlin.math.abs
import kotlin.math.hypot

/**
 * One finger is a direct pointer, a 500 ms hold is a right click, two fingers scroll. Three
 * fingers are a gesture for the app: a horizontal swipe switches computer, a swipe down opens
 * the host list, and a tap toggles the stats overlay. No pointer or scroll event goes out for
 * those. Coordinates are normalized inside the video picture.
 */
interface InputSink {
    fun pointer(phase: Int, x: Float, y: Float, timeNanos: Long)
    fun scroll(dx: Float, dy: Float, timeNanos: Long)
    fun rightClick(x: Float, y: Float, timeNanos: Long)
}

class TouchInput(
    private val sink: InputSink,
    private val onThreeFinger: (ThreeFingerGesture.Result) -> Unit,
    swipePx: Float,
    private val touchTrace: Boolean = false,
) : View.OnTouchListener {

    private enum class Mode { IDLE, POINTER, SCROLL }

    private val gesture = ThreeFingerGesture(
        swipePx = swipePx,
        tapPx = SLOP_PX,
        tapMs = THREE_FINGER_MS,
    )

    private var mode = Mode.IDLE
    private var downTime = 0L
    private var downX = 0f
    private var downY = 0f
    private var lastX = 0f
    private var lastY = 0f
    private var moved = false

    /** Movement of each finger since it went down, so a small drag is not a long press. */
    private val travel = FloatArray(MAX_POINTERS)
    private val lastPointerX = FloatArray(MAX_POINTERS)
    private val lastPointerY = FloatArray(MAX_POINTERS)
    private var longPressFired = false
    private var threeFinger = false
    private var lastMidX = 0f
    private var lastMidY = 0f
    private var scrollX = 0f
    private var scrollY = 0f
    private var videoWidth = 1920
    private var videoHeight = 1200
    private var view: View? = null

    private val longPress = Runnable { fireLongPress() }

    private fun eventTimeNanos(event: MotionEvent): Long =
        if (Build.VERSION.SDK_INT >= 34) event.eventTimeNanos else event.eventTime * 1_000_000L

    private fun historicalTimeNanos(event: MotionEvent, index: Int): Long =
        if (Build.VERSION.SDK_INT >= 34) event.getHistoricalEventTimeNanos(index)
        else event.getHistoricalEventTime(index) * 1_000_000L

    fun setVideoSize(width: Int, height: Int) {
        if (width > 0 && height > 0) {
            videoWidth = width
            videoHeight = height
        }
    }

    override fun onTouch(v: View, event: MotionEvent): Boolean {
        view = v
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> onDown(v, event)
            MotionEvent.ACTION_POINTER_DOWN -> onFingerDown(v, event)
            MotionEvent.ACTION_MOVE -> onMove(event)
            MotionEvent.ACTION_POINTER_UP -> onFingerUp(event)
            MotionEvent.ACTION_UP -> onUp(v, event)
            MotionEvent.ACTION_CANCEL -> onCancel(v, event)
        }
        return true
    }

    private fun onDown(v: View, event: MotionEvent) {
        v.removeCallbacks(longPress)
        mode = Mode.POINTER
        downTime = event.eventTime
        downX = event.x
        downY = event.y
        lastX = event.x
        lastY = event.y
        moved = false
        longPressFired = false
        threeFinger = false
        gesture.cancel()
        travel.fill(0f)
        trackPointers(event, reset = true)
        // Deliver this gesture's moves as they arrive instead of batched once per vsync.
        v.requestUnbufferedDispatch(event)
        sendPointer(Protocol.PHASE_DOWN, event.x, event.y, eventTimeNanos(event))
        v.postDelayed(longPress, LONG_PRESS_MS)
    }

    private fun onFingerDown(v: View, event: MotionEvent) {
        v.removeCallbacks(longPress)
        // Two-finger scrolls take the same unbuffered path as one-finger drags.
        v.requestUnbufferedDispatch(event)
        trackPointers(event, reset = true)
        if (event.pointerCount >= 3) {
            if (mode == Mode.POINTER) sendPointer(Protocol.PHASE_UP, lastX, lastY, eventTimeNanos(event))
            mode = Mode.IDLE
            threeFinger = true
            gesture.start(event.eventTime, xs(event), ys(event))
            return
        }
        if (mode == Mode.POINTER) sendPointer(Protocol.PHASE_UP, lastX, lastY, eventTimeNanos(event))
        mode = Mode.SCROLL
        lastMidX = midpointX(event)
        lastMidY = midpointY(event)
        scrollX = 0f
        scrollY = 0f
    }

    private fun onMove(event: MotionEvent) {
        trackPointers(event, reset = false)
        if (threeFinger) {
            if (event.pointerCount >= 3) gesture.move(xs(event), ys(event))
            return
        }
        if (mode == Mode.POINTER) {
            // Samples batched into this event, oldest first, then the current one.
            for (h in 0 until event.historySize) {
                sendPointer(
                    Protocol.PHASE_MOVE,
                    event.getHistoricalX(h),
                    event.getHistoricalY(h),
                    historicalTimeNanos(event, h),
                )
            }
            val x = event.x
            val y = event.y
            if (hypot(x - downX, y - downY) > SLOP_PX) moved = true
            lastX = x
            lastY = y
            sendPointer(Protocol.PHASE_MOVE, x, y, eventTimeNanos(event))
            return
        }
        if (mode != Mode.SCROLL || event.pointerCount < 2) return
        val width = view?.width ?: return
        val height = view?.height ?: return
        if (width <= 0 || height <= 0) return
        // Batched samples, oldest first, so a scroll is as smooth as a drag.
        for (h in 0 until event.historySize) {
            val hx = (event.getHistoricalX(0, h) + event.getHistoricalX(1, h)) * 0.5f
            val hy = (event.getHistoricalY(0, h) + event.getHistoricalY(1, h)) * 0.5f
            scrollTo(hx, hy, width, height, historicalTimeNanos(event, h))
        }
        scrollTo(midpointX(event), midpointY(event), width, height, eventTimeNanos(event))
    }

    private fun scrollTo(midX: Float, midY: Float, width: Int, height: Int, timeNanos: Long) {
        scrollX += (midX - lastMidX) * videoWidth / width
        scrollY += (midY - lastMidY) * videoHeight / height
        lastMidX = midX
        lastMidY = midY
        val dx = if (abs(scrollX) >= 1f) scrollX.toInt().toFloat() else 0f
        val dy = if (abs(scrollY) >= 1f) scrollY.toInt().toFloat() else 0f
        if (dx == 0f && dy == 0f) return
        scrollX -= dx
        scrollY -= dy
        if (touchTrace) {
            val s0 = System.nanoTime()
            sink.scroll(dx, dy, timeNanos)
            val s1 = System.nanoTime()
            Log.println(Log.DEBUG, TAG_TOUCH, "s t=$timeNanos s0=$s0 s1=$s1 dx=$dx dy=$dy")
        } else {
            sink.scroll(dx, dy, timeNanos)
        }
    }

    private fun onFingerUp(event: MotionEvent) {
        trackPointers(event, reset = false)
        if (threeFinger) return
        if (event.pointerCount - 1 < 2) mode = Mode.IDLE
    }

    private fun onUp(v: View, event: MotionEvent) {
        v.removeCallbacks(longPress)
        trackPointers(event, reset = false)
        if (threeFinger) {
            threeFinger = false
            mode = Mode.IDLE
            val result = gesture.end(event.eventTime)
            if (result != ThreeFingerGesture.Result.NONE) onThreeFinger(result)
            return
        }
        if (mode == Mode.POINTER && !longPressFired) {
            sendPointer(Protocol.PHASE_UP, event.x, event.y, eventTimeNanos(event))
        }
        mode = Mode.IDLE
    }

    private fun onCancel(v: View, event: MotionEvent) {
        v.removeCallbacks(longPress)
        if (threeFinger) {
            threeFinger = false
            gesture.cancel()
        }
        if (mode == Mode.POINTER && !longPressFired) {
            sendPointer(Protocol.PHASE_UP, lastX, lastY, eventTimeNanos(event))
        }
        mode = Mode.IDLE
    }

    /** Adds each finger's movement since the last event, so a drag is never a long press. */
    private fun trackPointers(event: MotionEvent, reset: Boolean) {
        val count = minOf(event.pointerCount, MAX_POINTERS)
        for (index in 0 until count) {
            val x = event.getX(index)
            val y = event.getY(index)
            if (reset) {
                travel[index] = 0f
            } else if (travel[index] < SLOP_PX) {
                travel[index] += hypot(x - lastPointerX[index], y - lastPointerY[index])
            }
            lastPointerX[index] = x
            lastPointerY[index] = y
        }
    }

    private fun fireLongPress() {
        if (mode != Mode.POINTER || longPressFired || moved) return
        if (SystemClock.uptimeMillis() - downTime < LONG_PRESS_MS) return
        longPressFired = true
        mode = Mode.IDLE
        sendPointer(Protocol.PHASE_UP, lastX, lastY, System.nanoTime())
        val width = view?.width ?: return
        val height = view?.height ?: return
        if (width <= 0 || height <= 0) return
        val t = System.nanoTime()
        if (touchTrace) {
            sink.rightClick(clamp(downX / width), clamp(downY / height), t)
            Log.println(Log.DEBUG, TAG_TOUCH, "r t=$t s0=$t s1=${System.nanoTime()} x=${clamp(downX / width)} y=${clamp(downY / height)}")
        } else {
            sink.rightClick(clamp(downX / width), clamp(downY / height), t)
        }
    }

    private fun sendPointer(phase: Int, x: Float, y: Float, timeNanos: Long) {
        val width = view?.width ?: return
        val height = view?.height ?: return
        if (width <= 0 || height <= 0) return
        val nx = clamp(x / width)
        val ny = clamp(y / height)
        if (touchTrace) {
            val s0 = System.nanoTime()
            sink.pointer(phase, nx, ny, timeNanos)
            val s1 = System.nanoTime()
            Log.println(Log.DEBUG, TAG_TOUCH, "p t=$timeNanos s0=$s0 s1=$s1 ph=$phase x=$nx y=$ny")
        } else {
            sink.pointer(phase, nx, ny, timeNanos)
        }
    }

    private fun xs(event: MotionEvent): FloatArray =
        FloatArray(event.pointerCount) { event.getX(it) }

    private fun ys(event: MotionEvent): FloatArray =
        FloatArray(event.pointerCount) { event.getY(it) }

    private fun midpointX(event: MotionEvent): Float = (event.getX(0) + event.getX(1)) / 2f

    private fun midpointY(event: MotionEvent): Float = (event.getY(0) + event.getY(1)) / 2f

    private fun clamp(value: Float): Float = when {
        value < 0f -> 0f
        value > 1f -> 1f
        else -> value
    }

    private companion object {
        const val LONG_PRESS_MS = 500L
        const val SLOP_PX = 16f
        const val THREE_FINGER_MS = 400L
        const val MAX_POINTERS = 10
        const val TAG_TOUCH = "SidetabTouch"
    }
}
