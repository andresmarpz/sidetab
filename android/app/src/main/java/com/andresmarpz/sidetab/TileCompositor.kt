package com.andresmarpz.sidetab

import android.graphics.SurfaceTexture
import android.opengl.EGL14
import android.opengl.EGLConfig
import android.opengl.EGLContext
import android.opengl.EGLDisplay
import android.opengl.EGLExt
import android.opengl.EGLSurface
import android.opengl.GLES11Ext
import android.opengl.GLES20
import android.os.Handler
import android.os.HandlerThread
import android.os.Process
import android.os.SystemClock
import android.util.Log
import android.view.Surface
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.FloatBuffer
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * Draws every tile decoder's output into one full-picture surface with OpenGL ES.
 *
 * With one SurfaceView per tile, SurfaceFlinger has four YUV layers to place. This panel is
 * natively portrait, so each landscape tile needs a 90° rotation, and the display processor has a
 * single rotator: one tile went to the hardware and the other three, plus everything above them,
 * were composed on the GPU, which missed its deadline and added a frame or more before scan-out.
 * Composing the tiles here leaves SurfaceFlinger one RGBA layer, presents a set atomically (all
 * tiles in one buffer), and draws as soon as the set is complete instead of on the next
 * Choreographer frame.
 *
 * Decoders render into [tileSurfaces] (one SurfaceTexture each), and each frame is latched as it
 * arrives. After [TilePresenter] releases a set, [submit] waits until each of its tiles has
 * latched a frame with the set's timestamp, draws all tiles and swaps, then reports the swap time.
 */
