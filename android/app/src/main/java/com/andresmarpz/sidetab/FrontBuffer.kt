package com.andresmarpz.sidetab

import android.content.Context
import android.opengl.EGL14
import android.opengl.EGLConfig
import android.opengl.EGLContext
import android.opengl.EGLDisplay
import android.opengl.EGLSurface
import android.os.Build
import android.util.Log
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * The front-buffer device check (spec 02 §4) and the render-buffer switch (§5.1).
 *
 * The probe runs once per process and caches its answer by fingerprint: choosing the mutable config
 * only needs to work on the device it was proven on, and the answer must not change between runs.
 */
object FrontBuffer {
    /** EGL_MUTABLE_RENDER_BUFFER_BIT_KHR, an EGL_SURFACE_TYPE bit. */
    const val MUTABLE_RENDER_BUFFER_BIT = 0x1000

    /** EGL_FRONT_BUFFER_AUTO_REFRESH_ANDROID: the shared buffer keeps being scanned out. */
    const val FRONT_BUFFER_AUTO_REFRESH_ANDROID = 0x314C

    const val PREF_DISABLED = "frontDisabled"
    const val PREF_COPY = "frontCopy"

    private const val PREFS = "sidetab"
    private const val PREF_PROBE_PREFIX = "frontProbe:"

    @Volatile
    private var result: Boolean? = null

    private val done = CountDownLatch(1)

    private val lock = Any()
    private var started = false

    /** The probe's answer, or null while it runs and when it never ran. */
    fun cached(): Boolean? = result

    /** Waits for the probe to finish, at most [timeoutMs]; null when it has no answer yet. */
    fun await(timeoutMs: Long): Boolean? {
        if (result == null) {
            try {
                done.await(timeoutMs, TimeUnit.MILLISECONDS)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
            }
        }
        return result
    }

    /** Runs the probe on its own thread; a HELLO built before it finishes omits `present`. */
    fun prefetch(context: Context) {
        if (result != null) return
        synchronized(lock) {
            if (started || result != null) return
            started = true
        }
        val app = context.applicationContext
        Thread({
            val passed = try {
                probe(app)
            } catch (t: Throwable) {
                Log.w(TAG, "front probe: ${t.message}")
                false
            }
            result = passed
            done.countDown()
            Log.i(TAG, "front probe: ${if (passed) "ok" else "unavailable"} (${Build.MODEL})")
        }, "sidetab-front-probe").apply {
            isDaemon = true
            start()
        }
    }

    private fun probe(context: Context): Boolean {
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val key = PREF_PROBE_PREFIX + Build.FINGERPRINT
        if (prefs.contains(key)) return prefs.getBoolean(key, false)
        val passed = query()
        prefs.edit().putBoolean(key, passed).apply()
        return passed
    }

    private fun query(): Boolean {
        val display = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
        if (display == EGL14.EGL_NO_DISPLAY) return false
        val version = IntArray(2)
        if (!EGL14.eglInitialize(display, version, 0, version, 1)) return false
        // The display is refcounted on Android: this initialization is the app's own reference, so
        // the probe never terminates what a compositor on another thread already set up.
        val extensions = EGL14.eglQueryString(display, EGL14.EGL_EXTENSIONS).orEmpty()
        if (!extensions.contains("EGL_KHR_mutable_render_buffer")) return false
        if (!extensions.contains("EGL_ANDROID_front_buffer_auto_refresh")) return false
        val attribs = intArrayOf(
            EGL14.EGL_RED_SIZE, 8,
            EGL14.EGL_GREEN_SIZE, 8,
            EGL14.EGL_BLUE_SIZE, 8,
            EGL14.EGL_ALPHA_SIZE, 0,
            EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
            EGL14.EGL_SURFACE_TYPE, EGL14.EGL_WINDOW_BIT or MUTABLE_RENDER_BUFFER_BIT,
            EGL14.EGL_NONE,
        )
        val configs = arrayOfNulls<EGLConfig>(1)
        val count = IntArray(1)
        return EGL14.eglChooseConfig(display, attribs, 0, configs, 0, 1, count, 0) && count[0] >= 1
    }

    /**
     * Switches the current surface in place, on the render thread. A false result leaves the surface
     * as it was: the caller stays in queue mode.
     */
    fun apply(display: EGLDisplay, surface: EGLSurface, on: Boolean, autoRefresh: Boolean = on): Boolean {
        if (display == EGL14.EGL_NO_DISPLAY || surface == EGL14.EGL_NO_SURFACE) return false
        // Drop any error an earlier call left, so the check below names this switch.
        EGL14.eglGetError()
        val buffer = EGL14.eglSurfaceAttrib(
            display,
            surface,
            EGL14.EGL_RENDER_BUFFER,
            if (on) EGL14.EGL_SINGLE_BUFFER else EGL14.EGL_BACK_BUFFER,
        )
        val refresh = EGL14.eglSurfaceAttrib(
            display,
            surface,
            FRONT_BUFFER_AUTO_REFRESH_ANDROID,
            if (autoRefresh) EGL14.EGL_TRUE else EGL14.EGL_FALSE,
        )
        val error = EGL14.eglGetError()
        if (!buffer || !refresh || (on && error != EGL14.EGL_SUCCESS)) {
            Log.w(TAG, "eglSurfaceAttrib front=$on failed: 0x${Integer.toHexString(error)}")
            return false
        }
        return true
    }

    fun startAutoRefresh(display: EGLDisplay, surface: EGLSurface): Boolean =
        EGL14.eglSurfaceAttrib(display, surface, FRONT_BUFFER_AUTO_REFRESH_ANDROID, EGL14.EGL_TRUE)

    /** EGL_RENDER_BUFFER actually in use, queried after the swap that applies the switch. */
    fun renderBuffer(display: EGLDisplay, surface: EGLSurface): Int {
        if (display == EGL14.EGL_NO_DISPLAY || surface == EGL14.EGL_NO_SURFACE) {
            return EGL14.EGL_BACK_BUFFER
        }
        val value = IntArray(1)
        if (!EGL14.eglQuerySurface(display, surface, EGL14.EGL_RENDER_BUFFER, value, 0)) {
            return EGL14.EGL_BACK_BUFFER
        }
        return value[0]
    }

    /** Auto-refresh attribute if the driver can report it, null when it cannot be queried. */
    fun autoRefresh(display: EGLDisplay, surface: EGLSurface): Int? {
        if (display == EGL14.EGL_NO_DISPLAY || surface == EGL14.EGL_NO_SURFACE) return null
        val value = IntArray(1)
        return try {
            if (EGL14.eglQuerySurface(display, surface, FRONT_BUFFER_AUTO_REFRESH_ANDROID, value, 0)) value[0] else null
        } catch (_: Throwable) {
            null
        }
    }

    /** The GL config id, logged when front becomes active so a later run can compare buffers. */
    fun configId(display: EGLDisplay, context: EGLContext): Int {
        val value = IntArray(1)
        if (!EGL14.eglQueryContext(display, context, EGL14.EGL_CONFIG_ID, value, 0)) return 0
        return value[0]
    }

    private const val TAG = "Sidetab"
}
