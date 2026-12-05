package com.andresmarpz.sidetab

import org.junit.Assert.assertEquals
import org.junit.Test

class ThreeFingerGestureTest {

    private val xs = floatArrayOf(300f, 500f, 700f)
    private val ys = floatArrayOf(400f, 400f, 400f)

    private fun gesture() = ThreeFingerGesture(swipePx = 60f, tapPx = 16f, tapMs = 400)

    private fun moved(dx: Float, dy: Float): Pair<FloatArray, FloatArray> = Pair(
        FloatArray(xs.size) { xs[it] + dx },
        FloatArray(ys.size) { ys[it] + dy },
    )

    @Test
    fun `swipe left is the next computer`() {
        val subject = gesture()
        subject.start(0L, xs, ys)
        subject.move(moved(-80f, 0f).first, moved(-80f, 0f).second)
        subject.move(moved(-180f, 0f).first, moved(-180f, 0f).second)
        assertEquals(ThreeFingerGesture.Result.SWIPE_LEFT, subject.end(350L))
    }

    @Test
    fun `swipe right is the previous computer`() {
        val subject = gesture()
        subject.start(0L, xs, ys)
        subject.move(moved(90f, 0f).first, moved(90f, 0f).second)
        subject.move(moved(170f, 0f).first, moved(170f, 0f).second)
        assertEquals(ThreeFingerGesture.Result.SWIPE_RIGHT, subject.end(350L))
    }

    @Test
    fun `swipe down opens the host list`() {
        val subject = gesture()
        subject.start(0L, xs, ys)
        subject.move(moved(10f, 100f).first, moved(10f, 100f).second)
        subject.move(moved(20f, 220f).first, moved(20f, 220f).second)
        assertEquals(ThreeFingerGesture.Result.SWIPE_DOWN, subject.end(350L))
    }

    @Test
    fun `a quick still three finger touch is a tap`() {
        val subject = gesture()
        subject.start(0L, xs, ys)
        subject.move(moved(4f, 3f).first, moved(4f, 3f).second)
        assertEquals(ThreeFingerGesture.Result.TAP, subject.end(180L))
    }

    @Test
    fun `a slow still touch is nothing`() {
        val subject = gesture()
        subject.start(0L, xs, ys)
        assertEquals(ThreeFingerGesture.Result.NONE, subject.end(900L))
    }

    @Test
    fun `movement below the swipe threshold is nothing`() {
        val subject = gesture()
        subject.start(0L, xs, ys)
        subject.move(moved(30f, 0f).first, moved(30f, 0f).second)
        subject.move(moved(50f, 0f).first, moved(50f, 0f).second)
        assertEquals(ThreeFingerGesture.Result.NONE, subject.end(300L))
    }

    @Test
    fun `a mostly horizontal diagonal switches`() {
        val subject = gesture()
        subject.start(0L, xs, ys)
        subject.move(moved(-70f, 30f).first, moved(-70f, 30f).second)
        subject.move(moved(-150f, 60f).first, moved(-150f, 60f).second)
        assertEquals(ThreeFingerGesture.Result.SWIPE_LEFT, subject.end(300L))
    }

    @Test
    fun `a finger leaving before the end still switches`() {
        val subject = gesture()
        subject.start(0L, xs, ys)
        subject.move(moved(-170f, 0f).first, moved(-170f, 0f).second)
        subject.move(floatArrayOf(140f, 360f), floatArrayOf(400f, 400f))
        assertEquals(ThreeFingerGesture.Result.SWIPE_LEFT, subject.end(300L))
    }

    @Test
    fun `cancel fires nothing`() {
        val subject = gesture()
        subject.start(0L, xs, ys)
        subject.move(moved(-200f, 0f).first, moved(-200f, 0f).second)
        subject.cancel()
        assertEquals(ThreeFingerGesture.Result.NONE, subject.end(300L))
    }
}
