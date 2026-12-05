package com.andresmarpz.sidetab

import android.os.SystemClock
import android.view.MotionEvent
import android.view.View
import kotlin.math.abs
import kotlin.math.hypot

/**
 * One finger is a direct pointer, a 500 ms hold is a right click, two fingers scroll, three fingers
 * toggle the stats overlay. Coordinates are normalized inside the video picture.
 */
class TouchInput(
    private val send: (ByteArray) -> Unit,
    private val onThreeFingerTap: () -> Unit,
) : View.OnTouchListener {

    private enum class Mode { IDLE, POINTER, SCROLL }

    private var mode = Mode.IDLE
    private var downTime = 0L
    private var downX = 0f
    private var downY = 0f
    private var lastX = 0f
    private var lastY = 0f
    private var moved = false

    /** Movement of each finger since it went down, in pixels, for the three-finger tap test. */
    private val travel = FloatArray(MAX_POINTERS)
    private val lastPointerX = FloatArray(MAX_POINTERS)
    private val lastPointerY = FloatArray(MAX_POINTERS)
    private var pointersSeen = 0
    private var longPressFired = false
    private var threeFinger = false
    private var threeFingerTime = 0L
    private var lastMidX = 0f
    private var lastMidY = 0f
    private var scrollX = 0f
    private var scrollY = 0f
    private var videoWidth = 1920
    private var videoHeight = 1200
    private var view: View? = null

    private val longPress = Runnable { fireLongPress() }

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
            MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> onUp(v, event)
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
        travel.fill(0f)
        pointersSeen = 0
        trackPointers(event, reset = true)
        sendPointer(Protocol.PHASE_DOWN, event.x, event.y)
        v.postDelayed(longPress, LONG_PRESS_MS)
    }

    private fun onFingerDown(v: View, event: MotionEvent) {
        v.removeCallbacks(longPress)
        trackPointers(event, reset = true)
        if (event.pointerCount >= 3) {
            if (mode == Mode.POINTER) sendPointer(Protocol.PHASE_UP, lastX, lastY)
            mode = Mode.IDLE
            threeFinger = true
            threeFingerTime = SystemClock.uptimeMillis()
            return
        }
        if (mode == Mode.POINTER) sendPointer(Protocol.PHASE_UP, lastX, lastY)
        mode = Mode.SCROLL
        lastMidX = midpointX(event)
        lastMidY = midpointY(event)
        scrollX = 0f
        scrollY = 0f
    }

    private fun onMove(event: MotionEvent) {
        trackPointers(event, reset = false)
        if (mode == Mode.POINTER) {
            val x = event.x
            val y = event.y
            if (hypot(x - downX, y - downY) > SLOP_PX) moved = true
            lastX = x
            lastY = y
            sendPointer(Protocol.PHASE_MOVE, x, y)
            return
        }
        if (mode != Mode.SCROLL || event.pointerCount < 2) return
        val midX = midpointX(event)
        val midY = midpointY(event)
        val width = view?.width ?: return
        val height = view?.height ?: return
        if (width <= 0 || height <= 0) return
        scrollX += (midX - lastMidX) * videoWidth / width
        scrollY += (midY - lastMidY) * videoHeight / height
        lastMidX = midX
        lastMidY = midY
        val dx = if (abs(scrollX) >= 1f) scrollX.toInt().toFloat() else 0f
        val dy = if (abs(scrollY) >= 1f) scrollY.toInt().toFloat() else 0f
        if (dx == 0f && dy == 0f) return
        scrollX -= dx
        scrollY -= dy
        send(Protocol.scroll(dx, dy))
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
            val quick = SystemClock.uptimeMillis() - threeFingerTime <= THREE_FINGER_MS
            val still = travel.take(pointersSeen).all { it < SLOP_PX }
            threeFinger = false
            mode = Mode.IDLE
            if (quick && still) onThreeFingerTap()
            return
        }
        if (mode == Mode.POINTER && !longPressFired) {
            sendPointer(Protocol.PHASE_UP, event.x, event.y)
        }
        mode = Mode.IDLE
    }

    /** Adds each finger's movement since the last event, so a drag is never a tap. */
    private fun trackPointers(event: MotionEvent, reset: Boolean) {
        val count = minOf(event.pointerCount, MAX_POINTERS)
        pointersSeen = maxOf(pointersSeen, count)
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
        sendPointer(Protocol.PHASE_UP, lastX, lastY)
        val width = view?.width ?: return
        val height = view?.height ?: return
        if (width <= 0 || height <= 0) return
        send(Protocol.rightClick(clamp(downX / width), clamp(downY / height)))
    }

    private fun sendPointer(phase: Int, x: Float, y: Float) {
        val width = view?.width ?: return
        val height = view?.height ?: return
        if (width <= 0 || height <= 0) return
        send(Protocol.pointer(phase, clamp(x / width), clamp(y / height)))
    }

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
    }
}
