package com.andresmarpz.sidetab

import org.junit.Assert.assertEquals
import org.junit.Test

class VideoDecoderSizeActionTest {

    private fun action(
        newWidth: Int,
        newHeight: Int,
        keyframe: Boolean = true,
        curWidth: Int = 1632,
        curHeight: Int = 1088,
        adaptiveMaxWidth: Int = 1632,
        adaptiveMaxHeight: Int = 1088,
        adaptiveOk: Boolean = true,
    ) = sizeAction(
        curWidth = curWidth,
        curHeight = curHeight,
        newWidth = newWidth,
        newHeight = newHeight,
        keyframe = keyframe,
        adaptiveMaxWidth = adaptiveMaxWidth,
        adaptiveMaxHeight = adaptiveMaxHeight,
        adaptiveOk = adaptiveOk,
    )

    @Test
    fun `same size decodes without a decision`() {
        assertEquals(SizeAction.SAME, action(1632, 1088, keyframe = false))
    }

    @Test
    fun `smaller keyframe switches the adaptive codec in place`() {
        assertEquals(SizeAction.ADAPTIVE_SWITCH, action(1200, 800))
    }

    @Test
    fun `smaller frame without a keyframe is dropped`() {
        assertEquals(SizeAction.DROP_REQUEST_KEY, action(1200, 800, keyframe = false))
    }

    @Test
    fun `size above the adaptive maximum reconfigures`() {
        assertEquals(SizeAction.RECONFIGURE, action(1920, 1088))
    }

    @Test
    fun `height above the adaptive maximum reconfigures`() {
        assertEquals(SizeAction.RECONFIGURE, action(1200, 1200))
    }

    @Test
    fun `no adaptive maximum reconfigures`() {
        assertEquals(
            SizeAction.RECONFIGURE,
            action(1200, 800, adaptiveMaxWidth = 0, adaptiveMaxHeight = 0),
        )
    }

    @Test
    fun `rejected adaptive keys reconfigure`() {
        assertEquals(SizeAction.RECONFIGURE, action(1200, 800, adaptiveOk = false))
    }

    @Test
    fun `a size before the first codec config reconfigures`() {
        assertEquals(SizeAction.RECONFIGURE, action(1632, 1088, curWidth = 0, curHeight = 0))
    }
}
