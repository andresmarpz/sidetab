package com.andresmarpz.sidetab.presentlab

import android.opengl.GLES20
import android.opengl.GLES30
import android.util.Log
import java.nio.Buffer
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.Locale
import kotlin.random.Random

/** Times texture uploads of increasing size through a direct buffer and through a PBO. */
internal class UploadBench(private val egl: EglWindow) {

    private val width = TEXTURE_WIDTH
    private val height = TEXTURE_HEIGHT
    private var vbo = 0
    private var program = 0
    private var position = 0

    fun run() {
        GLES20.glViewport(0, 0, egl.width, egl.height)
        GLES20.glDisable(GLES20.GL_BLEND)
        GLES20.glPixelStorei(GLES20.GL_UNPACK_ALIGNMENT, 1)

        program = buildProgram()
        vbo = buildQuad()
        position = GLES20.glGetAttribLocation(program, "aPos")
        val texture = buildTexture(width, height)

        GLES20.glUseProgram(program)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, texture)
        GLES20.glUniform1i(GLES20.glGetUniformLocation(program, "uTex"), 0)
        Log.i(TAG, "upload texture ${width}x$height max=${maxTextureSize()}")

        for ((rectWidth, rectHeight) in SIZES) {
            val bytes = rectWidth * rectHeight * 4
            val data = ByteArray(bytes).also { Random(0x5EED).nextBytes(it) }
            val x = (width - rectWidth) / 2
            val y = (height - rectHeight) / 2
            direct(rectWidth, rectHeight, x, y, data)
            pbo(rectWidth, rectHeight, x, y, data)
        }

