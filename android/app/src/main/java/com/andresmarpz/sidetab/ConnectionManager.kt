package com.andresmarpz.sidetab

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

/**
 * Keeps a socket to the Mac alive: tries USB (adb reverse on 127.0.0.1) first, then NSD discovery.
 * All socket IO runs off the main thread.
 */
class ConnectionManager(context: Context, private val listener: Listener) {

    interface Listener {
        /** Called on the main thread. */
        fun onStatus(title: String, subtitle: String, fade: Boolean)
        fun onConfig(config: VideoConfig)
    }

    private val appContext = context.applicationContext
    private val prefs = appContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
    private val main = Handler(Looper.getMainLooper())

    private val outgoing = LinkedBlockingQueue<ByteArray>()

    @Volatile
    private var running = false

    @Volatile
    private var device: DeviceInfo? = null

    @Volatile
    private var socket: Socket? = null

    @Volatile
    private var sink: FrameSink? = null

    @Volatile
    private var lastRttMs = -1.0

    @Volatile
    private var bytesTotal = 0L

    @Volatile
    private var framesTotal = 0L

    @Volatile
    private var connected = false

    private var lastBytes = 0L
    private var lastFrames = 0L

    private var thread: Thread? = null

    private val nsdLock = Any()
    private val foundServices = LinkedHashMap<String, Host>()
    private val resolving = HashSet<String>()
    private var nsdManager: NsdManager? = null
    private var discoveryListener: NsdManager.DiscoveryListener? = null
    private var multicastLock: WifiManager.MulticastLock? = null

    private class Host(val address: InetAddress, val port: Int, val name: String) {
        val key: String
            get() = (address.hostAddress ?: "") + ":" + port
    }

    fun setSink(newSink: FrameSink?) {
        sink = newSink
        if (newSink != null && connected) send(Protocol.keyframeRequest())
    }

    fun start(info: DeviceInfo) {
        if (running) return
        device = info
        running = true
        startDiscovery()
        val worker = Thread({ runLoop() }, "sidetab-connect")
        worker.isDaemon = true
        thread = worker
        worker.start()
    }

    fun stop() {
        running = false
        closeQuietly(socket)
        socket = null
        outgoing.clear()
        thread?.interrupt()
        thread = null
        stopDiscovery()
        connected = false
    }

    fun send(message: ByteArray) {
        if (!connected) return
        if (outgoing.size > MAX_QUEUED) return
        outgoing.offer(message)
    }

    fun takeStats(): Stats {
        val bytes = bytesTotal
        val frames = framesTotal
        val mbps = (bytes - lastBytes) * 8.0 / 1e6
        val fps = (frames - lastFrames).toDouble()
        lastBytes = bytes
        lastFrames = frames
        return Stats(fps = fps, mbps = mbps, rttMs = lastRttMs, connected = connected)
    }

    // --- connection loop ---

    private fun runLoop() {
        while (running) {
            showStatus("Looking for your Mac…", "Open Sidetab on your Mac, or plug in the USB cable", false)
            val connection = connectLoopback() ?: connectDiscovered()
            if (connection == null) {
                sleepWhileRunning(1000)
                continue
            }
            val reason = serve(connection)
            if (!running) break
            showStatus("Disconnected", reason, false)
            sleepWhileRunning(1500)
        }
    }

    private fun connectLoopback(): Socket? {
        if (device == null) return null
        return try {
            val candidate = Socket()
            candidate.tcpNoDelay = true
            candidate.connect(InetSocketAddress(LOOPBACK, PORT), 400)
            candidate.keepAlive = true
            candidate
        } catch (t: Throwable) {
            null
        }
    }

    private fun connectDiscovered(): Socket? {
        for (host in candidateHosts()) {
            if (!running) return null
            showStatus("Connecting to ${host.name}…", "Wi-Fi", false)
            val candidate = Socket()
            try {
                candidate.tcpNoDelay = true
                candidate.connect(InetSocketAddress(host.address, host.port), 1500)
                candidate.keepAlive = true
                prefs.edit().putString(PREF_LAST_HOST, host.key).apply()
                return candidate
            } catch (t: Throwable) {
                closeQuietly(candidate)
            }
        }
        return null
    }

    /** Last host that worked first, then everything NSD has resolved. */
    private fun candidateHosts(): List<Host> {
        val last = prefs.getString(PREF_LAST_HOST, null)
        val list = ArrayList<Host>()
        synchronized(nsdLock) {
            val preferred = if (last == null) null else foundServices.values.firstOrNull { it.key == last }
            if (preferred != null) list.add(preferred)
            for (host in foundServices.values) {
                if (list.none { it.key == host.key }) list.add(host)
            }
        }
        return list
    }

    private fun sleepWhileRunning(millis: Long) {
        if (!running) return
        try {
            Thread.sleep(millis)
        } catch (_: InterruptedException) {
        }
    }

    // --- one connection ---

