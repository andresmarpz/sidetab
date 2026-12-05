package com.andresmarpz.sidetab

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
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
 *
 * Every connection belongs to a generation. [start] and [stop] bump it; the connect loop, the
 * reader and the writer check it at every step, so a stopped or replaced session can never keep
 * running alongside a new one.
 */
class ConnectionManager(context: Context, private val listener: Listener) {

    interface Listener {
        /** Called on the main thread. */
        fun onStatus(title: String, subtitle: String, fade: Boolean)
        fun onConfig(config: VideoConfig)

        /** Called on the reader thread. */
        fun onStill(still: StillRegion)

        /** Called on the reader thread. */
        fun onDirty(dirty: DirtyUpdate)
    }

    private val appContext = context.applicationContext
    private val prefs = appContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
    private val main = Handler(Looper.getMainLooper())

    private val outgoing = LinkedBlockingQueue<ByteArray>()

    @Volatile
    private var running = false

    @Volatile
    private var generation = 0L

    @Volatile
    private var device: DeviceInfo? = null

    @Volatile
    private var socket: Socket? = null

    /** The socket being connected, so [stop] can abort a pending connect. */
    @Volatile
    private var pendingSocket: Socket? = null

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

    /** Size of the picture the host is sending, from the newest CONFIG. */
    @Volatile
    private var pictureWidth = 0

    @Volatile
    private var pictureHeight = 0

    private var lastBytes = 0L
    private var lastFrames = 0L
    private var lastStatus = ""

    private val lifecycle = Any()
    private val threads = ArrayList<Thread>()

    private val nsdLock = Any()
    private val foundServices = LinkedHashMap<String, Host>()

    // Discovery state below is only touched on the main thread.
    private var nsdManager: NsdManager? = null
    private var discoveryListener: NsdManager.DiscoveryListener? = null
    private var multicastLock: WifiManager.MulticastLock? = null
    private var discoveryRetries = 0
    private var lastFoundMs = 0L
    private var restartPending = false
    private var networkCallback: ConnectivityManager.NetworkCallback? = null
    private var networkCallbackWarm = false
    private var resolveGeneration = 0
    private var resolveActive = false
    private val resolveQueue = ArrayDeque<ResolveJob>()

    private class Host(val address: InetAddress, val port: Int, val name: String) {
        val key: String
            get() = (address.hostAddress ?: "") + ":" + port
    }

    private class ResolveJob(val info: NsdServiceInfo) {
        var attempts = 0
    }

    /** One TCP connection and the state its threads share. */
    private inner class Session(
        val connection: Socket,
        val gen: Long,
        val loopback: Boolean,
    ) {
        @Volatile
        var lastReceivedMs = SystemClock.uptimeMillis()

        /** True once CONFIG arrived: the stream is live and the host must keep sending. */
        @Volatile
        var live = false

        @Volatile
        var dropReason: String? = null

        fun alive(): Boolean =
            running && gen == generation &&
                this@ConnectionManager.socket === connection
    }

    fun setSink(newSink: FrameSink?) {
        sink = newSink
        if (newSink != null && connected) send(Protocol.keyframeRequest())
    }

    fun start(info: DeviceInfo) {
        val worker: Thread
        val gen: Long
        synchronized(lifecycle) {
            if (running) return
            running = true
            generation++
            gen = generation
            device = info
            worker = Thread({ runLoop(gen) }, "sidetab-connect")
            worker.isDaemon = true
            threads.add(worker)
        }
        worker.start()
        main.post {
            if (!running || gen != generation) return@post
            startDiscovery()
            registerNetworkCallback()
            main.removeCallbacks(discoveryWatchdog)
            main.postDelayed(discoveryWatchdog, WATCHDOG_TICK_MS)
        }
    }

