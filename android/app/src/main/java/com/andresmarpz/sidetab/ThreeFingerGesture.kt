package com.andresmarpz.sidetab

import kotlin.math.abs
import kotlin.math.hypot

/**
 * Recognizes three-finger swipes and taps from pointer positions, free of Android classes so it
 * can be tested on the JVM. A gesture starts when the third finger lands; movement is measured
 * on the centroid, and a finger leaving early does not end the recognition.
 *
 * Directions are named after where the fingers go: a left swipe moves to the next computer, a
 * right swipe to the previous one, and a downward swipe opens the host list.
 */
class ThreeFingerGesture(
    private val swipePx: Float,
    private val tapPx: Float,
    private val tapMs: Long,
) {

    enum class Result { NONE, SWIPE_LEFT, SWIPE_RIGHT, SWIPE_DOWN, TAP }

    private var active = false
    private var startMs = 0L
    private var startX = 0f
    private var startY = 0f
    private var lastX = 0f
    private var lastY = 0f
    private var fingers = 0
    private var travel = FloatArray(0)
    private var fingerX = FloatArray(0)
    private var fingerY = FloatArray(0)

    fun start(timeMs: Long, xs: FloatArray, ys: FloatArray) {
        if (xs.isEmpty()) {
            active = false
            return
        }
        active = true
        startMs = timeMs
        fingers = xs.size
        startX = average(xs)
        startY = average(ys)
        lastX = startX
        lastY = startY
        travel = FloatArray(fingers)
        fingerX = xs.copyOf()
        fingerY = ys.copyOf()
    }

    fun move(xs: FloatArray, ys: FloatArray) {
        if (!active || xs.size < 3) return
        val count = minOf(xs.size, travel.size)
        for (index in 0 until count) {
            travel[index] += hypot(xs[index] - fingerX[index], ys[index] - fingerY[index])
        }
        if (xs.size != travel.size) {
            val grown = FloatArray(xs.size)
            System.arraycopy(travel, 0, grown, 0, count)
            travel = grown
        }
        fingerX = xs.copyOf()
        fingerY = ys.copyOf()
        fingers = xs.size
        lastX = average(xs)
        lastY = average(ys)
    }

    /**
     * The last finger lifted. The centroid of the last move decides, because the final pointer
     * count is one and its position says nothing about where three fingers went.
     */
    fun end(timeMs: Long): Result {
        if (!active) return Result.NONE
        active = false
        val dx = lastX - startX
        val dy = lastY - startY
        val elapsed = timeMs - startMs
        val still = abs(dx) < tapPx && abs(dy) < tapPx &&
            travel.all { it < tapPx }
        if (still && elapsed <= tapMs) return Result.TAP
        if (abs(dx) >= swipePx && abs(dx) > abs(dy)) {
            return if (dx < 0) Result.SWIPE_LEFT else Result.SWIPE_RIGHT
        }
        if (dy >= swipePx && abs(dy) > abs(dx)) return Result.SWIPE_DOWN
        return Result.NONE
    }

    fun cancel() {
        active = false
    }

    private fun average(values: FloatArray): Float {
        var sum = 0f
        for (value in values) sum += value
        return sum / values.size
    }
}