    private fun serve(connection: Socket): String {
        val info = device ?: return "no display information"
        val poison = ByteArray(0)
        socket = connection
        var reason = "connection closed"
        var writer: Thread? = null
        try {
            connection.tcpNoDelay = true
            connection.soTimeout = 5000
            val input = BufferedInputStream(connection.getInputStream(), 256 * 1024)
            val output = BufferedOutputStream(connection.getOutputStream(), 256 * 1024)

            output.write(Protocol.hello(info))
            output.flush()
            connection.soTimeout = 0

            val isLoopback = connection.inetAddress.isLoopbackAddress
            outgoing.clear()
            connected = true
            lastRttMs = -1.0
            showStatus("Connected", if (isLoopback) "USB" else "Wi-Fi", true)

            val writerThread = Thread({ writerLoop(connection, output, poison) }, "sidetab-write")
            writerThread.isDaemon = true
            writer = writerThread
            writerThread.start()

            reason = readerLoop(connection, input, isLoopback)
        } catch (t: Throwable) {
            reason = describe(t)
        } finally {
            connected = false
            if (socket === connection) socket = null
            outgoing.offer(poison)
            closeQuietly(connection)
            writer?.interrupt()
        }
        return reason
    }

    private fun writerLoop(connection: Socket, output: OutputStream, poison: ByteArray) {
        try {
            while (running && socket === connection) {
                val message = outgoing.poll(1, TimeUnit.SECONDS)
                if (message === poison) return
                if (message == null) {
                    output.write(Protocol.ping(System.nanoTime() / 1000))
                } else {
                    output.write(message)
                }
                output.flush()
            }
        } catch (t: Throwable) {
            closeQuietly(connection)
        }
    }

    private fun readerLoop(connection: Socket, input: InputStream, isLoopback: Boolean): String {
        val header = ByteArray(5)
        var configReceived = false
        try {
            while (running && socket === connection) {
                readFully(input, header, 5)
                val type = header[0].toInt() and 0xFF
                val length = ((header[1].toInt() and 0xFF) shl 24) or
                    ((header[2].toInt() and 0xFF) shl 16) or
                    ((header[3].toInt() and 0xFF) shl 8) or
                    (header[4].toInt() and 0xFF)
                if (length < 0 || length > MAX_MESSAGE) throw IOException("bad length $length")
                if (type == Protocol.FRAME) {
                    if (length < FRAME_HEADER) throw IOException("short frame")
                    val frameHeader = ByteArray(FRAME_HEADER)
                    readFully(input, frameHeader, FRAME_HEADER)
                    val data = ByteArray(length - FRAME_HEADER)
                    readFully(input, data, data.size)
                    framesTotal++
                    bytesTotal += length.toLong()
                    val ptsUs = readLong(frameHeader, 0)
                    val keyframe = (frameHeader[8].toInt() and 0x01) != 0
                    sink?.onFrame(data, ptsUs, keyframe)
                    continue
                }
                if (type == Protocol.TILE) {
                    if (length < TILE_HEADER) throw IOException("short tile")
                    val tileHeader = ByteArray(TILE_HEADER)
                    readFully(input, tileHeader, TILE_HEADER)
                    val data = ByteArray(length - TILE_HEADER)
                    readFully(input, data, data.size)
                    bytesTotal += length.toLong()
                    val ptsUs = readLong(tileHeader, 0)
                    val keyframe = (tileHeader[8].toInt() and 0x01) != 0
                    val tileIndex = tileHeader[9].toInt() and 0xFF
                    val tileMask = tileHeader[10].toInt() and 0xFF
                    if (tileIndex == Integer.numberOfTrailingZeros(tileMask)) framesTotal++
                    sink?.onTile(data, ptsUs, keyframe, tileIndex, tileMask)
                    continue
                }
                val payload = ByteArray(length)
                readFully(input, payload, length)
                when (type) {
                    Protocol.CONFIG -> {
                        val config = parseConfig(payload) ?: continue
                        if (!configReceived) {
                            configReceived = true
                            val transport = if (isLoopback) "USB" else "Wi-Fi"
                            showStatus("Connected", "${config.host} · $transport", true)
                        }
                        main.post { listener.onConfig(config) }
                    }
                    Protocol.HOST_PONG -> {
                        if (length >= 8) {
                            val rtt = (System.nanoTime() / 1000 - readLong(payload, 0)) / 1000.0
                            if (rtt >= 0 && rtt < 60_000) lastRttMs = rtt
                        }
                    }
                    Protocol.HOST_PING -> outgoing.offer(Protocol.pong(payload))
                    Protocol.BYE -> return parseByeReason(payload)
                }
            }
            return "connection closed"
        } catch (t: Throwable) {
            return describe(t)
        }
    }

    private fun parseConfig(payload: ByteArray): VideoConfig? = try {
        val json = org.json.JSONObject(String(payload, Charsets.UTF_8))
        val width = json.optInt("widthPx", 0)
        val height = json.optInt("heightPx", 0)
        if (json.optString("codec", "h264") != "h264" || width <= 0 || height <= 0) {
            null
        } else {
            VideoConfig(
                widthPx = width,
                heightPx = height,
                fps = json.optInt("fps", 60),
                host = json.optString("host", "your Mac"),
                tilesX = json.optInt("tilesX", 1).coerceAtLeast(1),
                tilesY = json.optInt("tilesY", 1).coerceAtLeast(1),
            )
        }
    } catch (t: Throwable) {
        null
    }