    fun stop() {
        val join: List<Thread>
        val open: Socket?
        val pending: Socket?
        synchronized(lifecycle) {
            running = false
            generation++
            connected = false
            open = socket.also { socket = null }
            pending = pendingSocket.also { pendingSocket = null }
            join = threads.filter { it.isAlive && it !== Thread.currentThread() }
            threads.clear()
        }
        closeQuietly(open)
        closeQuietly(pending)
        outgoing.clear()
        main.removeCallbacks(discoveryWatchdog)
        teardownDiscovery()
        unregisterNetworkCallback()
        joinInBackground(join)
    }

    /** Replaces the description used in the next HELLO, for example after tiling was dropped. */
    fun updateDevice(info: DeviceInfo) {
        device = info
    }

    /** Drops the current connection so the connect loop redials with a fresh HELLO. */
    fun dropConnection() {
        val open = socket
        socket = null
        closeQuietly(open)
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

    private fun runLoop(gen: Long) {
        try {
            while (current(gen)) {
                showStatus(
                    gen,
                    "Looking for your Mac…",
                    "Open Sidetab on your Mac, or plug in the USB cable",
                    false,
                )
                val connection = connectLoopback(gen) ?: connectDiscovered(gen)
                if (connection == null) {
                    sleepWhileRunning(gen, 1000)
                    continue
                }
                if (!current(gen)) {
                    closeQuietly(connection)
                    break
                }
                val reason = serve(gen, connection)
                if (!current(gen)) break
                showStatus(gen, "Disconnected", reason, false)
                sleepWhileRunning(gen, 1500)
            }
        } finally {
            synchronized(lifecycle) { threads.remove(Thread.currentThread()) }
        }
    }

    private fun current(gen: Long): Boolean = running && gen == generation

    private fun connectLoopback(gen: Long): Socket? {
        if (device == null || !current(gen)) return null
        val candidate = Socket()
        pendingSocket = candidate
        return try {
            candidate.tcpNoDelay = true
            candidate.connect(InetSocketAddress(LOOPBACK, PORT), 400)
            candidate.keepAlive = true
            if (current(gen)) candidate else {
                closeQuietly(candidate)
                null
            }
        } catch (t: Throwable) {
            closeQuietly(candidate)
            null
        } finally {
            if (pendingSocket === candidate) pendingSocket = null
        }
    }

    private fun connectDiscovered(gen: Long): Socket? {
        for (host in candidateHosts()) {
            if (!current(gen)) return null
            showStatus(gen, "Connecting to ${host.name}…", "Wi-Fi", false)
            val candidate = Socket()
            pendingSocket = candidate
            try {
                candidate.tcpNoDelay = true
                candidate.connect(InetSocketAddress(host.address, host.port), 1500)
                candidate.keepAlive = true
                if (!current(gen)) {
                    closeQuietly(candidate)
                    return null
                }
                prefs.edit().putString(PREF_LAST_HOST, host.key).apply()
                return candidate
            } catch (t: Throwable) {
                closeQuietly(candidate)
            } finally {
                if (pendingSocket === candidate) pendingSocket = null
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

    private fun sleepWhileRunning(gen: Long, millis: Long) {
        val until = SystemClock.uptimeMillis() + millis
        while (current(gen)) {
            val left = until - SystemClock.uptimeMillis()
            if (left <= 0) return
            try {
                Thread.sleep(minOf(left, 100))
            } catch (_: InterruptedException) {
                return
            }
        }
    }

    // --- one connection ---

    private fun serve(gen: Long, connection: Socket): String {
        val info = device ?: return "no display information"
        if (!current(gen)) return "stopped"
        val session = Session(connection, gen, connection.inetAddress.isLoopbackAddress)
        socket = connection
        var reason = "connection closed"
        var writer: Thread? = null
        try {
            connection.tcpNoDelay = true
            connection.soTimeout = HANDSHAKE_TIMEOUT_MS
            val input = BufferedInputStream(connection.getInputStream(), 256 * 1024)
            val output = BufferedOutputStream(connection.getOutputStream(), 256 * 1024)

            output.write(Protocol.hello(info))
            output.flush()
            if (!current(gen)) return "stopped"
            showStatus(gen, "Setting up display…", "The Mac is starting the stream", false)

            outgoing.clear()
            session.lastReceivedMs = SystemClock.uptimeMillis()
            connected = true
            lastRttMs = -1.0
            // A live connection is the host we were looking for; keep discovery quiet.
            main.post { lastFoundMs = SystemClock.uptimeMillis() }

            val writerThread = Thread({ writerLoop(session, output) }, "sidetab-write")
            writerThread.isDaemon = true
            synchronized(lifecycle) { threads.add(writerThread) }
            writer = writerThread
            writerThread.start()

            reason = readerLoop(session, input)
        } catch (t: Throwable) {
            reason = session.dropReason ?: describe(t)
        } finally {
            connected = false
            if (socket === connection) socket = null
            outgoing.offer(POISON)
            writer?.interrupt()
            closeQuietly(connection)
            synchronized(lifecycle) { writer?.let { threads.remove(it) } }
        }
        return reason
    }

    private fun writerLoop(session: Session, output: OutputStream) {
        try {
            while (session.alive()) {
                val message = outgoing.poll(1, TimeUnit.SECONDS)
                if (!session.alive()) return
                if (message === POISON) return
                if (session.live &&
                    SystemClock.uptimeMillis() - session.lastReceivedMs > SILENCE_MS
                ) {
                    session.dropReason = "the Mac stopped responding"
                    closeQuietly(session.connection)
                    return
                }
                if (message == null) {
                    output.write(Protocol.ping(System.nanoTime() / 1000))
                } else {
                    output.write(message)
                }
                output.flush()
            }
        } catch (t: Throwable) {
            closeQuietly(session.connection)
        } finally {
            synchronized(lifecycle) { threads.remove(Thread.currentThread()) }
        }
    }

    private fun readerLoop(session: Session, input: InputStream): String {
        val connection = session.connection
        val isLoopback = session.loopback
        val header = ByteArray(5)
        var configReceived = false
        try {
            while (session.alive()) {
                readFully(input, header, 5)
                if (!session.alive()) return "stopped"
                val type = header[0].toInt() and 0xFF
                val length = ((header[1].toInt() and 0xFF) shl 24) or
                    ((header[2].toInt() and 0xFF) shl 16) or
                    ((header[3].toInt() and 0xFF) shl 8) or
                    (header[4].toInt() and 0xFF)
                if (length < 0 || length > MAX_MESSAGE) throw IOException("bad length $length")
                session.lastReceivedMs = SystemClock.uptimeMillis()
                if (type == Protocol.FRAME) {
                    if (length < FRAME_HEADER) throw IOException("short frame")
                    val frameHeader = ByteArray(FRAME_HEADER)
                    readFully(input, frameHeader, FRAME_HEADER)
                    val data = ByteArray(length - FRAME_HEADER)
                    readFully(input, data, data.size)
                    session.lastReceivedMs = SystemClock.uptimeMillis()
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
                    session.lastReceivedMs = SystemClock.uptimeMillis()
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
                session.lastReceivedMs = SystemClock.uptimeMillis()
                when (type) {
                    Protocol.CONFIG -> {
                        val config = parseConfig(payload)
                        if (config == null) {
                            Log.w(TAG, "rejected CONFIG: ${String(payload, Charsets.UTF_8)}")
                            return "the Mac sent a stream this display cannot show"
                        }
                        pictureWidth = config.widthPx
                        pictureHeight = config.heightPx
                        if (!configReceived) {
                            configReceived = true
                            session.live = true
                            connection.soTimeout = 0
                            val transport = if (isLoopback) "USB" else "Wi-Fi"
                            showStatus(gen = session.gen, title = "Connected",
                                subtitle = "${config.host} · $transport", fade = true)
                        }
                        main.post { listener.onConfig(config) }
                    }
                    Protocol.STILL -> {
                        bytesTotal += length.toLong()
                        val still = try {
                            Protocol.parseStill(payload, pictureWidth, pictureHeight)
                        } catch (t: Protocol.Malformed) {
                            Log.w(TAG, "ignored STILL: ${t.message}")
                            null
                        }
                        if (still != null) listener.onStill(still)
                    }
                    Protocol.DIRTY -> {
                        bytesTotal += length.toLong()
                        val dirty = try {
                            Protocol.parseDirty(payload, pictureWidth, pictureHeight)
                        } catch (t: Protocol.Malformed) {
                            Log.w(TAG, "ignored DIRTY: ${t.message}")
                            null
                        }
                        if (dirty != null) listener.onDirty(dirty)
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
            return session.dropReason ?: describe(t)
        }
    }

    /**
     * The CONFIG must name a size and tile grid this tablet offered in HELLO, inside the physical
     * screen, or we would configure decoders we cannot fill.
     */
    private fun parseConfig(payload: ByteArray): VideoConfig? = try {
        val json = org.json.JSONObject(String(payload, Charsets.UTF_8))
        val width = json.optInt("widthPx", 0)
        val height = json.optInt("heightPx", 0)
        val tilesX = json.optInt("tilesX", 1)
        val tilesY = json.optInt("tilesY", 1)
        val fps = json.optInt("fps", 60)
        val screenW = device?.widthPx ?: 0
        val screenH = device?.heightPx ?: 0
        val valid = json.optString("codec", "h264") == "h264" &&
            width >= 2 && height >= 2 &&
            width <= screenW && height <= screenH &&
            tilesX in 1..MAX_TILES && tilesY in 1..MAX_TILES &&
            tilesX * tilesY <= MAX_TILES &&
            width % tilesX == 0 && height % tilesY == 0
        if (!valid) {
            null
        } else {
            val modes = device?.decoder?.modes.orEmpty()
            val offered = modes.isEmpty() || modes.any {
                it.widthPx == width && it.heightPx == height &&
                    it.tilesX == tilesX && it.tilesY == tilesY
            }
            if (!offered) null else VideoConfig(
                widthPx = width,
                heightPx = height,
                fps = fps.coerceIn(1, 240),
                host = json.optString("host", "your Mac"),
                tilesX = tilesX,
                tilesY = tilesY,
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

    private fun showStatus(gen: Long, title: String, subtitle: String, fade: Boolean) {
        if (!current(gen)) return
        val line = "status: $title${if (subtitle.isEmpty()) "" else " · $subtitle"}"
        if (line != lastStatus) {
            lastStatus = line
            Log.i(TAG, line)
        }
        main.post { if (current(gen)) listener.onStatus(title, subtitle, fade) }
    }

    private fun joinInBackground(targets: List<Thread>) {
        if (targets.isEmpty()) return
        val joiner = Thread({
            val deadline = SystemClock.uptimeMillis() + JOIN_MS
            for (target in targets) {
                val left = deadline - SystemClock.uptimeMillis()
                if (left <= 0) break
                try {
                    target.join(left)
                } catch (_: InterruptedException) {
                    return@Thread
                }
            }
            val stuck = targets.count { it.isAlive }
            if (stuck > 0) Log.w(TAG, "stop: $stuck connection thread(s) still alive after $JOIN_MS ms")
        }, "sidetab-stop")
        joiner.isDaemon = true
        joiner.start()
    }

    // --- NSD ---

    private val discoveryWatchdog = object : Runnable {
        override fun run() {
            if (!running) return
            val idle = SystemClock.uptimeMillis() - lastFoundMs
            if (nsdManager == null) {
                startDiscovery()
            } else if (!connected && idle >= DISCOVERY_IDLE_MS) {
                Log.i(TAG, "discovery: no host for $idle ms, restarting")
                restartDiscovery(0)
            }
            main.postDelayed(this, WATCHDOG_TICK_MS)
        }
    }

    private fun startDiscovery() {
        if (!running || nsdManager != null) return
        val manager = appContext.getSystemService(Context.NSD_SERVICE) as? NsdManager ?: return
        val wifi = appContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
        multicastLock = wifi?.createMulticastLock("sidetab-nsd")?.apply {
            setReferenceCounted(false)
            acquire()
        }
        nsdManager = manager
        lastFoundMs = SystemClock.uptimeMillis()
        val discovery = object : NsdManager.DiscoveryListener {
            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {
                if (discoveryListener !== this) return
                Log.w(TAG, "discovery: start failed code=$errorCode")
                teardownDiscovery()
                scheduleRestart()
            }

            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {
            }

            override fun onDiscoveryStarted(serviceType: String) {
                Log.i(TAG, "discovery: started")
                discoveryRetries = 0
                lastFoundMs = SystemClock.uptimeMillis()
            }

            override fun onDiscoveryStopped(serviceType: String) {
            }

            override fun onServiceFound(serviceInfo: NsdServiceInfo) {
                val type = serviceInfo.serviceType
                if (type != SERVICE_TYPE && type != "$SERVICE_TYPE.") return
                if (discoveryListener !== this) return
                Log.i(TAG, "discovery: found ${serviceInfo.serviceName}")
                lastFoundMs = SystemClock.uptimeMillis()
                discoveryRetries = 0
                enqueueResolve(serviceInfo)
            }

            override fun onServiceLost(serviceInfo: NsdServiceInfo) {
                synchronized(nsdLock) { foundServices.remove(serviceInfo.serviceName) }
            }
        }
        discoveryListener = discovery
        try {
            manager.discoverServices(SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, discovery)
        } catch (t: Throwable) {
            Log.w(TAG, "discovery: could not start: ${t.message}")
            teardownDiscovery()
            scheduleRestart()
        }
    }

    private fun teardownDiscovery() {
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
        resolveGeneration++
        resolveActive = false
        resolveQueue.clear()
        synchronized(nsdLock) { foundServices.clear() }
    }

    private fun restartDiscovery(delayMs: Long) {
        if (!running || restartPending) return
        restartPending = true
        main.postDelayed({
            restartPending = false
            if (!running) return@postDelayed
            teardownDiscovery()
            main.postDelayed({ if (running) startDiscovery() }, RESTART_GAP_MS)
        }, delayMs)
    }

    private fun scheduleRestart() {
        discoveryRetries = (discoveryRetries + 1).coerceAtMost(5)
        val delay = minOf(RESTART_BASE_MS shl (discoveryRetries - 1), RESTART_MAX_MS)
        Log.i(TAG, "discovery: retry $discoveryRetries in $delay ms")
        restartDiscovery(delay)
    }

    private fun registerNetworkCallback() {
        if (networkCallback != null) return
        val manager = appContext.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
            ?: return
        val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                if (!networkCallbackWarm) {
                    networkCallbackWarm = true
                    return
                }
                Log.i(TAG, "network available, restarting discovery")
                restartDiscovery(0)
            }

            override fun onLost(network: Network) {
                Log.i(TAG, "network lost, restarting discovery")
                restartDiscovery(0)
            }
        }
        try {
            manager.registerDefaultNetworkCallback(callback, main)
            networkCallback = callback
        } catch (t: Throwable) {
            Log.w(TAG, "network callback failed: ${t.message}")
        }
    }

    private fun unregisterNetworkCallback() {
        val manager = appContext.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
        val callback = networkCallback
        networkCallback = null
        networkCallbackWarm = false
        if (manager != null && callback != null) {
            try {
                manager.unregisterNetworkCallback(callback)
            } catch (_: Throwable) {
            }
        }
    }

    private fun enqueueResolve(serviceInfo: NsdServiceInfo) {
        if (resolveQueue.any { it.info.serviceName == serviceInfo.serviceName }) return
        resolveQueue.addLast(ResolveJob(serviceInfo))
        pumpResolve()
    }

    /**
     * Android allows one resolve at a time below API 34 and answers a second one with
     * FAILURE_ALREADY_ACTIVE, which used to lose hosts. The queue keeps one in flight.
     */
    @Suppress("DEPRECATION")
    private fun pumpResolve() {
        if (!running || resolveActive || resolveQueue.isEmpty()) return
        val manager = nsdManager ?: return
        val job = resolveQueue.removeFirst()
        job.attempts++
        resolveActive = true
        val gen = resolveGeneration
        val resolveListener = object : NsdManager.ResolveListener {
            override fun onResolveFailed(info: NsdServiceInfo, errorCode: Int) {
                if (gen != resolveGeneration) return
                resolveActive = false
                val retry = errorCode == NsdManager.FAILURE_ALREADY_ACTIVE ||
                    job.attempts < MAX_RESOLVE_ATTEMPTS
                Log.i(
                    TAG,
                    "resolve ${info.serviceName} failed code=$errorCode attempt=${job.attempts} retry=$retry",
                )
                if (retry) {
                    main.postDelayed({
                        if (gen == resolveGeneration && running) {
                            resolveQueue.addFirst(job)
                            pumpResolve()
                        }
                    }, RESOLVE_RETRY_MS)
                } else {
                    pumpResolve()
                }
            }

            override fun onServiceResolved(info: NsdServiceInfo) {
                if (gen != resolveGeneration) return
                resolveActive = false
                val addresses: List<InetAddress> = if (Build.VERSION.SDK_INT >= 34) {
                    info.hostAddresses
                } else {
                    @Suppress("DEPRECATION")
                    listOfNotNull(info.host)
                }
                val address = addresses.firstOrNull { !it.isLoopbackAddress && it.address.size == 4 }
                    ?: addresses.firstOrNull { !it.isLoopbackAddress }
                Log.i(TAG, "discovery: resolved ${info.serviceName} at ${address?.hostAddress}:${info.port}")
                synchronized(nsdLock) {
                    if (address == null) {
                        foundServices.remove(info.serviceName)
                    } else {
                        foundServices[info.serviceName] = Host(address, info.port, info.serviceName)
                    }
                }
                lastFoundMs = SystemClock.uptimeMillis()
                pumpResolve()
            }
        }
        try {
            manager.resolveService(job.info, resolveListener)
        } catch (t: Throwable) {
            Log.w(TAG, "resolve ${job.info.serviceName} threw: ${t.message}")
            resolveActive = false
            if (job.attempts < MAX_RESOLVE_ATTEMPTS) {
                resolveQueue.addFirst(job)
                main.postDelayed({ pumpResolve() }, RESOLVE_RETRY_MS)
            } else {
                pumpResolve()
            }
        }
    }

    private companion object {
        const val TAG = "Sidetab"
        const val PORT = 7878
        const val LOOPBACK = "127.0.0.1"
        const val SERVICE_TYPE = "_sidetab._tcp"
        const val FRAME_HEADER = 9
        const val TILE_HEADER = 11
        const val MAX_MESSAGE = 16 * 1024 * 1024
        const val MAX_QUEUED = 512
        const val MAX_TILES = 8
        const val PREFS = "sidetab"
        const val PREF_LAST_HOST = "lastHost"

        /** A slow engine can take several seconds to create the virtual display. */
        const val HANDSHAKE_TIMEOUT_MS = 20_000

        /** The host pings every second, so four silent seconds mean the connection is dead. */
        const val SILENCE_MS = 4_000L

        const val JOIN_MS = 1500L

        const val DISCOVERY_IDLE_MS = 10_000L
        const val WATCHDOG_TICK_MS = 5_000L
        const val RESTART_GAP_MS = 250L
        const val RESTART_BASE_MS = 1000L
        const val RESTART_MAX_MS = 8000L
        const val MAX_RESOLVE_ATTEMPTS = 2
        const val RESOLVE_RETRY_MS = 300L

        val POISON = ByteArray(0)
    }
}