class TileCompositor private constructor(
    private val tilesX: Int,
    private val tilesY: Int,
    private val tileWidth: Int,
    private val tileHeight: Int,
) : SetCompositor {
    private val tileCount = tilesX * tilesY
    private val thread = HandlerThread("sidetab-compose", Process.THREAD_PRIORITY_URGENT_DISPLAY).apply { start() }
    private val handler = Handler(thread.looper)

    private var eglDisplay: EGLDisplay = EGL14.EGL_NO_DISPLAY
    private var eglContext: EGLContext = EGL14.EGL_NO_CONTEXT
    private var eglSurface: EGLSurface = EGL14.EGL_NO_SURFACE
    private var program = 0
    private var positionLoc = 0
    private var texCoordLoc = 0
    private var texMatrixLoc = 0
    private var samplerLoc = 0
    private val textures = IntArray(tileCount)
    private val surfaceTextures = arrayOfNulls<SurfaceTexture>(tileCount)
    private val surfaces = arrayOfNulls<Surface>(tileCount)
    // Per tile, the timestamp of the latched frame. Frames are latched as they arrive: the
    // decoders' queues drop a frame that a newer one replaces before it is acquired, and then
    // signal only once, so counting arrivals would undercount.
    private val latchedNs = LongArray(tileCount) { Long.MIN_VALUE }
    private val hasFrame = BooleanArray(tileCount)
    private val texMatrix = FloatArray(16)
    private val quad: FloatBuffer = ByteBuffer.allocateDirect(QUAD.size * 4)
        .order(ByteOrder.nativeOrder()).asFloatBuffer().apply { put(QUAD).position(0) }

    /** Ready once every tile in [tiles] has latched a frame stamped [renderNs] or later. */
    private class Submission(val tiles: BooleanArray, val renderNs: Long, val deadlineMs: Long, val onShown: (Long) -> Unit)

    /** Sets waiting for their tiles' frames, oldest first. Touched only on the compose thread. */
    private val waiting = ArrayDeque<Submission>()
    private var released = false

    /** One input Surface per tile, in tile order. Valid until [release]. */
    val tileSurfaces: List<Surface>
        get() = surfaces.map { it!! }

    /**
     * A batch of buffers was released to [tileSurfaces] with timestamp [renderNs], [frames] per
     * tile. Draws once they have all arrived (or after a short deadline), then calls [onShown] on
     * the compose thread with the time the picture was queued to SurfaceFlinger (µs, nanoTime).
     */
    fun submit(frames: IntArray, renderNs: Long, onShown: (Long) -> Unit) {
        val tiles = BooleanArray(tileCount) { frames.getOrElse(it) { 0 } > 0 }
        handler.post {
            if (released) return@post
            waiting.addLast(Submission(tiles, renderNs, SystemClock.uptimeMillis() + FRAME_WAIT_MS, onShown))
            drain()
            if (waiting.isNotEmpty()) handler.postDelayed({ drain(force = true) }, FRAME_WAIT_MS)
        }
    }

    /** The tiles carry their own pts; the still bookkeeping is only used by the canvas compositor. */
    override fun submit(frames: IntArray, renderNs: Long, ptsUs: Long, onShown: (Long) -> Unit) {
        submit(frames, renderNs, onShown)
    }

    fun release() {
        val done = CountDownLatch(1)
        handler.post {
            released = true
            waiting.clear()
            for (st in surfaceTextures) st?.setOnFrameAvailableListener(null)
            for (s in surfaces) s?.release()
            for (st in surfaceTextures) st?.release()
            if (eglDisplay != EGL14.EGL_NO_DISPLAY) {
                EGL14.eglMakeCurrent(eglDisplay, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT)
                if (eglSurface != EGL14.EGL_NO_SURFACE) EGL14.eglDestroySurface(eglDisplay, eglSurface)
                if (eglContext != EGL14.EGL_NO_CONTEXT) EGL14.eglDestroyContext(eglDisplay, eglContext)
                EGL14.eglReleaseThread()
                EGL14.eglTerminate(eglDisplay)
            }
            eglDisplay = EGL14.EGL_NO_DISPLAY
            eglContext = EGL14.EGL_NO_CONTEXT
            eglSurface = EGL14.EGL_NO_SURFACE
            done.countDown()
        }
        // The output Surface belongs to a SurfaceView being destroyed: let go of it before
        // surfaceDestroyed returns.
        done.await(RELEASE_WAIT_MS, TimeUnit.MILLISECONDS)
        thread.quitSafely()
    }

    private fun onFrameAvailable(tile: Int) {
        if (released) return
        val st = surfaceTextures[tile] ?: return
        try {
            st.updateTexImage()
        } catch (t: Throwable) {
            Log.w(TAG, "updateTexImage tile $tile: ${t.message}")
            return
        }
        hasFrame[tile] = true
        latchedNs[tile] = st.timestamp
        drain()
    }

    /** Draws the oldest waiting batch once its frames are in (or its deadline passed). */
    private fun drain(force: Boolean = false) {
        while (waiting.isNotEmpty()) {
            val next = waiting.first()
            val now = SystemClock.uptimeMillis()
            if (!isReady(next) && now < next.deadlineMs && !(force && now >= next.deadlineMs - 1)) return
            // Fold batches queued behind it whose frames are also in: only the newest picture
            // matters, and the draw latches every arrived frame anyway.
            val shown = ArrayList<(Long) -> Unit>(2)
            shown.add(waiting.removeFirst().onShown)
            while (waiting.isNotEmpty() && isReady(waiting.first())) shown.add(waiting.removeFirst().onShown)
            drawAndSwap()
            val presentUs = System.nanoTime() / 1000L
            for (cb in shown) cb(presentUs)
        }
    }

    private fun isReady(submission: Submission): Boolean =
        (0 until tileCount).all { !submission.tiles[it] || latchedNs[it] >= submission.renderNs }

    private fun drawAndSwap() {
        GLES20.glViewport(0, 0, tileWidth * tilesX, tileHeight * tilesY)
        GLES20.glUseProgram(program)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glUniform1i(samplerLoc, 0)
        quad.position(0)
        GLES20.glVertexAttribPointer(positionLoc, 2, GLES20.GL_FLOAT, false, 16, quad)
        GLES20.glEnableVertexAttribArray(positionLoc)
        quad.position(2)
        GLES20.glVertexAttribPointer(texCoordLoc, 2, GLES20.GL_FLOAT, false, 16, quad)
        GLES20.glEnableVertexAttribArray(texCoordLoc)
        for (tile in 0 until tileCount) {
            val column = tile % tilesX
            val row = tile / tilesX
            // GL's origin is bottom-left; tile rows count from the top.
            GLES20.glViewport(
                column * tileWidth,
                (tilesY - 1 - row) * tileHeight,
                tileWidth,
                tileHeight,
            )
            if (!hasFrame[tile]) {
                GLES20.glEnable(GLES20.GL_SCISSOR_TEST)
                GLES20.glScissor(column * tileWidth, (tilesY - 1 - row) * tileHeight, tileWidth, tileHeight)
                GLES20.glClearColor(0f, 0f, 0f, 1f)
                GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
                GLES20.glDisable(GLES20.GL_SCISSOR_TEST)
                continue
            }
            surfaceTextures[tile]?.getTransformMatrix(texMatrix)
            GLES20.glUniformMatrix4fv(texMatrixLoc, 1, false, texMatrix, 0)
            GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, textures[tile])
            GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
        }
        EGLExt.eglPresentationTimeANDROID(eglDisplay, eglSurface, System.nanoTime())
        if (!EGL14.eglSwapBuffers(eglDisplay, eglSurface)) {
            Log.w(TAG, "eglSwapBuffers failed: 0x${Integer.toHexString(EGL14.eglGetError())}")
        }
    }

    private fun setUp(output: Surface): Boolean {
        eglDisplay = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
        if (eglDisplay == EGL14.EGL_NO_DISPLAY) return false
        val version = IntArray(2)
        if (!EGL14.eglInitialize(eglDisplay, version, 0, version, 1)) return false
        val attribs = intArrayOf(
            EGL14.EGL_RED_SIZE, 8,
            EGL14.EGL_GREEN_SIZE, 8,
            EGL14.EGL_BLUE_SIZE, 8,
            EGL14.EGL_ALPHA_SIZE, 0,
            EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
            EGL14.EGL_SURFACE_TYPE, EGL14.EGL_WINDOW_BIT,
            EGL14.EGL_NONE,
        )
        val configs = arrayOfNulls<EGLConfig>(1)
        val count = IntArray(1)
        if (!EGL14.eglChooseConfig(eglDisplay, attribs, 0, configs, 0, 1, count, 0) || count[0] < 1) return false
        val config = configs[0] ?: return false
        eglContext = EGL14.eglCreateContext(
            eglDisplay,
            config,
            EGL14.EGL_NO_CONTEXT,
            intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE),
            0,
        )
        if (eglContext == EGL14.EGL_NO_CONTEXT) return false
        eglSurface = EGL14.eglCreateWindowSurface(eglDisplay, config, output, intArrayOf(EGL14.EGL_NONE), 0)
        if (eglSurface == EGL14.EGL_NO_SURFACE) return false
        if (!EGL14.eglMakeCurrent(eglDisplay, eglSurface, eglSurface, eglContext)) return false
        // Never wait for vsync in eglSwapBuffers: SurfaceFlinger latches the newest buffer.
        EGL14.eglSwapInterval(eglDisplay, 0)

        program = buildProgram(VERTEX_SHADER, FRAGMENT_SHADER)
        if (program == 0) return false
        positionLoc = GLES20.glGetAttribLocation(program, "aPosition")
        texCoordLoc = GLES20.glGetAttribLocation(program, "aTexCoord")
        texMatrixLoc = GLES20.glGetUniformLocation(program, "uTexMatrix")
        samplerLoc = GLES20.glGetUniformLocation(program, "uTexture")

        GLES20.glGenTextures(tileCount, textures, 0)
        for (tile in 0 until tileCount) {
            GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, textures[tile])
            // Tiles are drawn 1:1, so nearest sampling is exact.
            GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_NEAREST)
            GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_NEAREST)
            GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
            GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
            val st = SurfaceTexture(textures[tile])
            st.setDefaultBufferSize(tileWidth, tileHeight)
            st.setOnFrameAvailableListener({ onFrameAvailable(tile) }, handler)
            surfaceTextures[tile] = st
            surfaces[tile] = Surface(st)
        }
        GLES20.glDisable(GLES20.GL_DEPTH_TEST)
        GLES20.glDisable(GLES20.GL_BLEND)
        GLES20.glViewport(0, 0, tileWidth * tilesX, tileHeight * tilesY)
        GLES20.glClearColor(0f, 0f, 0f, 1f)
        GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
        EGL14.eglSwapBuffers(eglDisplay, eglSurface)
        return true
    }

    private fun buildProgram(vertex: String, fragment: String): Int {
        fun compile(type: Int, source: String): Int {
            val shader = GLES20.glCreateShader(type)
            GLES20.glShaderSource(shader, source)
            GLES20.glCompileShader(shader)
            val ok = IntArray(1)
            GLES20.glGetShaderiv(shader, GLES20.GL_COMPILE_STATUS, ok, 0)
            if (ok[0] == 0) {
                Log.w(TAG, "shader: ${GLES20.glGetShaderInfoLog(shader)}")
                GLES20.glDeleteShader(shader)
                return 0
            }
            return shader
        }
        val vs = compile(GLES20.GL_VERTEX_SHADER, vertex)
        val fs = compile(GLES20.GL_FRAGMENT_SHADER, fragment)
        if (vs == 0 || fs == 0) return 0
        val prog = GLES20.glCreateProgram()
        GLES20.glAttachShader(prog, vs)
        GLES20.glAttachShader(prog, fs)
        GLES20.glLinkProgram(prog)
        val ok = IntArray(1)
        GLES20.glGetProgramiv(prog, GLES20.GL_LINK_STATUS, ok, 0)
        if (ok[0] == 0) {
            Log.w(TAG, "program: ${GLES20.glGetProgramInfoLog(prog)}")
            return 0
        }
        return prog
    }

    companion object {
        private const val TAG = "Sidetab"

        /** Longest a set waits for its tiles' frames before it is drawn with what has arrived. */
        private const val FRAME_WAIT_MS = 8L
        private const val RELEASE_WAIT_MS = 1000L
        private const val SETUP_WAIT_MS = 2000L

        // x, y, s, t: a full-viewport strip; the SurfaceTexture matrix maps s,t into the buffer.
        private val QUAD = floatArrayOf(
            -1f, -1f, 0f, 0f,
            1f, -1f, 1f, 0f,
            -1f, 1f, 0f, 1f,
            1f, 1f, 1f, 1f,
        )

        private const val VERTEX_SHADER = """
            attribute vec4 aPosition;
            attribute vec4 aTexCoord;
            uniform mat4 uTexMatrix;
            varying vec2 vTexCoord;
            void main() {
                gl_Position = aPosition;
                vTexCoord = (uTexMatrix * aTexCoord).xy;
            }
        """

        private const val FRAGMENT_SHADER = """
            #extension GL_OES_EGL_image_external : require
            precision mediump float;
            varying vec2 vTexCoord;
            uniform samplerExternalOES uTexture;
            void main() {
                gl_FragColor = texture2D(uTexture, vTexCoord);
            }
        """

        /**
         * Builds a compositor drawing into [output] (sized tileWidth*tilesX by tileHeight*tilesY).
         * Returns null when EGL setup fails; the caller then falls back to one Surface per tile.
         */
        fun create(output: Surface, tilesX: Int, tilesY: Int, tileWidth: Int, tileHeight: Int): TileCompositor? {
            val compositor = TileCompositor(tilesX, tilesY, tileWidth, tileHeight)
            val latch = CountDownLatch(1)
            var ok = false
            compositor.handler.post {
                ok = try {
                    compositor.setUp(output)
                } catch (t: Throwable) {
                    Log.w(TAG, "compositor setup failed: ${t.message}")
                    false
                }
                latch.countDown()
            }
            if (!latch.await(SETUP_WAIT_MS, TimeUnit.MILLISECONDS) || !ok) {
                Log.w(TAG, "compositor unavailable; using one surface per tile")
                compositor.release()
                return null
            }
            Log.i(TAG, "compositor ${tilesX}x$tilesY tiles of ${tileWidth}x$tileHeight")
            return compositor
        }
    }
}