    private fun parseByeReason(payload: ByteArray): String = try {
        org.json.JSONObject(String(payload, Charsets.UTF_8)).optString("reason", "the Mac closed the stream")
    } catch (t: Throwable) {
        "the Mac closed the stream"
    }

    private fun readLong(buffer: ByteArray, offset: Int): Long {
        var value = 0L
        for (i in 0 until 8) value = (value shl 8) or (buffer[offset + i].toLong() and 0xFF)
        return value
    }

    private fun readFully(input: InputStream, buffer: ByteArray, length: Int) {
        var offset = 0
        while (offset < length) {
            val read = input.read(buffer, offset, length - offset)
            if (read < 0) throw IOException("connection closed")
            offset += read
        }
    }

    private fun describe(t: Throwable): String = when (t) {
        is java.net.SocketTimeoutException -> "no answer from the Mac"
        is java.net.ConnectException -> "could not reach the Mac"
        is IOException -> t.message ?: "connection lost"
        else -> t.message ?: t.javaClass.simpleName
    }

    private fun closeQuietly(target: Socket?) {
        if (target == null) return
        try {
            target.close()
        } catch (_: Throwable) {
        }
    }

    private fun showStatus(title: String, subtitle: String, fade: Boolean) {
        if (!running) return
        main.post { listener.onStatus(title, subtitle, fade) }
    }

    // --- NSD ---

    private fun startDiscovery() {
        if (nsdManager != null) return
        val wifi = appContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
        multicastLock = wifi?.createMulticastLock("sidetab-nsd")?.apply {
            setReferenceCounted(false)
            acquire()
        }
        val manager = appContext.getSystemService(Context.NSD_SERVICE) as? NsdManager ?: return
        nsdManager = manager
        val discovery = object : NsdManager.DiscoveryListener {
            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {
                stopDiscovery()
            }

            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {
            }

            override fun onDiscoveryStarted(serviceType: String) {
            }

            override fun onDiscoveryStopped(serviceType: String) {
            }

            override fun onServiceFound(serviceInfo: NsdServiceInfo) {
                val type = serviceInfo.serviceType
                if (type != SERVICE_TYPE && type != "$SERVICE_TYPE.") return
                resolve(serviceInfo)
            }

            override fun onServiceLost(serviceInfo: NsdServiceInfo) {
                synchronized(nsdLock) { foundServices.remove(serviceInfo.serviceName) }
            }
        }
        discoveryListener = discovery
        try {
            manager.discoverServices(SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, discovery)
        } catch (t: Throwable) {
            stopDiscovery()
        }
    }

    @Suppress("DEPRECATION")
    private fun resolve(serviceInfo: NsdServiceInfo) {
        val manager = nsdManager ?: return
        synchronized(nsdLock) {
            if (!resolving.add(serviceInfo.serviceName)) return
        }
        val resolveListener = object : NsdManager.ResolveListener {
            override fun onResolveFailed(info: NsdServiceInfo, errorCode: Int) {
                synchronized(nsdLock) { resolving.remove(info.serviceName) }
            }

            override fun onServiceResolved(info: NsdServiceInfo) {
                val addresses: List<InetAddress> = if (Build.VERSION.SDK_INT >= 34) {
                    info.hostAddresses
                } else {
                    @Suppress("DEPRECATION")
                    listOfNotNull(info.host)
                }
                val address = addresses.firstOrNull { !it.isLoopbackAddress }
                synchronized(nsdLock) {
                    resolving.remove(info.serviceName)
                    if (address == null) {
                        foundServices.remove(info.serviceName)
                    } else {
                        foundServices[info.serviceName] = Host(address, info.port, info.serviceName)
                    }
                }
            }
        }
        try {
            manager.resolveService(serviceInfo, resolveListener)
        } catch (t: Throwable) {
            synchronized(nsdLock) { resolving.remove(serviceInfo.serviceName) }
        }
    }

    private fun stopDiscovery() {
        val manager = nsdManager
        val discovery = discoveryListener
        nsdManager = null
        discoveryListener = null
        if (manager != null && discovery != null) {
            try {
                manager.stopServiceDiscovery(discovery)
            } catch (_: Throwable) {
            }
        }
        try {
            multicastLock?.release()
        } catch (_: Throwable) {
        }
        multicastLock = null
        synchronized(nsdLock) {
            foundServices.clear()
            resolving.clear()
        }
    }

    private companion object {
        const val PORT = 7878
        const val LOOPBACK = "127.0.0.1"
        const val SERVICE_TYPE = "_sidetab._tcp"
        const val FRAME_HEADER = 9
        const val TILE_HEADER = 11
        const val MAX_MESSAGE = 16 * 1024 * 1024
        const val MAX_QUEUED = 512
        const val PREFS = "sidetab"
        const val PREF_LAST_HOST = "lastHost"
    }
}
