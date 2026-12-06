package com.andresmarpz.sidetab.presentlab

import android.opengl.EGL14
import android.opengl.EGLConfig
import android.opengl.EGLContext
import android.opengl.EGLDisplay
import android.opengl.EGLExt
import android.opengl.EGLSurface
import android.opengl.GLES20
import android.util.Log
import android.view.Surface

/**
 * An EGL window surface on the view's surface, optionally switched to front-buffer rendering
 * (EGL_KHR_mutable_render_buffer) so every frame lands in the buffer being scanned out.
 */
internal class EglWindow(window: Surface, singleBufferRequested: Boolean) {

    private val display: EGLDisplay
    private val context: EGLContext
    private val eglSurface: EGLSurface
    private val presentationTime: Boolean

    val renderBufferLabel: String
    val singleBuffer: Boolean

    val width: Int get() = query(EGL14.EGL_WIDTH)
    val height: Int get() = query(EGL14.EGL_HEIGHT)

    init {
        display = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
        check(display != EGL14.EGL_NO_DISPLAY) { "no EGL display" }
        val version = IntArray(2)
        check(EGL14.eglInitialize(display, version, 0, version, 1)) { "eglInitialize: ${error()}" }

        val extensions = EGL14.eglQueryString(display, EGL14.EGL_EXTENSIONS).orEmpty()
        presentationTime = extensions.contains("EGL_ANDROID_presentation_time")
        val mutableSupported = extensions.contains("EGL_KHR_mutable_render_buffer")
        Log.i(
            TAG,
            "egl mutable_render_buffer=$mutableSupported" +
                " front_buffer_auto_refresh=${extensions.contains("EGL_ANDROID_front_buffer_auto_refresh")}" +
                " presentation_time=$presentationTime",
        )

        var config = if (singleBufferRequested && mutableSupported) {
            chooseConfig(EGL14.EGL_WINDOW_BIT or MUTABLE_RENDER_BUFFER_BIT)
        } else {
            null
        }
        val mutable = config != null
        if (singleBufferRequested && !mutable) {
            Log.w(TAG, "no EGL_KHR_mutable_render_buffer config; falling back to double buffering")
        }
        if (config == null) {
            config = chooseConfig(EGL14.EGL_WINDOW_BIT)
                ?: error("no EGL window config: ${error()}")
        }

        context = EGL14.eglCreateContext(
            display,
            config,
            EGL14.EGL_NO_CONTEXT,
            intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 3, EGL14.EGL_NONE),
            0,
        )
        check(context != EGL14.EGL_NO_CONTEXT) { "eglCreateContext: ${error()}" }

        eglSurface = EGL14.eglCreateWindowSurface(display, config, window, intArrayOf(EGL14.EGL_NONE), 0)
        check(eglSurface != EGL14.EGL_NO_SURFACE) { "eglCreateWindowSurface: ${error()}" }
        check(EGL14.eglMakeCurrent(display, eglSurface, eglSurface, context)) { "eglMakeCurrent: ${error()}" }
        check(EGL14.eglSwapInterval(display, 0)) { "eglSwapInterval: ${error()}" }

        if (singleBufferRequested && mutable) {
            val renderBuffer = EGL14.eglSurfaceAttrib(display, eglSurface, EGL14.EGL_RENDER_BUFFER, EGL14.EGL_SINGLE_BUFFER)
            checkEgl("eglSurfaceAttrib(EGL_RENDER_BUFFER)", renderBuffer)
            val refresh = EGL14.eglSurfaceAttrib(display, eglSurface, FRONT_BUFFER_AUTO_REFRESH_ANDROID, EGL14.EGL_TRUE)
            checkEgl("eglSurfaceAttrib(FRONT_BUFFER_AUTO_REFRESH)", refresh)
            // The render-buffer switch applies at the next swap, so show one frame before asking.
            GLES20.glClearColor(0f, 0f, 0f, 1f)
            GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
            swap(null)
        }

        val renderBuffer = query(EGL14.EGL_RENDER_BUFFER)
        singleBuffer = renderBuffer == EGL14.EGL_SINGLE_BUFFER
        renderBufferLabel = when (renderBuffer) {
            EGL14.EGL_SINGLE_BUFFER -> "SINGLE_BUFFER"
            EGL14.EGL_BACK_BUFFER -> "BACK_BUFFER"
            else -> "0x" + Integer.toHexString(renderBuffer)
        }
        Log.i(TAG, "render buffer = $renderBufferLabel (single buffer requested=$singleBufferRequested)")
    }

    fun swap(presentAt: Long?) {
        if (presentAt != null && presentationTime) {
            EGLExt.eglPresentationTimeANDROID(display, eglSurface, presentAt)
        }
        if (!EGL14.eglSwapBuffers(display, eglSurface)) {
            Log.e(TAG, "eglSwapBuffers failed: ${error()}")
        }
    }

    fun release() {
        EGL14.eglMakeCurrent(display, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT)
        EGL14.eglDestroySurface(display, eglSurface)
        EGL14.eglDestroyContext(display, context)
        EGL14.eglReleaseThread()
        EGL14.eglTerminate(display)
    }

    private fun chooseConfig(surfaceType: Int): EGLConfig? {
        val attribs = intArrayOf(
            EGL14.EGL_RENDERABLE_TYPE, EGL_OPENGL_ES3_BIT,
            EGL14.EGL_SURFACE_TYPE, surfaceType,
            EGL14.EGL_RED_SIZE, 8,
            EGL14.EGL_GREEN_SIZE, 8,
            EGL14.EGL_BLUE_SIZE, 8,
            EGL14.EGL_ALPHA_SIZE, 8,
            EGL14.EGL_DEPTH_SIZE, 0,
            EGL14.EGL_STENCIL_SIZE, 0,
            EGL14.EGL_NONE,
        )
        val configs = arrayOfNulls<EGLConfig>(64)
        val count = IntArray(1)
        if (!EGL14.eglChooseConfig(display, attribs, 0, configs, 0, configs.size, count, 0) || count[0] == 0) {
            return null
        }
        return configs[0]
    }

    private fun query(attribute: Int): Int {
        val value = IntArray(1)
        EGL14.eglQuerySurface(display, eglSurface, attribute, value, 0)
        return value[0]
    }

    private fun checkEgl(what: String, ok: Boolean) {
        val err = error()
        if (!ok || err != EGL14.EGL_SUCCESS) {
            Log.e(TAG, "$what failed: ok=$ok error=0x${Integer.toHexString(err)}")
        }
    }

    private fun error(): Int = EGL14.eglGetError()

    private companion object {
        const val TAG = "PresentLab"
        const val EGL_OPENGL_ES3_BIT = 0x0040
        const val MUTABLE_RENDER_BUFFER_BIT = 0x1000
        const val FRONT_BUFFER_AUTO_REFRESH_ANDROID = 0x314C
    }
}