        fullScreenDraw()
        Log.i(TAG, "upload done")
    }

    private fun direct(rectWidth: Int, rectHeight: Int, x: Int, y: Int, data: ByteArray) {
        GLES20.glBindBuffer(GLES30.GL_PIXEL_UNPACK_BUFFER, 0)
        val buffer = ByteBuffer.allocateDirect(data.size).order(ByteOrder.nativeOrder())
        buffer.put(data)
        val samples = LongArray(REPS)
        for (rep in 0 until REPS) {
            buffer.position(0)
            val start = System.nanoTime()
            GLES20.glTexSubImage2D(
                GLES20.GL_TEXTURE_2D,
                0,
                x,
                y,
                rectWidth,
                rectHeight,
                GLES20.GL_RGBA,
                GLES20.GL_UNSIGNED_BYTE,
                buffer,
            )
            drawQuad()
            GLES20.glFinish()
            samples[rep] = System.nanoTime() - start
        }
        log("direct", rectWidth, rectHeight, data.size, samples)
    }

    private fun pbo(rectWidth: Int, rectHeight: Int, x: Int, y: Int, data: ByteArray) {
        val handle = IntArray(1)
        GLES20.glGenBuffers(1, handle, 0)
        GLES20.glBindBuffer(GLES30.GL_PIXEL_UNPACK_BUFFER, handle[0])
        GLES20.glBufferData(GLES30.GL_PIXEL_UNPACK_BUFFER, data.size, null, GLES20.GL_STREAM_DRAW)
        checkGlError("pbo glBufferData")
        val samples = LongArray(REPS)
        for (rep in 0 until REPS) {
            val start = System.nanoTime()
            val mapped = GLES30.glMapBufferRange(
                GLES30.GL_PIXEL_UNPACK_BUFFER,
                0,
                data.size,
                GLES30.GL_MAP_WRITE_BIT or GLES30.GL_MAP_INVALIDATE_BUFFER_BIT,
            ) as ByteBuffer?
            check(mapped != null) { "glMapBufferRange failed" }
            mapped.clear()
            mapped.put(data)
            GLES30.glUnmapBuffer(GLES30.GL_PIXEL_UNPACK_BUFFER)
            // A null pixels pointer is PBO offset 0; the Android binding has no offset overload.
            GLES20.glTexSubImage2D(
                GLES20.GL_TEXTURE_2D,
                0,
                x,
                y,
                rectWidth,
                rectHeight,
                GLES20.GL_RGBA,
                GLES20.GL_UNSIGNED_BYTE,
                null as Buffer?,
            )
            drawQuad()
            GLES20.glFinish()
            samples[rep] = System.nanoTime() - start
        }
        GLES20.glBindBuffer(GLES30.GL_PIXEL_UNPACK_BUFFER, 0)
        GLES20.glDeleteBuffers(1, handle, 0)
        log("pbo", rectWidth, rectHeight, data.size, samples)
    }

    private fun fullScreenDraw() {
        val samples = LongArray(REPS)
        for (rep in 0 until REPS) {
            val start = System.nanoTime()
            drawQuad()
            GLES20.glFinish()
            samples[rep] = System.nanoTime() - start
        }
        samples.sort()
        Log.i(
            TAG,
            String.format(
                Locale.US,
                "upload fullscreen %dx%d p50=%.3f ms p95=%.3f ms",
                width,
                height,
                percentile(samples, 0.50) / 1e6,
                percentile(samples, 0.95) / 1e6,
            ),
        )
    }

    private fun log(path: String, rectWidth: Int, rectHeight: Int, bytes: Int, samples: LongArray) {
        samples.sort()
        val p50 = percentile(samples, 0.50)
        Log.i(
            TAG,
            String.format(
                Locale.US,
                "upload path=%s size=%dx%d p50=%.3f ms p95=%.3f ms MBps=%.1f",
                path,
                rectWidth,
                rectHeight,
                p50 / 1e6,
                percentile(samples, 0.95) / 1e6,
                bytes.toDouble() / (p50 / 1e9) / 1e6,
            ),
        )
    }

    private fun drawQuad() {
        GLES20.glBindBuffer(GLES20.GL_ARRAY_BUFFER, vbo)
        GLES20.glEnableVertexAttribArray(position)
        GLES20.glVertexAttribPointer(position, 2, GLES20.GL_FLOAT, false, 0, 0)
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
        GLES20.glDisableVertexAttribArray(position)
        GLES20.glBindBuffer(GLES20.GL_ARRAY_BUFFER, 0)
    }

    private fun buildQuad(): Int {
        val vertices = floatArrayOf(-1f, -1f, 1f, -1f, -1f, 1f, 1f, 1f)
        val buffer = ByteBuffer.allocateDirect(vertices.size * 4).order(ByteOrder.nativeOrder()).asFloatBuffer()
        buffer.put(vertices)
        buffer.position(0)
        val handle = IntArray(1)
        GLES20.glGenBuffers(1, handle, 0)
        GLES20.glBindBuffer(GLES20.GL_ARRAY_BUFFER, handle[0])
        GLES20.glBufferData(GLES20.GL_ARRAY_BUFFER, vertices.size * 4, buffer, GLES20.GL_STATIC_DRAW)
        GLES20.glBindBuffer(GLES20.GL_ARRAY_BUFFER, 0)
        return handle[0]
    }

    private fun buildTexture(textureWidth: Int, textureHeight: Int): Int {
        val handle = IntArray(1)
        GLES20.glGenTextures(1, handle, 0)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, handle[0])
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_NEAREST)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
        GLES30.glTexStorage2D(GLES20.GL_TEXTURE_2D, 1, GLES30.GL_RGBA8, textureWidth, textureHeight)
        checkGlError("glTexStorage2D")
        return handle[0]
    }

    private fun buildProgram(): Int {
        val vertex = compile(GLES20.GL_VERTEX_SHADER, VERTEX_SHADER)
        val fragment = compile(GLES20.GL_FRAGMENT_SHADER, FRAGMENT_SHADER)
        val handle = GLES20.glCreateProgram()
        GLES20.glAttachShader(handle, vertex)
        GLES20.glAttachShader(handle, fragment)
        GLES20.glLinkProgram(handle)
        val status = IntArray(1)
        GLES20.glGetProgramiv(handle, GLES20.GL_LINK_STATUS, status, 0)
        if (status[0] == 0) {
            error("link failed: ${GLES20.glGetProgramInfoLog(handle)}")
        }
        GLES20.glDeleteShader(vertex)
        GLES20.glDeleteShader(fragment)
        return handle
    }

    private fun compile(type: Int, source: String): Int {
        val shader = GLES20.glCreateShader(type)
        GLES20.glShaderSource(shader, source)
        GLES20.glCompileShader(shader)
        val status = IntArray(1)
        GLES20.glGetShaderiv(shader, GLES20.GL_COMPILE_STATUS, status, 0)
        if (status[0] == 0) {
            error("shader compile failed: ${GLES20.glGetShaderInfoLog(shader)}")
        }
        return shader
    }

    private fun maxTextureSize(): Int {
        val size = IntArray(1)
        GLES20.glGetIntegerv(GLES20.GL_MAX_TEXTURE_SIZE, size, 0)
        return size[0]
    }

    private fun checkGlError(what: String) {
        val error = GLES20.glGetError()
        if (error != GLES20.GL_NO_ERROR) {
            Log.e(TAG, "$what: gl error 0x${Integer.toHexString(error)}")
        }
    }

    private companion object {
        const val TAG = "PresentLab"
        const val TEXTURE_WIDTH = 2400
        const val TEXTURE_HEIGHT = 1600
        const val REPS = 50
        val SIZES = listOf(64 to 64, 256 to 256, 600 to 400, 1200 to 800, 2400 to 1600)

        const val VERTEX_SHADER = """
            attribute vec2 aPos;
            varying vec2 vUV;
            void main() {
                vUV = aPos * 0.5 + 0.5;
                gl_Position = vec4(aPos, 0.0, 1.0);
            }
        """

        const val FRAGMENT_SHADER = """
            precision mediump float;
            varying vec2 vUV;
            uniform sampler2D uTex;
            void main() {
                gl_FragColor = texture2D(uTex, vUV);
            }
        """
    }
}
