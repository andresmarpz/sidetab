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
import android.os.ParcelFileDescriptor
import android.os.Process
import android.os.SystemClock
import android.system.Os
import android.system.OsConstants
import android.util.Log
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket
import java.security.interfaces.ECPrivateKey
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.locks.ReentrantLock
import javax.crypto.AEADBadTagException

/**
 * Keeps one encrypted connection to every reachable paired computer (docs/pairing.md §5). Exactly
 * one is active and streams; the rest are standby and only ping. USB (adb reverse on
 * 127.0.0.1) wins over Wi-Fi for the same host id. Unpaired hosts are only dialed when the user
 * taps Pair, except USB, which pairs itself because the cable is the trust decision.
 *
 * All socket IO runs off the main thread. Discovery and pairing calls run on the main thread.
 * Every connection belongs to a generation; [start] and [stop] bump it, so a stopped session can
 * never keep running beside a new one.
 */
class ConnectionManager(context: Context, private val listener: Listener) {

    interface Listener {
        /** Called on the main thread. */
        fun onStatus(title: String, subtitle: String, fade: Boolean)

        /** Called on the main thread whenever the host list changes. */
        fun onHosts(state: HostsState)

        /** Called on the main thread for the active computer's CONFIG. */
        fun onConfig(config: VideoConfig)

        /** Called on the reader thread. */
        fun onStill(still: StillRegion)

        /** Called on the reader thread. */
        fun onDirty(dirty: DirtyUpdate)

        /** Called on the reader thread: the pointer image (PNG), hotspot in image pixels. */
        fun onCursorShape(hotspotX: Int, hotspotY: Int, png: ByteArray)

        /** Called on the reader thread: pointer position, normalized in the picture. */
        fun onCursorPosition(visible: Boolean, x: Float, y: Float, sampleUs: Long)

        /** Called on the main thread: show the numeric-comparison dialog. */
        fun onPairPrompt(prompt: PairPrompt)

        /** Called on the main thread when a pairing attempt that had a dialog ends. */
        fun onPairDone(accept: Boolean, reason: String?)

        /** Called on the main thread when a paired host answers that it forgot this tablet. */
        fun onIdentityChanged(change: IdentityChange)

        /** Called on the main thread when the active computer changes, or is lost (entry null). */
        fun onActiveChanged(entry: HostEntry?, reason: String?)

        /** Called on the main thread right when another computer becomes active. */
        fun onSwitchOverlay(entry: HostEntry)
    }

    private enum class Purpose { AUTO, PAIR, USB, QR }

    private class Candidate(
        val key: String,
        val transport: String,
        val address: String,
        val port: Int,
        val name: String?,
        val os: String?,
        val hostId: String?,
        val serviceName: String?,
        /** When mDNS last resolved this endpoint (uptime ms); 0 for non-NSD candidates. */
        val resolvedAt: Long = 0L,
        var outdated: Boolean = false,
    )

    private val appContext = context.applicationContext
    private val prefs = appContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
    private val hybridStamp by lazy { HybridGate.stamp(appContext) }
    private val identity = Identity.load(context)
    private val store = HostStore(context)
    private val main = Handler(Looper.getMainLooper())

    private val lock = Any()
    private var running = false
    private var generation = 0L

    @Volatile
    private var device: DeviceInfo? = null

    @Volatile
    private var sink: FrameSink? = null

    /** False when a debug extra turned the hybrid stream off; always true in release builds. */
    @Volatile
    var debugHybridAllowed = true

    /** False when the debug extra `--ez regions false` turned the region layer off. */
    @Volatile
    var debugRegionsAllowed = true

    /** False when the debug extra `--ez regioncopy false` turned COPY ops off (spec 04 §3). */
    @Volatile
    var debugRegionCopyAllowed = true

    /** False when the debug extra `--ez front false` turned front-buffer present off. */
    @Volatile
    var debugFrontAllowed = true

    /** The copy mode the debug extra or the pref chose, for the overlay and the HELLO log line. */
    @Volatile
    var frontCopy: String = "damage"

    /** When true (`--es trace touch`), the input sender logs the socket write time per event. */
    @Volatile
    var inputTrace = false

    @Volatile
    private var activeHostId: String? = null

    @Volatile
    private var activeSession: Session? = null
    private var lastActiveId: String? = store.lastActiveId
    private var autoReconnectId: String? = null
    private var needsInitialActivation = false
    private var startupAt = 0L

    /** Live (handshaken) sessions by host id. */
    private val sessions = LinkedHashMap<String, Session>()

    /** In-flight connects by endpoint key. */
    private val attempts = LinkedHashMap<String, Session>()

    private val candidates = LinkedHashMap<String, Candidate>()
    private val conflicts = HashSet<String>()
    private val identityEndpoints = HashMap<String, Candidate>()
    private val retryAt = HashMap<String, Long>()
    private val retryCounts = HashMap<String, Int>()
    private val usbPairDeclined = HashSet<String>()
    private val outdatedHosts = HashSet<String>()
    private val outdatedNotified = HashSet<String>()

    /** Endpoints that just failed, so the next attempt prefers another route to the same host. */
    private val endpointCooldown = HashMap<String, Long>()

    private var usbRetryAt = 0L
    private var usbBackoff = 1000L
    private var pairingSession: Session? = null
    private var publishQueued = false

    private var lastStatsSession: Session? = null
    private var lastStatsBytes = 0L
    private var lastStatsFrames = 0L

    private val threads = HashSet<Thread>()
    private var loopThread: Thread? = null

    // Discovery state is only touched on the main thread.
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

    private class ResolveJob(val info: NsdServiceInfo) {
        var attempts = 0
    }

    // --- public API ---

    fun start(info: DeviceInfo) {
        val gen: Long
        synchronized(lock) {
            device = info
            if (running) return
            running = true
            generation++
            gen = generation
            needsInitialActivation = true
            startupAt = SystemClock.uptimeMillis()
            autoReconnectId = null
            activeHostId = null
            activeSession = null
            lastActiveId = store.lastActiveId
            retryAt.clear()
            retryCounts.clear()
            conflicts.clear()
            identityEndpoints.clear()
            usbPairDeclined.clear()
            outdatedHosts.clear()
            outdatedNotified.clear()
            usbRetryAt = 0
            usbBackoff = 1000
            refreshManualCandidatesLocked()
            val loop = Thread({ managerLoop(gen) }, "sidetab-manager")
            loop.isDaemon = true
            loopThread = loop
            threads.add(loop)
        }
        loopThread?.start()
        main.post {
            if (!running || gen != generation) return@post
            startDiscovery()
            registerNetworkCallback()
            main.removeCallbacks(discoveryWatchdog)
            main.postDelayed(discoveryWatchdog, WATCHDOG_TICK_MS)
            publishHosts()
            listener.onStatus(
                "Looking for your computers…",
                "Open Sidetab on your Mac or PC, or plug in the USB cable",
                false,
            )
        }
    }

    fun stop() {
        val open: List<Session>
        val join: List<Thread>
        synchronized(lock) {
            running = false
            generation++
            activeHostId = null
            activeSession = null
            sink = null
            pairingSession = null
            open = (sessions.values + attempts.values).distinct()
            sessions.clear()
            attempts.clear()
            candidates.clear()
            endpointCooldown.clear()
            join = threads.toList()
            threads.clear()
            publishQueued = false
        }
        for (session in open) session.closeSocket()
        main.removeCallbacks(discoveryWatchdog)
        teardownDiscovery()
        unregisterNetworkCallback()
        joinInBackground(join)
    }

    fun updateDevice(info: DeviceInfo) {
        device = info
    }

    fun setSink(newSink: FrameSink?) {
        sink = newSink
        if (newSink != null) activeSession?.offer(Protocol.keyframeRequest())
    }

    fun send(message: Protocol.Message) {
        activeSession?.offer(message)
    }

    /** Queue input for the dedicated sender thread; never touches the socket on the caller. */
    fun sendPointer(phase: Int, x: Float, y: Float, timeNanos: Long) {
        activeSession?.sendInputPointer(phase, x, y, timeNanos)
    }

    fun sendScroll(dx: Float, dy: Float, timeNanos: Long) {
        activeSession?.sendInputScroll(dx, dy, timeNanos)
    }

    fun sendRightClick(x: Float, y: Float, timeNanos: Long) {
        activeSession?.sendInputRightClick(x, y, timeNanos)
    }

    /** The set with [ptsUs] was shown; the host paces encoding on these (CONFIG `acks`). */
    fun sendPresentedAck(ptsUs: Long) {
        val session = activeSession ?: return
        if (session.acksEnabled) session.offer(Protocol.presentedAck(ptsUs))
    }

    /**
     * A hybrid set or scaled frame with [ptsUs] was shown: the 16-byte ack carries the wait from
     * first receive to the swap and the queue-to-output decode time.
     */
    fun sendPresentedAck(ptsUs: Long, tabletUs: Long, decodeUs: Long) {
        val session = activeSession ?: return
        if (session.acksEnabled) {
            session.offer(presentedAckFor(session.hybridConfig != null, ptsUs, tabletUs, decodeUs))
        }
    }

    fun sendCursorShown(sampleUs: Long, tabletUs: Long) {
        val session = activeSession ?: return
        if (session.telemetryEnabled) session.offer(Protocol.cursorShown(sampleUs, tabletUs))
    }

    fun sendPresented(report: PresentReport) {
        val session = activeSession ?: return
        if (session.telemetryEnabled) {
            session.offer(Protocol.presented(report))
        }
    }

    fun takeStats(): Stats {
        val session = activeSession
        if (session == null) {
            lastStatsSession = null
            return Stats(0.0, 0.0, -1.0, false)
        }
        val bytes = session.bytesTotal
        val frames = session.framesTotal
        if (session !== lastStatsSession) {
            lastStatsSession = session
            lastStatsBytes = bytes
            lastStatsFrames = frames
            return Stats(0.0, 0.0, session.lastRttMs, true)
        }
        val stats = Stats(
            fps = (frames - lastStatsFrames).toDouble(),
            mbps = (bytes - lastStatsBytes) * 8.0 / 1e6,
            rttMs = session.lastRttMs,
            connected = true,
        )
        lastStatsBytes = bytes
        lastStatsFrames = frames
        return stats
    }

    /** Activates a paired, online host. Returns false when it is not connected. */
    fun activateHost(hostId: String): Boolean {
        synchronized(lock) {
            usbPairDeclined.remove(hostId)
            conflicts.remove(hostId)
        }
        return activate(hostId)
    }

    /** Moves to the next (+1) or previous (-1) online paired host in the user's order. */
    fun switchHost(direction: Int): Boolean {
        val targetId: String
        synchronized(lock) {
            val online = store.all().filter { sessions[it.id] != null }
            if (online.isEmpty()) return false
            val index = online.indexOfFirst { it.id == activeHostId }
            val next = if (index < 0) {
                if (direction >= 0) 0 else online.lastIndex
            } else {
                ((index + direction) % online.size + online.size) % online.size
            }
            if (online[next].id == activeHostId) return false
            targetId = online[next].id
        }
        return activate(targetId)
    }
    /** Answers the open pairing dialog. */
    fun answerPair(accept: Boolean) {
        val session = synchronized(lock) { pairingSession } ?: return
        session.answerPairing(accept)
    }

    /** Starts pairing with an entry from "Available to pair". */
    fun pair(key: String): Boolean {
        val candidate = synchronized(lock) { candidates[key] } ?: return false
        if (device == null) {
            showStatus("Still checking this tablet's display…", "", false)
            return false
        }
        val paired = candidate.hostId?.let { store.find(it) }
        val outdated = synchronized(lock) {
            // The user tapped Pair: forget a handshake-derived "needs an update" mark (the computer may
            // have been updated since) and only trust the current mDNS TXT `proto`.
            outdatedHosts.remove(candidate.key)
            candidate.hostId?.let { outdatedHosts.remove(it) }
            candidate.outdated
        }
        if (outdated) {
            val name = candidate.name ?: candidate.address
            showStatus("Update Sidetab on $name to pair", "", false)
            return false
        }
        synchronized(lock) {
            candidate.hostId?.let {
                usbPairDeclined.remove(it)
                conflicts.remove(it)
            }
        }
        if (paired != null) return activate(paired.id)
        synchronized(lock) {
            if (pairingSession != null ||
                attempts.values.any { it.purpose == Purpose.PAIR || it.purpose == Purpose.QR }
            ) {
                showStatus("Another pairing is in progress", "", false)
                return false
            }
        }
        val gen = synchronized(lock) { generation }
        val session = startSession(candidate, Purpose.PAIR, gen, candidate.hostId)
        if (session == null) {
            showStatus("Could not reach ${candidate.name ?: candidate.address}", "", false)
            return false
        }
        showStatus("Connecting to ${candidate.name ?: candidate.address}…", "Pairing", false)
        return true
    }

    /** Adds a manual address and starts pairing, or activates an already paired one. */
    fun addAndPairManualHost(address: String, port: Int): Boolean {
        val key = addManualHost(address, port)
        if (device == null) {
            showStatus("Still checking this tablet's display…", "", false)
            return false
        }
        val hostId = synchronized(lock) { candidates[key]?.hostId }
        if (hostId != null && synchronized(lock) { sessions[hostId] != null }) {
            return activate(hostId)
        }
        return pair(key)
    }

    fun removeManualHost(key: String) {
        store.removeManualByKey(key.removePrefix(MANUAL_PREFIX))
        refreshManualCandidates()
    }

    /** Starts pairing from a scanned QR code. */
    fun pairFromQr(qr: PairUri): Boolean {
        if (device == null) {
            showStatus("Still checking this tablet's display…", "", false)
            return false
        }
        val alreadyOnline: Boolean
        synchronized(lock) {
            alreadyOnline = sessions[qr.hostId] != null
            if (!alreadyOnline &&
                (pairingSession != null ||
                    attempts.values.any { it.purpose == Purpose.PAIR || it.purpose == Purpose.QR })
            ) {
                showStatus("Another pairing is in progress", "", false)
                return false
            }
        }
        if (alreadyOnline) return activate(qr.hostId)
        val candidate = Candidate(
            key = "qr:${qr.hostId}",
            transport = "wifi",
            address = qr.addresses.firstOrNull().orEmpty(),
            port = qr.port,
            name = qr.name.ifEmpty { null },
            os = null,
            hostId = qr.hostId,
            serviceName = null,
        )
        val gen = synchronized(lock) { generation }
        val session = startSession(candidate, Purpose.QR, gen, qr.hostId, qrUri = qr)
        if (session == null) {
            showStatus("Could not reach ${qr.name.ifEmpty { "the computer" }}", "", false)
            return false
        }
        showStatus(
            "Connecting to ${qr.name.ifEmpty { "computer" }}…",
            "Pairing with QR code",
            false,
        )
        return true
    }

    fun forgetHost(hostId: String) {
        val wasActive: Boolean
        val session: Session?
        synchronized(lock) {
            wasActive = activeHostId == hostId
            session = sessions.remove(hostId)
            if (activeSession === session) {
                activeSession = null
                activeHostId = null
            }
            if (lastActiveId == hostId) lastActiveId = null
            if (autoReconnectId == hostId) autoReconnectId = null
            conflicts.remove(hostId)
            retryAt.remove(hostId)
            retryCounts.remove(hostId)
            identityEndpoints.remove(hostId)
            session?.replaced = true
            session?.active = false
        }
        session?.closeSocket()
        store.forget(hostId)
        refreshManualCandidates()
        publishHosts()
        if (wasActive) {
            main.post {
                listener.onActiveChanged(null, "forgotten")
                listener.onStatus("Computer forgotten", "Three-finger swipe down for the list", false)
            }
        }
    }

    /** "Forget and pair again" on the forgot-this-tablet dialog. */
    fun forgetAndPair(hostId: String) {
        val endpoint = synchronized(lock) {
            usbPairDeclined.remove(hostId)
            conflicts.remove(hostId)
            identityEndpoints.remove(hostId)
        }
        forgetHost(hostId)
        if (endpoint == null) return
        if (endpoint.transport == "usb") {
            synchronized(lock) { usbRetryAt = 0L }
            return
        }
        refreshManualCandidates()
        // `last:<id>` and `qr:<id>` endpoints are never in `candidates`, so pair(key) would do nothing;
        // dial the endpoint that answered directly instead.
        if (synchronized(lock) { candidates.containsKey(endpoint.key) }) {
            pair(endpoint.key)
            return
        }
        if (device == null) {
            showStatus("Still checking this tablet's display…", "", false)
            return
        }
        val gen = synchronized(lock) { generation }
        val name = endpoint.name ?: endpoint.address
        if (startSession(endpoint, Purpose.PAIR, gen, hostId) == null) {
            showStatus("Could not reach $name", "", false)
        } else {
            showStatus("Connecting to $name…", "Pairing", false)
        }
    }

    fun renameHost(hostId: String, name: String) {
        store.rename(hostId, name)
        publishHosts()
    }

    fun moveHost(hostId: String, delta: Int) {
        store.move(hostId, delta)
        publishHosts()
    }

    /**
     * Adds an address from a debug intent (and the future "Add by address" UI). NSD may not cross
     * the emulator NAT, so a Wi-Fi host can be reached through 10.0.2.2 this way.
     */
    fun addManualHost(address: String, port: Int): String {
        val endpoint = store.addManualEndpoint(address, port)
        val key = "manual:${endpoint.key}"
        synchronized(lock) {
            retryAt.remove(endpoint.hostId)
            retryCounts.remove(endpoint.hostId)
            candidates[key] = Candidate(
                key = key,
                transport = "manual",
                address = endpoint.address,
                port = endpoint.port,
                name = endpoint.address,
                os = "",
                hostId = endpoint.hostId,
                serviceName = null,
            )
        }
        publishHosts()
        return key
    }

    /**
     * Closes the active connection with [reason], so the retry loop redials the same host. The
     * next HELLO is built from the pref state, which is how a failed hybrid falls back to classic.
     */
    fun restartConnection(reason: String) {
        val session = activeSession ?: return
        session.dropReason = reason
        session.closeSocket()
    }

    /** Drops every connection so they redial with the newest HELLO (tiling fallback). */
    fun dropConnection() {
        val open: List<Session>
        val active: String?
        synchronized(lock) {
            open = (sessions.values + attempts.values).distinct()
            active = activeHostId
            sessions.clear()
            attempts.clear()
            activeSession = null
            activeHostId = null
            autoReconnectId = active
            needsInitialActivation = false
            retryAt.clear()
            usbRetryAt = 0
        }
        for (session in open) {
            session.replaced = true
            session.active = false
            session.closeSocket()
        }
        publishHosts()
        main.post { listener.onActiveChanged(null, "reconnecting") }
    }

    // --- reconcile loop ---

    private fun managerLoop(gen: Long) {
        try {
            while (current(gen)) {
                try {
                    reconcile(gen)
                } catch (t: Throwable) {
                    Log.w(TAG, "manager: ${t.javaClass.simpleName} ${t.message}")
                }
                sleepWhileRunning(gen, TICK_MS)
            }
        } finally {
            synchronized(lock) { threads.remove(Thread.currentThread()) }
        }
    }

    /** Debug: when false, USB (adb reverse) is not dialed, so a run can measure Wi-Fi. */
    @Volatile private var usbEnabled = true

    fun setUsbEnabled(enabled: Boolean) {
        usbEnabled = enabled
        if (enabled) return
        val usb = synchronized(lock) { sessions.values.filter { it.endpoint.transport == "usb" } }
        for (session in usb) session.closeSocket()
    }

    private fun reconcile(gen: Long) {
        if (device == null || !current(gen)) return
        val now = SystemClock.uptimeMillis()
        val usbBusy: Boolean
        synchronized(lock) {
            usbBusy = attempts.containsKey(USB_KEY) ||
                sessions.values.any { it.endpoint.transport == "usb" }
        }
        if (usbEnabled && !usbBusy && now >= usbRetryAt) {
            startSession(
                Candidate(USB_KEY, "usb", LOOPBACK, PORT, null, null, null, null),
                Purpose.USB,
                gen,
                null,
            )
        }
        finishStartupActivation()
        for (host in store.all()) {
            if (!current(gen)) return
            if (conflicts.contains(host.id)) continue
            val endpoint = synchronized(lock) {
                if (sessions.containsKey(host.id)) return@synchronized null
                if (attempts.values.any { it.targets(host.id) }) return@synchronized null
                if ((retryAt[host.id] ?: 0L) > now) return@synchronized null
                val candidate = endpointFor(host) ?: return@synchronized null
                retryAt[host.id] = now + retryDelay(host.id)
                candidate
            } ?: continue
            startSession(endpoint, Purpose.AUTO, gen, host.id)
        }
    }

    private fun endpointFor(host: HostStore.HostInfo): Candidate? {
        val options = ArrayList<Candidate>()
        synchronized(lock) {
            // Newest resolve first: entries are keyed by endpoint, so a host that moved to a new
            // address leaves its old entry behind until onServiceLost, which may never come.
            options.addAll(
                candidates.values
                    .filter { it.transport == "wifi" && it.hostId == host.id }
                    .sortedByDescending { it.resolvedAt },
            )
            options.addAll(candidates.values.filter {
                it.transport == "manual" && it.hostId == host.id
            })
            if (host.lastAddress.isNotEmpty() &&
                host.lastAddress != LOOPBACK &&
                host.lastPort in 1..65535
            ) {
                val last = Candidate(
                    key = "last:${host.id}",
                    transport = "wifi",
                    address = host.lastAddress,
                    port = host.lastPort,
                    name = host.name,
                    os = host.os,
                    hostId = host.id,
                    serviceName = null,
                )
                if (options.none { it.address == last.address && it.port == last.port }) {
                    options.add(last)
                }
            }
            return DiscoveryRules.pick(
                options,
                { DiscoveryRules.endpointKey(host.id, it.address, it.port) },
                endpointCooldown,
                SystemClock.uptimeMillis(),
            )
        }
    }

    private fun startSession(
        endpoint: Candidate,
        purpose: Purpose,
        gen: Long,
        targetHostId: String?,
        qrUri: PairUri? = null,
    ): Session? {
        val session: Session
        synchronized(lock) {
            if (!current(gen)) return null
            if (attempts.containsKey(endpoint.key)) return null
            if (targetHostId != null &&
                (sessions.containsKey(targetHostId) ||
                    attempts.values.any { it.targetHostId == targetHostId })
            ) {
                return null
            }
            session = Session(endpoint, gen, purpose, targetHostId, qrUri)
            attempts[endpoint.key] = session
            threads.add(session.thread)
        }
        session.thread.start()
        publishHosts()
        return session
    }

    private fun candidateOutdatedLocked(candidate: Candidate): Boolean =
        candidate.outdated ||
            outdatedHosts.contains(candidate.key) ||
            (candidate.hostId != null && outdatedHosts.contains(candidate.hostId))

    private fun retryDelay(hostId: String): Long {
        val exponent = (retryCounts[hostId] ?: 0).coerceAtMost(3)
        return minOf(RETRY_MS shl exponent, RETRY_MAX_MS)
    }

    private fun current(gen: Long): Boolean = running && gen == generation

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

    // --- activation ---

    private fun activate(hostId: String): Boolean {
        val entry: HostEntry
        val target: Session
        synchronized(lock) {
            if (!running) return false
            if (activeHostId == hostId) return true
            target = sessions[hostId] ?: return false
            val previous = activeSession
            if (previous != null && previous !== target) {
                previous.active = false
                previous.offer(Protocol.activate(false))
            }
            activeHostId = hostId
            activeSession = target
            target.active = true
            target.activationAt = SystemClock.uptimeMillis()
            lastActiveId = hostId
            store.lastActiveId = hostId
            autoReconnectId = null
            needsInitialActivation = false
            entry = entryLocked(hostId) ?: return false
        }
        target.offer(Protocol.activate(true))
        main.post {
            listener.onSwitchOverlay(entry)
            listener.onActiveChanged(entry, null)
        }
        publishHosts()
        return true
    }

    private fun maybeActivateAfterConnect(session: Session) {
        val id = session.hostId ?: return
        synchronized(lock) {
            if (!running || activeHostId != null) return
            if (needsInitialActivation) {
                val last = lastActiveId
                val lastIsPaired = last != null && store.find(last) != null
                if (lastIsPaired && !sessions.containsKey(last) &&
                    SystemClock.uptimeMillis() - startupAt < STARTUP_GRACE_MS
                ) {
                    // Give the computer this tablet used last a moment to come back.
                    return
                }
                val preferred = last?.takeIf { sessions.containsKey(it) }
                    ?: store.all().firstOrNull { sessions.containsKey(it.id) }?.id
                needsInitialActivation = false
                if (preferred != null) {
                    activate(preferred)
                    return
                }
            }
            if (autoReconnectId == id ||
                (session.endpoint.transport == "usb" && autoReconnectId == null)
            ) {
                activate(id)
            }
        }
    }

    /** After the startup grace, activate the first online computer if the last one did not show up. */
    private fun finishStartupActivation() {
        synchronized(lock) {
            if (!running || activeHostId != null || !needsInitialActivation) return
            if (SystemClock.uptimeMillis() - startupAt < STARTUP_GRACE_MS) return
            val preferred = store.all().firstOrNull { sessions.containsKey(it.id) }?.id
            needsInitialActivation = false
            if (preferred != null) activate(preferred)
        }
    }

    private fun onActiveLost(hostId: String, reason: String, takenOver: Boolean) {
        val notify: Boolean
        synchronized(lock) {
            if (activeHostId != hostId) return
            activeHostId = null
            activeSession = null
            autoReconnectId = if (takenOver) null else hostId
            if (takenOver) needsInitialActivation = false
            notify = true
        }
        if (notify) {
            main.post {
                listener.onActiveChanged(null, reason)
                listener.onStatus(
                    if (takenOver) "Taken over" else "Disconnected",
                    reason,
                    false,
                )
            }
            publishHosts()
        }
    }

    // --- host state ---

    private fun publishHosts() {
        synchronized(lock) {
            if (publishQueued) return
            publishQueued = true
        }
        main.post {
            synchronized(lock) { publishQueued = false }
            listener.onHosts(buildState())
        }
    }

    private fun buildState(): HostsState {
        val paired: List<HostEntry>
        val available: List<AvailableEntry>
        synchronized(lock) {
            paired = store.all().map { info ->
                val session = sessions[info.id]
                HostEntry(
                    id = info.id,
                    name = info.name,
                    os = info.os,
                    online = session != null,
                    transport = session?.transport.orEmpty(),
                    active = activeHostId == info.id,
                    connecting = session == null && attempts.values.any { it.targets(info.id) },
                    conflict = conflicts.contains(info.id),
                )
            }
            val seen = HashSet<String>()
            val list = ArrayList<AvailableEntry>()
            for (candidate in candidates.values) {
                if (candidate.transport == "usb") continue
                val hostId = candidate.hostId
                if (hostId != null) {
                    if (store.find(hostId) != null || !seen.add(hostId)) continue
                } else if (candidate.serviceName == null && !seen.add(candidate.key)) {
                    continue
                }
                val pairing = attempts.values.any {
                    it.endpoint.key == candidate.key && it.purpose == Purpose.PAIR
                }
                val outdated = candidateOutdatedLocked(candidate)
                val manual = candidate.transport == "manual"
                list.add(
                    AvailableEntry(
                        key = candidate.key,
                        name = if (manual) {
                            ManualAddress.formatHostPort(candidate.address, candidate.port)
                        } else {
                            candidate.name ?: candidate.serviceName ?: candidate.address
                        },
                        os = candidate.os.orEmpty(),
                        detail = when {
                            outdated -> "Needs a Sidetab update"
                            manual -> "Manual address"
                            else -> "Wi-Fi"
                        },
                        pairing = pairing && !outdated,
                        pairable = !outdated,
                        manual = manual,
                    ),
                )
            }
            list.sortBy { it.name.lowercase() }
            available = list
        }
        return HostsState(paired, available, activeHostId)
    }

    private fun entryLocked(hostId: String): HostEntry? {
        val info = store.find(hostId) ?: return null
        val session = sessions[hostId]
        return HostEntry(
            id = info.id,
            name = info.name,
            os = info.os,
            online = session != null,
            transport = session?.transport.orEmpty(),
            active = activeHostId == hostId,
            connecting = session == null && attempts.values.any { it.targets(hostId) },
            conflict = conflicts.contains(hostId),
        )
    }

    private fun refreshManualCandidates() {
        synchronized(lock) { refreshManualCandidatesLocked() }
        publishHosts()
    }

    private fun refreshManualCandidatesLocked() {
        val endpoints = store.manualEndpoints()
        val keys = endpoints.map { "manual:${it.key}" }.toHashSet()
        candidates.keys.removeAll { it.startsWith(MANUAL_PREFIX) && it !in keys }
        for (endpoint in endpoints) {
            val key = "manual:${endpoint.key}"
            candidates[key] = Candidate(
                key = key,
                transport = "manual",
                address = endpoint.address,
                port = endpoint.port,
                name = endpoint.hostId?.let { store.find(it)?.name } ?: endpoint.address,
                os = endpoint.hostId?.let { store.find(it)?.os }.orEmpty(),
                hostId = endpoint.hostId,
                serviceName = null,
            )
        }
    }

    private fun showStatus(title: String, subtitle: String, fade: Boolean) {
        if (!running) return
        main.post { listener.onStatus(title, subtitle, fade) }
    }

    private fun joinInBackground(targets: List<Thread>) {
        if (targets.isEmpty()) return
        val joiner = Thread({
            val deadline = SystemClock.uptimeMillis() + JOIN_MS
            for (target in targets) {
                val left = deadline - SystemClock.uptimeMillis()
                if (left <= 0) break
                if (target === Thread.currentThread()) continue
                try {
                    target.join(left)
                } catch (_: InterruptedException) {
                    return@Thread
                }
            }
            val stuck = targets.count { it.isAlive && it !== Thread.currentThread() }
            if (stuck > 0) Log.w(TAG, "stop: $stuck connection thread(s) still alive after $JOIN_MS ms")
        }, "sidetab-stop")
        joiner.isDaemon = true
        joiner.start()
    }

    // --- one connection ---

    private class Handshake(
        val hostHello: Protocol.HostHello,
        val hostHelloPayload: ByteArray,
        val clientHello: Protocol.Message,
        val input: InputStream,
        val output: OutputStream,
    ) {
        lateinit var hello: HelloMaterial
    }

    /** One CLIENT_HELLO with its ephemeral key and secret nonce; fresh for every dial attempt. */
    private class HelloMaterial(
        val ephemeral: java.security.KeyPair,
        val nonce: ByteArray,
        val message: Protocol.Message,
    )

    private class HostConfirmException : IOException("could not verify the computer")

    private class OutdatedHostException(val name: String?) : IOException("needs a Sidetab update")

    private class HandshakeRefusedException(message: String) : IOException(message)

    private inner class Session(
        val endpoint: Candidate,
        val gen: Long,
        val purpose: Purpose,
        val targetHostId: String?,
        val qrUri: PairUri? = null,
    ) {
        val thread = Thread({ run() }, "sidetab-host-${endpoint.key.hashCode()}")

        @Volatile
        var socket: Socket? = null

        /** A duplicate of [socket]'s descriptor, for TCP_QUICKACK. Closed with the socket. */
        @Volatile private var ackFd: ParcelFileDescriptor? = null

        @Volatile
        var closed = false

        @Volatile
        var hostId: String? = null

        @Volatile
        var hostName = ""

        @Volatile
        var hostOs = ""

        @Volatile
        var hostPublicKey = ""

        @Volatile
        var knownToHost = false

        @Volatile
        var adopted = false

        @Volatile
        var active = false

        @Volatile
        var live = false

        @Volatile
        var replaced = false

        @Volatile
        var takenOver = false

        @Volatile
        var dropReason: String? = null

        @Volatile
        var lastReceivedMs = SystemClock.uptimeMillis()

        @Volatile
        var lastSentMs = SystemClock.uptimeMillis()

        @Volatile
        var bytesTotal = 0L

        @Volatile
        var framesTotal = 0L

        @Volatile
        var lastRttMs = -1.0

        @Volatile
        var configWidth = 0

        @Volatile
        var configHeight = 0

        @Volatile
        var hybridConfig: HybridConfig? = null

        /** CONFIG `regions.codec`, or null when the host runs the classic/hybrid path only. */
        @Volatile
        var regionsCodec: Int? = null

        /** CONFIG `regions.copy`: REGIONs may carry copies and fine rects (spec 04 §3). */
        @Volatile
        var regionsCopy = false

        /** What the last HELLO offered; a CONFIG with `regions` is valid only when it is true. */
        private var regionsOffered = false

        /** What the last HELLO offered for `regions.copy`; CONFIG `copy` requires it. */
        private var regionCopyOffered = false

        /** What the last HELLO offered; a CONFIG with `"present":"front"` is valid only then. */
        private var frontOffered = false

        /** Throttles the region refresh requests a malformed REGION or a decode failure causes. */
        private var lastRegionKeyframeAt = 0L

        @Volatile
        var activationAt = 0L

        @Volatile
        var telemetryEnabled = false
        @Volatile var acksEnabled = false

        val transport: String
            get() = if (endpoint.transport == "usb") "usb" else "wifi"

        private var channel: Crypto.SecureChannel? = null
        private var pairCode = ""
        private var clientNonce: ByteArray? = null
        private var connectedAddress = endpoint.address
        private var connectedPort = endpoint.port
        private var pairingMethod: String? = null

        @Volatile
        private var pairing = false

        @Volatile
        private var pairDeadline = 0L

        private var pairConfirmSent = false
        private var pairResult: Boolean? = null
        private var userAnswer: Boolean? = null
        private var pairingNotified = false
        private var completedPairing = false
        private var writer: Thread? = null
        @Volatile
        private var inputThread: Thread? = null
        private var cipherBuffer = ByteArray(0)
        private var plainBuffer = ByteArray(0)
        private val outgoing = LinkedBlockingQueue<Protocol.Message>(512)

        @Volatile
        private var writerOutput: OutputStream? = null
        private val writeLock = Any()
        private val inputLock = ReentrantLock()
        private val inputWake = inputLock.newCondition()
        private val inputQueue = InputQueue(256)
        private var inputInFlight = false

        init {
            thread.isDaemon = true
        }

        fun targets(id: String): Boolean =
            targetHostId == id || endpoint.hostId == id || hostId == id

        fun offer(message: Protocol.Message) {
            if (outgoing.size < MAX_QUEUED) outgoing.offer(message)
        }

        fun closeSocket() {
            val target = socket
            socket = null
            try {
                target?.close()
            } catch (_: Throwable) {
            }
            val fd = ackFd
            ackFd = null
            try {
                fd?.close()
            } catch (_: Throwable) {
            }
            outgoing.offer(POISON)
            writer?.interrupt()
            inputThread?.interrupt()
            inputLock.lock()
            try {
                inputWake.signalAll()
            } finally {
                inputLock.unlock()
            }
        }

        private fun alive(): Boolean =
            running && gen == generation && !closed && socket != null

        private fun run() {
            var reason = "connection closed"
            try {
                val handshake = selectHandshake()
                val ephemeral = handshake.hello.ephemeral
                val nonce = handshake.hello.nonce
                clientNonce = nonce
                val hostHello = handshake.hostHello
                val expectedHostId = targetHostId
                if (expectedHostId != null && hostHello.id != expectedHostId) {
                    throw IOException("a different computer answered at this address")
                }
                val keys = Crypto.deriveSession(
                    identity = identity,
                    ephemeralPrivate = ephemeral.private as ECPrivateKey,
                    clientHelloPayload = handshake.clientHello.payload,
                    hostHelloPayload = handshake.hostHelloPayload,
                    hostPublicKey = hostHello.publicKey,
                    hostEphemeralKey = hostHello.ephemeral,
                    clientNonce = nonce,
                    hostNonce = hostHello.nonce,
                ) ?: throw IOException("computer sent an invalid key (or this tablet cannot derive the session)")
                channel = Crypto.SecureChannel(keys.clientToHost, keys.hostToClient)
                pairCode = keys.pairCode

                val connection = socket ?: throw IOException("connection closed")
                connection.soTimeout = Crypto.HOST_CONFIRM_TIMEOUT_MS
                val known = readHostConfirm(handshake.input)
                connection.soTimeout = LIVE_SO_TIMEOUT_MS

                hostId = hostHello.id
                synchronized(lock) {
                    // A v3 host answered and proved its key: drop any stale "needs an update" mark.
                    outdatedHosts.remove(endpoint.key)
                    outdatedHosts.remove(hostHello.id)
                }
                hostName = hostHello.name
                hostOs = hostHello.os
                hostPublicKey = hostHello.publicKeyBase64
                knownToHost = known
                Log.i(
                    TAG,
                    "session ${endpoint.key}: host ${hostHello.id} ${hostHello.name} " +
                        "os=${hostHello.os} known=$known record=${store.find(hostHello.id) != null}",
                )

                val record = store.find(hostHello.id)
                if (record != null && record.publicKey != hostHello.publicKeyBase64) {
                    dropReason = "stored key mismatch"
                    Log.w(TAG, "session ${endpoint.key}: stored key mismatch for ${hostHello.id}")
                    return
                }
                val paired = record != null
                val usb = endpoint.transport == "usb"
                val declined = synchronized(lock) { usbPairDeclined.contains(hostHello.id) }

                when {
                    paired && known -> {
                        if (!adopt(sendHello = true)) return
                        if (endpoint.transport == "manual") {
                            store.setManualHost(connectedAddress, connectedPort, hostHello.id)
                            refreshManualCandidates()
                        }
                        connection.soTimeout = LIVE_SO_TIMEOUT_MS
                        startWriter(handshake.output)
                        if (purpose == Purpose.QR) activate(hostHello.id)
                        readerLoop(handshake.input)
                    }
                    purpose == Purpose.QR -> {
                        val qr = qrUri ?: throw IOException("missing QR code")
                        startWriter(handshake.output)
                        startQrPairing(Crypto.qrTokenProof(qr.tokenBytes, keys.transcript))
                        readerLoop(handshake.input)
                    }
                    purpose == Purpose.PAIR -> {
                        startWriter(handshake.output)
                        startCodePairing()
                        readerLoop(handshake.input)
                    }
                    usb && !declined -> {
                        startWriter(handshake.output)
                        startUsbPairing()
                        readerLoop(handshake.input)
                    }
                    paired -> {
                        val alreadyTold = usb && synchronized(lock) { conflicts.contains(hostHello.id) }
                        if (alreadyTold) {
                            // USB keeps being dialed (a different computer or a re-plugged cable must
                            // still connect), but a host that already said "forgot this tablet" and was
                            // declined is closed quietly instead of re-opening the dialog every retry.
                            dropReason = "${hostHello.name} forgot this tablet"
                        } else {
                            hostForgotUs()
                        }
                    }
                    else -> throw IOException("not paired")
                }
            } catch (t: OutdatedHostException) {
                reason = onOutdated(t.name)
                Log.i(TAG, "session ${endpoint.key}: outdated host")
            } catch (t: HandshakeRefusedException) {
                reason = t.message ?: "connection refused"
                if (purpose != Purpose.PAIR) showStatus(reason, "", false)
                Log.i(TAG, "session ${endpoint.key}: handshake refused")
            } catch (t: Throwable) {
                reason = dropReason ?: sessionDescribe(t)
                Log.w(TAG, "session ${endpoint.key} failed: ${t.javaClass.simpleName} ${t.message}")
            } finally {
                cleanup(dropReason ?: reason)
            }
        }

        private fun connectTimeoutMs(): Int =
            if (endpoint.transport == "usb") USB_CONNECT_MS else WIFI_CONNECT_MS

        /** Opens a socket and runs CLIENT_HELLO/HOST_HELLO, including every pre-key check. */
        private fun handshakeOnce(address: String, port: Int, clientHello: Protocol.Message): Handshake {
            val connection = Socket()
            socket = connection
            connection.tcpNoDelay = true
            connection.keepAlive = true
            try {
                connection.connect(InetSocketAddress(address, port), connectTimeoutMs())
            } catch (t: Throwable) {
                if (endpoint.transport == "usb") {
                    synchronized(lock) { usbPairDeclined.clear() }
                }
                throw t
            }
            connection.soTimeout = HELLO_TIMEOUT_MS
            ackFd = try {
                ParcelFileDescriptor.fromSocket(connection)
            } catch (_: Throwable) {
                null
            }
            val input = BufferedInputStream(connection.getInputStream(), 256 * 1024)
            val output = BufferedOutputStream(connection.getOutputStream(), 128 * 1024)
            if (!alive()) throw IOException("connection closed")
            output.write(Protocol.encode(clientHello))
            output.flush()

            val hello = readHandshake(input)
            if (hello.type == Protocol.BYE) {
                val (protocol, why) = Protocol.parseCleartextBye(hello.payload)
                if (protocol == Protocol.VERSION) {
                    val who = endpoint.name?.takeIf { it.isNotBlank() } ?: endpoint.address
                    val text = when (why) {
                        "too many pairing attempts" -> "$who is busy — try again in a few seconds"
                        "invalid handshake" -> "could not connect: invalid handshake"
                        else -> why ?: "connection refused"
                    }
                    throw HandshakeRefusedException(text)
                }
                throw OutdatedHostException(null)
            }
            if (hello.type != Protocol.HOST_HELLO) {
                throw IOException("expected HOST_HELLO, got 0x%02x".format(hello.type))
            }
            val hostHello = Protocol.parseHostHello(hello.payload)
                ?: throw IOException("computer sent an invalid handshake")
            if (hostHello.protocol != Protocol.VERSION) {
                throw OutdatedHostException(hostHello.name)
            }
            return Handshake(hostHello, hello.payload, clientHello, input, output)
        }

        /** For a QR code, dials every address in order and keeps the first matching host. */
        private fun newHello(): HelloMaterial {
            val ephemeral = Crypto.generateKeyPair()
            val nonce = Crypto.randomBytes(Crypto.NONCE_LEN)
            val ephemeralPublic = Crypto.encodePoint(ephemeral.public as java.security.interfaces.ECPublicKey)
            val commit = Crypto.commit(identity.publicKeyBytes, ephemeralPublic, nonce)
            val message = Protocol.clientHello(
                id = identity.id,
                name = device?.name ?: "tablet",
                publicKey = identity.publicKeyBase64,
                ephemeral = Crypto.b64(ephemeralPublic),
                commit = Crypto.b64(commit),
            )
            return HelloMaterial(ephemeral, nonce, message)
        }

        private fun handshakeWithFreshHello(address: String, port: Int): Handshake {
            val hello = newHello()
            Log.i(TAG, "session ${endpoint.key}: hello sent (purpose=$purpose)")
            return handshakeOnce(address, port, hello.message).also { it.hello = hello }
        }

        private fun selectHandshake(): Handshake {
            val qr = qrUri
            if (purpose != Purpose.QR || qr == null) {
                val handshake = handshakeWithFreshHello(endpoint.address, endpoint.port)
                connectedAddress = endpoint.address
                connectedPort = endpoint.port
                return handshake
            }
            var wrongHost = false
            var last: Throwable? = null
            var refusal: HandshakeRefusedException? = null
            var outdated: OutdatedHostException? = null
            for (address in qr.addresses) {
                try {
                    val handshake = handshakeWithFreshHello(address, qr.port)
                    if (handshake.hostHello.id != qr.hostId) {
                        wrongHost = true
                        discardSocket()
                        continue
                    }
                    connectedAddress = address
                    connectedPort = qr.port
                    return handshake
                } catch (t: OutdatedHostException) {
                    outdated = t
                    discardSocket()
                    break
                } catch (t: HandshakeRefusedException) {
                    refusal = t
                    discardSocket()
                    break
                } catch (t: Throwable) {
                    last = t
                    discardSocket()
                }
            }
            outdated?.let { throw it }
            refusal?.let { throw it }
            if (wrongHost) throw IOException("a different computer answered at this address")
            throw IOException(
                "could not reach ${qr.name.ifEmpty { "the computer" }} — " +
                    "check that both devices are on the same Wi-Fi",
            )
        }

        private fun discardSocket() {
            val target = socket
            socket = null
            try {
                target?.close()
            } catch (_: Throwable) {
            }
            val fd = ackFd
            ackFd = null
            try {
                fd?.close()
            } catch (_: Throwable) {
            }
        }

        private fun readHandshake(input: InputStream): Protocol.Message {
            val header = ByteArray(Crypto.HEADER_SIZE)
            readFully(input, header, 0, header.size)
            val type = header[0].toInt() and 0xFF
            val length = Crypto.readLength(header)
            if (length !in 0..MAX_HANDSHAKE) throw IOException("bad handshake length $length")
            val payload = ByteArray(length)
            readFully(input, payload, 0, length)
            return Protocol.Message(type, payload)
        }

        /** Reads HOST_CONFIRM within the timeout, or throws a silent confirmation failure. */
        private fun readHostConfirm(input: InputStream): Boolean = try {
            val header = ByteArray(Crypto.HEADER_SIZE)
            readFully(input, header, 0, header.size)
            val type = header[0].toInt() and 0xFF
            val length = Crypto.readLength(header)
            if (type != Protocol.HOST_CONFIRM || length < Crypto.TAG_SIZE || length > MAX_MESSAGE) {
                throw HostConfirmException()
            }
            val ciphertext = ByteArray(length)
            readFully(input, ciphertext, 0, length)
            val plain = ByteArray(length - Crypto.TAG_SIZE)
            val size = try {
                channel?.openInto(type, header, ciphertext, length, plain)
                    ?: throw HostConfirmException()
            } catch (t: AEADBadTagException) {
                throw HostConfirmException()
            }
            Protocol.parseHostConfirm(plain.copyOf(size)) ?: throw HostConfirmException()
        } catch (t: HostConfirmException) {
            throw t
        } catch (t: Throwable) {
            throw HostConfirmException()
        }

        private fun adopt(sendHello: Boolean = false): Boolean {
            val id = hostId ?: return false
            synchronized(lock) {
                if (!current(gen)) return false
                val existing = sessions[id]
                if (existing != null && existing !== this) {
                    when {
                        existing.transport == "usb" && transport != "usb" -> return false
                        transport == "usb" -> {
                            existing.replaced = true
                            existing.closeSocket()
                        }
                        else -> return false
                    }
                }
                sessions[id] = this
                attempts.remove(endpoint.key)
                adopted = true
                if (activeHostId == id) {
                    active = true
                    activeSession = this
                    activationAt = SystemClock.uptimeMillis()
                }
                if (sendHello) {
                    val info = device ?: return false
                    val gate = HybridGate.read(prefs)
                    val hybrid = HybridGate.offered(gate, hybridStamp) && debugHybridAllowed
                    regionsOffered = regionsOffered(
                        hybridOffered = hybrid,
                        nativeAvailable = RegionCodec.available,
                        prefDisabled = prefs.getBoolean(PREF_REGIONS_DISABLED, false),
                        debugDisabled = !debugRegionsAllowed,
                    )
                    regionCopyOffered = regionsOffered && debugRegionCopyAllowed
                    frontOffered = presentOffered(
                        probePassed = FrontBuffer.cached(),
                        sdkInt = Build.VERSION.SDK_INT,
                        prefDisabled = prefs.getBoolean(FrontBuffer.PREF_DISABLED, false),
                        debugDisabled = !debugFrontAllowed,
                    )
                    Log.i(
                        TAG,
                        "HELLO present=${if (frontOffered) "front" else "queue"} copy=$frontCopy " +
                            "probe=${FrontBuffer.cached()} sdk=${Build.VERSION.SDK_INT} " +
                            "hybrid=$hybrid rungs=${info.decoder?.scaled?.size ?: 0} " +
                            "compositorFailures=${gate.failures} regions=$regionsOffered",
                    )
                    offer(
                        Protocol.hello(
                            info,
                            active,
                            hybrid = hybrid,
                            regions = regionsOffered,
                            regionCopy = regionCopyOffered,
                            front = frontOffered,
                        ),
                    )
                }
                if (targetHostId != null) retryAt.remove(targetHostId)
                retryAt.remove(id)
                retryCounts.remove(id)
                // Only the route that worked: a dead old address must stay cooled down.
                endpointCooldown.remove(DiscoveryRules.endpointKey(id, endpoint.address, endpoint.port))
                if (endpoint.transport == "usb") {
                    usbBackoff = 1000
                }
            }
            if (endpoint.transport == "usb") {
                store.markSeen(id, "", 0)
            } else {
                store.markSeen(id, connectedAddress, connectedPort)
            }
            lastReceivedMs = SystemClock.uptimeMillis()
            publishHosts()
            maybeActivateAfterConnect(this)
            return true
        }

        private fun startWriter(output: OutputStream) {
            writerOutput = output
            val sender = Thread({ inputLoop(output) }, "sidetab-host-input")
            sender.isDaemon = true
            inputThread = sender
            synchronized(lock) { threads.add(sender) }
            sender.start()
            val started = Thread({ writerLoop(output) }, "sidetab-host-write")
            started.isDaemon = true
            writer = started
            synchronized(lock) { threads.add(started) }
            started.start()
        }

        private fun writerLoop(output: OutputStream) {
            try {
                Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_DISPLAY)
            } catch (_: Throwable) {
            }
            var lastPingSentMs = SystemClock.uptimeMillis()
            try {
                while (alive()) {
                    val message = outgoing.poll(250, TimeUnit.MILLISECONDS)
                    if (!alive()) return
                    if (message === POISON) return
                    val now = SystemClock.uptimeMillis()
                    if (pairing && now >= pairDeadline) {
                        dropReason = "pairing timed out"
                        reportPairingReject("timed out")
                        failPairing("timed out", notify = pairingMethod == "code")
                        closeSocket()
                        return
                    }
                    if (adopted && !active && now - lastReceivedMs > SILENCE_STANDBY_MS) {
                        dropReason = "the connection went quiet"
                        closeSocket()
                        return
                    }
                    if (live && now - lastReceivedMs > SILENCE_MS) {
                        dropReason = if (active) {
                            "the computer stopped responding"
                        } else {
                            "the connection went quiet"
                        }
                        closeSocket()
                        return
                    }
                    if (active && !live && activationAt > 0 &&
                        now - activationAt > ACTIVATION_TIMEOUT_MS
                    ) {
                        dropReason = "the computer did not start the display"
                        closeSocket()
                        return
                    }
                    if (message != null) {
                        if (!waitInputDrained()) return
                        writeMessage(output, message)
                    }
                    val interval = if (active) PING_ACTIVE_MS else PING_STANDBY_MS
                    if (now - lastPingSentMs >= interval) {
                        lastPingSentMs = now
                        if (!waitInputDrained()) return
                        writeMessage(output, Protocol.ping(System.nanoTime() / 1000))
                    }
                }
            } catch (t: Throwable) {
                if (!dropReason.isNullOrEmpty()) {
                    // keep the specific reason
                } else {
                    dropReason = sessionDescribe(t)
                }
                closeSocket()
            } finally {
                synchronized(lock) { threads.remove(Thread.currentThread()) }
            }
        }

        private fun writeMessage(output: OutputStream, message: Protocol.Message) {
            val secure = channel ?: throw IOException("no session keys")
            synchronized(writeLock) {
                output.write(secure.seal(message.type, message.payload))
                output.flush()
                lastSentMs = SystemClock.uptimeMillis()
            }
        }

        fun sendInputPointer(phase: Int, x: Float, y: Float, timeNanos: Long) {
            if (!active || writerOutput == null || !live || inputThread == null) {
                offer(Protocol.pointer(phase, x, y))
                return
            }
            inputLock.lock()
            try {
                inputQueue.enqueuePointer(phase, x, y, timeNanos)
                inputWake.signalAll()
            } finally {
                inputLock.unlock()
            }
        }

        fun sendInputScroll(dx: Float, dy: Float, timeNanos: Long) {
            if (!active || writerOutput == null || !live || inputThread == null) {
                offer(Protocol.scroll(dx, dy))
                return
            }
            inputLock.lock()
            try {
                inputQueue.enqueueScroll(dx, dy, timeNanos)
                inputWake.signalAll()
            } finally {
                inputLock.unlock()
            }
        }

        fun sendInputRightClick(x: Float, y: Float, timeNanos: Long) {
            if (!active || writerOutput == null || !live || inputThread == null) {
                offer(Protocol.rightClick(x, y))
                return
            }
            inputLock.lock()
            try {
                inputQueue.enqueueRightClick(x, y, timeNanos)
                inputWake.signalAll()
            } finally {
                inputLock.unlock()
            }
        }

        private fun putFloatBE(bytes: ByteArray, offset: Int, value: Float) {
            val bits = java.lang.Float.floatToRawIntBits(value)
            bytes[offset] = (bits ushr 24).toByte()
            bytes[offset + 1] = (bits ushr 16).toByte()
            bytes[offset + 2] = (bits ushr 8).toByte()
            bytes[offset + 3] = bits.toByte()
        }

        /** Waits until queued input has gone out, so input runs ahead of acks and stats. */
        private fun waitInputDrained(): Boolean {
            inputLock.lock()
            try {
                while (alive() && (inputInFlight || !inputQueue.isEmpty())) {
                    try {
                        inputWake.await()
                    } catch (_: InterruptedException) {
                        Thread.currentThread().interrupt()
                        return false
                    }
                }
                return alive()
            } finally {
                inputLock.unlock()
            }
        }

        private fun inputLoop(output: OutputStream) {
            try {
                Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_DISPLAY)
            } catch (_: Throwable) {
            }
            val slot = InputSlot()
            val payload = ByteArray(9)
            val frame = ByteArray(Crypto.HEADER_SIZE + 9 + Crypto.TAG_SIZE)
            try {
                while (alive()) {
                    inputLock.lock()
                    try {
                        while (alive() && inputQueue.isEmpty()) {
                            inputWake.await()
                        }
                        if (!alive()) return
                        if (!inputQueue.poll(slot)) continue
                        inputInFlight = true
                    } catch (_: InterruptedException) {
                        return
                    } finally {
                        inputLock.unlock()
                    }
                    val sent = try {
                        sendInputSlot(output, slot, payload, frame)
                    } finally {
                        inputLock.lock()
                        try {
                            inputInFlight = false
                            inputWake.signalAll()
                        } finally {
                            inputLock.unlock()
                        }
                    }
                    if (!sent) return
                }
            } catch (t: Throwable) {
                if (dropReason.isNullOrEmpty()) dropReason = sessionDescribe(t)
                closeSocket()
            } finally {
                synchronized(lock) { threads.remove(Thread.currentThread()) }
            }
        }

        private fun sendInputSlot(
            output: OutputStream,
            slot: InputSlot,
            payload: ByteArray,
            frame: ByteArray,
        ): Boolean {
            val secure = channel ?: return false
            val type: Int
            val length: Int
            when (slot.type) {
                InputQueue.TYPE_POINTER -> {
                    payload[0] = slot.phase.toByte()
                    putFloatBE(payload, 1, slot.x)
                    putFloatBE(payload, 5, slot.y)
                    type = Protocol.POINTER
                    length = 9
                }
                InputQueue.TYPE_SCROLL -> {
                    putFloatBE(payload, 0, slot.x)
                    putFloatBE(payload, 4, slot.y)
                    type = Protocol.SCROLL
                    length = 8
                }
                InputQueue.TYPE_RIGHT_CLICK -> {
                    putFloatBE(payload, 0, slot.x)
                    putFloatBE(payload, 4, slot.y)
                    type = Protocol.RIGHT_CLICK
                    length = 8
                }
                else -> return true
            }
            var writeStart = 0L
            var writeEnd = 0L
            try {
                synchronized(writeLock) {
                    if (!alive()) return false
                    writeStart = System.nanoTime()
                    val total = secure.sealInto(type, payload, 0, length, frame)
                    output.write(frame, 0, total)
                    output.flush()
                    lastSentMs = SystemClock.uptimeMillis()
                    writeEnd = System.nanoTime()
                }
            } catch (t: Throwable) {
                if (dropReason.isNullOrEmpty()) dropReason = sessionDescribe(t)
                closeSocket()
                return false
            }
            if (inputTrace) logInputWrite(slot, type, writeStart, writeEnd)
            return true
        }

        private fun logInputWrite(slot: InputSlot, type: Int, writeStart: Long, writeEnd: Long) {
            val line = when (type) {
                Protocol.POINTER ->
                    "w t=${slot.timeNanos} w0=$writeStart w1=$writeEnd ph=${slot.phase} x=${slot.x} y=${slot.y}"
                Protocol.SCROLL ->
                    "w t=${slot.timeNanos} w0=$writeStart w1=$writeEnd dx=${slot.x} dy=${slot.y}"
                else ->
                    "w t=${slot.timeNanos} w0=$writeStart w1=$writeEnd x=${slot.x} y=${slot.y}"
            }
            Log.println(Log.DEBUG, TOUCH_TAG, line)
        }

        private fun readerLoop(input: InputStream) {
            try {
                Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_DISPLAY)
            } catch (_: Throwable) {
            }
            val secure = channel ?: return
            val header = ByteArray(Crypto.HEADER_SIZE)
            while (alive()) {
                readFully(input, header, 0, header.size)
                if (!alive()) return
                val type = header[0].toInt() and 0xFF
                val length = Crypto.readLength(header)
                if (length < Crypto.TAG_SIZE || length > MAX_MESSAGE) {
                    throw IOException("bad frame length $length")
                }
                if (cipherBuffer.size < length) cipherBuffer = ByteArray(length)
                readFully(input, cipherBuffer, 0, length)
                quickAck()
                lastReceivedMs = SystemClock.uptimeMillis()
                if (plainBuffer.size < length - Crypto.TAG_SIZE) {
                    plainBuffer = ByteArray(length - Crypto.TAG_SIZE)
                }
                val size = try {
                    secure.openInto(type, header, cipherBuffer, length, plainBuffer)
                } catch (t: AEADBadTagException) {
                    throw IOException("a frame failed authentication", t)
                }
                bytesTotal += length + Crypto.HEADER_SIZE
                handle(type, plainBuffer, size)
            }
        }

        /**
         * Acknowledge received data at once. Over USB the peer is adbd on loopback, which leaves
         * Nagle on: when it writes a set as two segments, the second waits for the ACK of the
         * first, and Linux delays that ACK by tens of ms unless it rides on data we send. The
         * kernel drops back to delayed ACKs on its own, so this is re-armed after every message.
         */
        private fun quickAck() {
            val fd = ackFd ?: return
            try {
                Os.setsockoptInt(fd.fileDescriptor, OsConstants.IPPROTO_TCP, TCP_QUICKACK, 1)
            } catch (_: Throwable) {
                ackFd = null
            }
        }

        private fun handle(type: Int, payload: ByteArray, size: Int) {
            when (type) {
                Protocol.CONFIG -> {
                    val config = parseConfig(payload.copyOf(size))
                    if (config == null) {
                        dropReason = "this display cannot show that stream"
                        closeSocket()
                        return
                    }
                    configWidth = config.widthPx
                    configHeight = config.heightPx
                    acksEnabled = config.acks
                    hybridConfig = config.hybrid
                    regionsCodec = config.regionsCodec
                    regionsCopy = config.regionsCopy
                    live = true
                    socket?.soTimeout = LIVE_SO_TIMEOUT_MS
                    if (active) {
                        showStatus(
                            "Connected",
                            "$hostName · ${if (endpoint.transport == "usb") "USB" else "Wi-Fi"}",
                            true,
                        )
                        main.post {
                            if (active && alive()) listener.onConfig(config)
                        }
                    }
                }
                Protocol.FRAME -> {
                    if (size < Protocol.FRAME_HEADER) throw IOException("short FRAME")
                    val recvUs = System.nanoTime() / 1000L
                    val ptsUs = readLong(payload, 0)
                    val keyframe = (payload[8].toInt() and 0x01) != 0
                    framesTotal++
                    if (active) {
                        sink?.onFrame(payload, Protocol.FRAME_HEADER, size - Protocol.FRAME_HEADER, ptsUs, keyframe, recvUs)
                    }
                }
                Protocol.TILE -> {
                    if (size < Protocol.TILE_HEADER) throw IOException("short TILE")
                    val recvUs = System.nanoTime() / 1000L
                    val ptsUs = readLong(payload, 0)
                    val keyframe = (payload[8].toInt() and 0x01) != 0
                    val tileIndex = payload[9].toInt() and 0xFF
                    val tileMask = payload[10].toInt() and 0xFF
                    if (tileIndex == Integer.numberOfTrailingZeros(tileMask)) framesTotal++
                    if (active) {
                        sink?.onTile(
                            payload,
                            Protocol.TILE_HEADER,
                            size - Protocol.TILE_HEADER,
                            ptsUs,
                            keyframe,
                            tileIndex,
                            tileMask,
                            recvUs,
                        )
                    }
                }
                Protocol.SCALED_FRAME -> {
                    val hybrid = hybridConfig
                    if (hybrid == null) {
                        Log.w(TAG, "ignored SCALED_FRAME: no hybrid CONFIG")
                        return
                    }
                    if (size < Protocol.SCALED_HEADER) {
                        Log.w(TAG, "ignored SCALED_FRAME: short (${size} bytes)")
                        return
                    }
                    val recvUs = System.nanoTime() / 1000L
                    val ptsUs = readLong(payload, 0)
                    val flags = payload[8].toInt() and 0xFF
                    val rung = payload[9].toInt() and 0xFF
                    val width = readShort(payload, 10)
                    val height = readShort(payload, 12)
                    val expected = hybrid.scaled.getOrNull(rung)
                    if (expected == null) {
                        Log.w(TAG, "ignored SCALED_FRAME: rung $rung of ${hybrid.scaled.size}")
                        return
                    }
                    if (width != expected.widthPx || height != expected.heightPx) {
                        Log.w(
                            TAG,
                            "ignored SCALED_FRAME: ${width}x$height is not rung $rung " +
                                "(${expected.widthPx}x${expected.heightPx})",
                        )
                        return
                    }
                    if ((flags and Protocol.SCALED_FLAG_PRIME) == 0) framesTotal++
                    if (active) {
                        sink?.onScaledFrame(
                            payload,
                            Protocol.SCALED_HEADER,
                            size - Protocol.SCALED_HEADER,
                            ptsUs,
                            flags,
                            rung,
                            width,
                            height,
                            recvUs,
                        )
                    }
                }
                Protocol.STILL -> {
                    if (!active || configWidth <= 0) return
                    val still = try {
                        Protocol.parseStill(payload.copyOf(size), configWidth, configHeight)
                    } catch (t: Protocol.Malformed) {
                        Log.w(TAG, "ignored STILL: ${t.message}")
                        null
                    }
                    if (still != null) listener.onStill(still)
                }
                Protocol.REGION -> {
                    if (!active) return
                    if (regionsCodec == null) {
                        Log.w(TAG, "ignored REGION: no regions CONFIG")
                        return
                    }
                    if (configWidth <= 0) {
                        Log.w(TAG, "ignored REGION: before CONFIG")
                        return
                    }
                    val target = sink
                    if (target == null) {
                        Log.w(TAG, "ignored REGION: no pipeline yet")
                        requestRegionRefresh()
                        return
                    }
                    val recvUs = System.nanoTime() / 1000L
                    val update = try {
                        Protocol.parseRegion(
                            payload,
                            size,
                            configWidth,
                            configHeight,
                            regionMaxRawBytes(configWidth, configHeight),
                            copyEnabled = regionsCopy,
                        )
                    } catch (t: Protocol.Malformed) {
                        Log.w(TAG, "ignored REGION: ${t.message}")
                        requestRegionRefresh()
                        return
                    }
                    // The reader reuses `payload` for the next frame, so the decoder gets a copy.
                    target.onRegion(update, payload.copyOf(size), recvUs)
                }
                Protocol.DIRTY -> {
                    if (!active || configWidth <= 0) return
                    val dirty = try {
                        Protocol.parseDirty(payload.copyOf(size), configWidth, configHeight)
                    } catch (t: Protocol.Malformed) {
                        Log.w(TAG, "ignored DIRTY: ${t.message}")
                        null
                    }
                    if (dirty != null) listener.onDirty(dirty)
                }
                Protocol.CURSOR_SHAPE -> {
                    if (!active || size < 5) return
                    val hotX = ((payload[0].toInt() and 0xFF) shl 8) or (payload[1].toInt() and 0xFF)
                    val hotY = ((payload[2].toInt() and 0xFF) shl 8) or (payload[3].toInt() and 0xFF)
                    listener.onCursorShape(hotX, hotY, payload.copyOfRange(4, size))
                }
                Protocol.CURSOR_POS -> {
                    if (!active || size < 17) return
                    val buffer = java.nio.ByteBuffer.wrap(payload, 0, size)
                    val visible = (buffer.get().toInt() and 0x01) != 0
                    val x = buffer.float
                    val y = buffer.float
                    val sampleUs = buffer.long
                    if (x.isFinite() && y.isFinite()) listener.onCursorPosition(visible, x, y, sampleUs)
                }
                Protocol.HOST_PONG -> {
                    if (size >= 8) {
                        val rtt = (System.nanoTime() / 1000 - readLong(payload, 0)) / 1000.0
                        if (rtt >= 0 && rtt < 60_000) lastRttMs = rtt
                    }
                }
                Protocol.HOST_PING -> {
                    if (size == 8) offer(Protocol.pong(payload.copyOf(size)))
                }
                Protocol.BYE -> {
                    val byeReason = Protocol.parseBye(payload.copyOf(size))
                    dropReason = byeReason
                    if (pairing) {
                        if (byeReason == "busy pairing") reportPairingReject(byeReason)
                        failPairing(byeReason, notify = pairingMethod == "code")
                    }
                    closeSocket()
                }
                Protocol.PAIR_RESULT -> onPairResult(Protocol.parsePairResult(payload.copyOf(size)))
                Protocol.DEACTIVATED -> {
                    takenOver = true
                    active = false
                    telemetryEnabled = false
                    onActiveLost(
                        hostId ?: return,
                        Protocol.parseDeactivated(payload.copyOf(size)),
                        takenOver = true,
                    )
                }
                Protocol.TELEMETRY -> {
                    if (size >= 1) {
                        when (payload[0].toInt() and 0xFF) {
                            0 -> telemetryEnabled = false
                            1 -> telemetryEnabled = true
                            2 -> if (size >= 9) {
                                offer(Protocol.clockSyncReply(readLong(payload, 1), System.nanoTime() / 1000L))
                            }
                        }
                    }
                }
                else -> Log.w(TAG, "ignored host message 0x%02x".format(type))
            }
        }

        // --- pairing ---

        private fun acquirePairingSession(): Boolean {
            val busy = synchronized(lock) {
                if (pairingSession != null && pairingSession !== this) {
                    true
                } else {
                    pairingSession = this
                    false
                }
            }
            if (busy) {
                dropReason = "another pairing is in progress"
                closeSocket()
            }
            return !busy
        }

        private fun beginPairing(method: String) {
            pairing = true
            completedPairing = false
            pairingMethod = method
            pairDeadline = SystemClock.uptimeMillis() + PAIR_TIMEOUT_MS
            socket?.soTimeout = PAIR_READ_TIMEOUT_MS
        }

        private fun startCodePairing() {
            if (!acquirePairingSession()) return
            beginPairing("code")
            pairingNotified = true
            val nonce = clientNonce ?: return
            offer(Protocol.pairRequest("code", nonce))
            val prompt = PairPrompt(
                hostId = hostId.orEmpty(),
                name = hostName,
                os = hostOs,
                code = pairCode,
                transport = transport,
            )
            main.post { listener.onPairPrompt(prompt) }
        }

        private fun startUsbPairing() {
            if (!acquirePairingSession()) return
            beginPairing("usb")
            val nonce = clientNonce ?: return
            offer(Protocol.pairRequest("usb", nonce))
            showStatus("Click Pair on $hostName to finish", "", false)
        }

        private fun startQrPairing(proof: ByteArray) {
            if (!acquirePairingSession()) return
            beginPairing("qr")
            val nonce = clientNonce ?: return
            offer(Protocol.pairRequest("qr", nonce, proof))
        }

        fun answerPairing(accept: Boolean) {
            if (!pairing || completedPairing) return
            if (!accept) {
                offer(Protocol.pairConfirm(false))
                failPairing("declined by tablet", notify = pairingMethod == "code")
                main.postDelayed({ closeSocket() }, 400)
                return
            }
            synchronized(lock) {
                userAnswer = true
                if (!pairConfirmSent) {
                    pairConfirmSent = true
                    offer(Protocol.pairConfirm(true))
                }
            }
            maybeCompletePairing()
        }

        private fun onPairResult(result: Protocol.PairResult) {
            if (result.accept) {
                synchronized(lock) { pairResult = true }
                maybeCompletePairing()
                return
            }
            val reason = result.reason.orEmpty()
            reportPairingReject(reason)
            failPairing(reason.ifEmpty { "pairing failed" }, notify = pairingMethod == "code")
            closeSocket()
        }

        private fun reportPairingReject(reason: String) {
            when (pairingMethod) {
                "usb" -> {
                    if (reason == "declined by host" || reason == "timed out") {
                        hostId?.let { id -> synchronized(lock) { usbPairDeclined.add(id) } }
                        showStatus("Not paired with $hostName", "", false)
                    } else {
                        showStatus(pairRejectText(reason), "", false)
                    }
                }
                "qr" -> showStatus(qrRejectText(reason), "", false)
            }
        }

        private fun pairRejectText(reason: String): String = when (reason) {
            "busy pairing" -> "$hostName is busy — try again in a few seconds"
            else -> reason.ifEmpty { "Not paired with $hostName" }
        }

        private fun qrRejectText(reason: String): String = when (reason) {
            "qr code expired or invalid" ->
                "QR code expired or invalid — show a new one on your computer"
            "busy pairing" -> "$hostName is busy — try again in a few seconds"
            else -> reason.ifEmpty { "QR pairing failed" }
        }

        private fun maybeCompletePairing() {
            val complete: Boolean
            synchronized(lock) {
                if (completedPairing) return
                complete = pairing && pairResult == true &&
                    (
                        pairingMethod != "code" ||
                            (pairConfirmSent && userAnswer == true)
                        )
                if (!complete) return
                completedPairing = true
                if (pairingSession === this) pairingSession = null
            }
            completePairing()
        }

        private fun completePairing() {
            val id = hostId ?: return
            val address = if (endpoint.transport == "usb") "" else connectedAddress
            val port = if (endpoint.transport == "usb") 0 else connectedPort
            store.upsert(id, hostName, hostOs, hostPublicKey, address, port)
            if (endpoint.transport == "manual") {
                store.setManualHost(connectedAddress, connectedPort, id)
                refreshManualCandidates()
            }
            synchronized(lock) {
                conflicts.remove(id)
                retryAt.remove(id)
                pairing = false
            }
            if (!adopt(sendHello = true)) return
            main.post { listener.onPairDone(true, null) }
            if (endpoint.transport == "usb") {
                showStatus("Paired over USB", hostName, true)
            } else if (purpose == Purpose.QR) {
                showStatus("Paired with $hostName", "It is in your list", true)
            }
            publishHosts()
            if (purpose == Purpose.QR) {
                activate(id)
            } else {
                maybeActivateAfterConnect(this)
            }
        }

        private fun failPairing(reason: String, notify: Boolean) {
            var shouldNotify = false
            synchronized(lock) {
                if (completedPairing) return
                completedPairing = true
                if (pairingSession === this) pairingSession = null
                shouldNotify = notify
                pairing = false
            }
            dropReason = reason
            if (shouldNotify) main.post { listener.onPairDone(false, reason) }
        }

        private fun hostForgotUs() {
            val id = hostId ?: return
            dropReason = "$hostName forgot this tablet — pair again"
            synchronized(lock) {
                conflicts.add(id)
                identityEndpoints[id] = endpoint
                if (pairingSession === this) pairingSession = null
            }
            showStatus("$hostName forgot this tablet — pair again", "", false)
            main.post { listener.onIdentityChanged(IdentityChange(id, hostName)) }
            publishHosts()
        }

        private fun onOutdated(name: String?): String {
            val shown = name?.takeIf { it.isNotBlank() }
                ?: endpoint.name?.takeIf { it.isNotBlank() }
                ?: endpoint.address
            val notifyKey: String
            synchronized(lock) {
                outdatedHosts.add(endpoint.key)
                val id = hostId ?: endpoint.hostId
                if (id != null) outdatedHosts.add(id)
                notifyKey = id ?: endpoint.key
            }
            when (purpose) {
                Purpose.AUTO, Purpose.USB -> {
                    val first = synchronized(lock) { outdatedNotified.add(notifyKey) }
                    if (first) showStatus("$shown needs a Sidetab update", "", false)
                }
                else -> showStatus("Update Sidetab on $shown to pair", "", false)
            }
            publishHosts()
            return "needs a Sidetab update"
        }

        private fun cleanup(reason: String) {
            closed = true
            var notifyPairFailed: Boolean
            var notifyPairReason: String? = null
            var lostActive: Boolean
            synchronized(lock) {
                attempts.remove(endpoint.key, this)
                if (hostId != null && sessions[hostId] === this) sessions.remove(hostId)
                lostActive = activeSession === this
                if (lostActive) {
                    activeSession = null
                    activeHostId = null
                }
                notifyPairFailed = !completedPairing &&
                    (pairingNotified || purpose == Purpose.PAIR || purpose == Purpose.QR)
                notifyPairReason = reason
                if (pairingSession === this) pairingSession = null
                threads.remove(thread)
                threads.remove(writer)
                threads.remove(inputThread)
                if (lostActive) {
                    autoReconnectId = if (takenOver) null else hostId
                    if (takenOver) needsInitialActivation = false
                }
                if (purpose == Purpose.USB || endpoint.transport == "usb") {
                    val usbOutdated = outdatedHosts.contains(endpoint.key) ||
                        (hostId != null && outdatedHosts.contains(hostId))
                    usbRetryAt = SystemClock.uptimeMillis() +
                        if (usbOutdated) maxOf(usbBackoff, RETRY_MAX_MS) else usbBackoff
                    usbBackoff = minOf(usbBackoff * 2, USB_BACKOFF_MAX_MS)
                }
                val retryId = targetHostId ?: hostId
                if (retryId != null &&
                    (purpose == Purpose.AUTO || purpose == Purpose.USB) &&
                    !conflicts.contains(retryId)
                ) {
                    retryCounts[retryId] = ((retryCounts[retryId] ?: 0) + 1).coerceAtMost(3)
                    val delay = retryDelay(retryId)
                    val outdated = outdatedHosts.contains(retryId) ||
                        outdatedHosts.contains(endpoint.key)
                    retryAt[retryId] = SystemClock.uptimeMillis() +
                        if (outdated) maxOf(delay, RETRY_MAX_MS) else delay
                }
                val now = SystemClock.uptimeMillis()
                if (purpose == Purpose.AUTO &&
                    targetHostId != null &&
                    !adopted &&
                    endpoint.transport != "usb"
                ) {
                    endpointCooldown[
                        DiscoveryRules.endpointKey(targetHostId, endpoint.address, endpoint.port)
                    ] = now + DiscoveryRules.ENDPOINT_COOLDOWN_MS
                }
                endpointCooldown.entries.removeAll { it.value <= now }
            }
            val target = socket
            socket = null
            try {
                target?.close()
            } catch (_: Throwable) {
            }
            // The QUICKACK descriptor is a dup of the socket's; until it closes the connection
            // stays open (no FIN) on the host.
            val fd = ackFd
            ackFd = null
            try {
                fd?.close()
            } catch (_: Throwable) {
            }
            outgoing.offer(POISON)
            writer?.interrupt()
            inputThread?.interrupt()
            inputLock.lock()
            try {
                inputWake.signalAll()
            } finally {
                inputLock.unlock()
            }
            Log.i(
                TAG,
                "session ${endpoint.key} closed: $reason adopted=$adopted " +
                    "host=$hostId live=$live active=$active",
            )
            if (notifyPairFailed) {
                main.post { listener.onPairDone(false, notifyPairReason) }
            }
            if (lostActive && adopted) {
                main.post {
                    listener.onActiveChanged(
                        null,
                        if (takenOver) "another tablet took over" else reason,
                    )
                    listener.onStatus(
                        if (takenOver) "Taken over" else "Disconnected",
                        if (takenOver) "another tablet took over" else reason,
                        false,
                    )
                }
            }
            publishHosts()
        }

        private fun parseConfig(payload: ByteArray): VideoConfig? {
            return try {
                val json = org.json.JSONObject(String(payload, Charsets.UTF_8))
                val width = json.optInt("widthPx", 0)
                val height = json.optInt("heightPx", 0)
                val tilesX = json.optInt("tilesX", 1)
                val tilesY = json.optInt("tilesY", 1)
                val fps = json.optInt("fps", 60)
                val screenW = device?.widthPx ?: 0
                val screenH = device?.heightPx ?: 0
                val hybridValue = json.opt("hybrid")
                val hybrid = if (hybridValue == null || hybridValue == org.json.JSONObject.NULL) {
                    null
                } else {
                    parseHybrid(hybridValue) ?: return null
                }
                val regionsValue = json.opt("regions")
                val regionsCodec = if (regionsValue == null || regionsValue == org.json.JSONObject.NULL) {
                    null
                } else {
                    if (!regionsOffered || hybrid == null) return null
                    parseRegionCodec(regionsValue) ?: return null
                }
                val regionsCopy = if (regionsCodec == null) {
                    false
                } else {
                    parseRegionCopy(regionsValue) ?: return null
                }
                // A host may not send copies to a tablet that did not offer them (spec 04 §3).
                if (regionsCopy && !regionCopyOffered) return null
                // Missing means queue; `front` is valid only when this connection offered it.
                val frontBuffer = parsePresentConfig(json.opt("present"), frontOffered) ?: return null
                // A hybrid canvas is always the whole screen: STILL, DIRTY and input assume it.
                val canvasOnScreen = hybrid == null || (width == screenW && height == screenH)
                val valid = json.optInt("protocol", Protocol.VERSION) == Protocol.VERSION &&
                    json.optString("codec", "h264") == "h264" &&
                    width >= 2 && height >= 2 &&
                    width <= screenW && height <= screenH &&
                    tilesX in 1..MAX_TILES && tilesY in 1..MAX_TILES &&
                    tilesX * tilesY <= MAX_TILES &&
                    width % tilesX == 0 && height % tilesY == 0 &&
                    canvasOnScreen
                if (!valid) {
                    null
                } else {
                    val modes = device?.decoder?.modes.orEmpty()
                    val scaledOnly = hybrid != null && !hybrid.native
                    val offered = scaledOnly || modes.isEmpty() || modes.any {
                        it.widthPx == width && it.heightPx == height &&
                            it.tilesX == tilesX && it.tilesY == tilesY
                    }
                    if (!offered) null else VideoConfig(
                        widthPx = width,
                        heightPx = height,
                        fps = fps.coerceIn(1, 240),
                        host = json.optString("host", hostName),
                        tilesX = tilesX,
                        tilesY = tilesY,
                        acks = json.optBoolean("acks", false),
                        hybrid = hybrid,
                        regionsCodec = regionsCodec,
                        regionsCopy = regionsCopy,
                        frontBuffer = frontBuffer,
                    )
                }
            } catch (t: Throwable) {
                null
            }
        }

        /** Parses CONFIG `hybrid`; every rung must be one this tablet offered in HELLO. */
        private fun parseHybrid(value: Any): HybridConfig? {
            val json = value as? org.json.JSONObject ?: return null
            val native = json.opt("native") as? Boolean ?: return null
            val rungs = json.opt("scaled") as? org.json.JSONArray ?: return null
            val offered = device?.decoder?.scaled.orEmpty()
            val scaled = ArrayList<ScaledRung>(rungs.length())
            for (index in 0 until rungs.length()) {
                val rung = rungs.optJSONObject(index) ?: return null
                val width = rung.optInt("widthPx")
                val height = rung.optInt("heightPx")
                scaled.add(
                    offered.firstOrNull { it.widthPx == width && it.heightPx == height }
                        ?: return null,
                )
            }
            return HybridConfig(native, scaled)
        }

        /** CONFIG `regions.codec` as the RegionUpdate codec id; null when it is not one we offered. */
        private fun parseRegionCodec(value: Any): Int? {
            val json = value as? org.json.JSONObject ?: return null
            return when (json.opt("codec") as? String) {
                "raw" -> Protocol.REGION_CODEC_RAW
                "zstd" -> Protocol.REGION_CODEC_ZSTD
                "lz4" -> Protocol.REGION_CODEC_LZ4
                else -> null
            }
        }

        /** CONFIG `regions.copy`; a missing key is false, any value but a boolean is invalid. */
        private fun parseRegionCopy(value: Any): Boolean? {
            val json = value as? org.json.JSONObject ?: return null
            return when (val copy = json.opt("copy")) {
                null, org.json.JSONObject.NULL -> false
                is Boolean -> copy
                else -> null
            }
        }

        /** Asks the host for a full refresh REGION (§3.3), at most once per 0.4 s. */
        private fun requestRegionRefresh() {
            val now = SystemClock.uptimeMillis()
            if (now - lastRegionKeyframeAt < REGION_KEYFRAME_MIN_MS) return
            lastRegionKeyframeAt = now
            offer(Protocol.keyframeRequest(Protocol.KEYFRAME_TARGET_REGIONS))
        }
    }

    // --- discovery ---

    private val discoveryWatchdog = object : Runnable {
        override fun run() {
            if (!running) return
            val idle = SystemClock.uptimeMillis() - lastFoundMs
            val hasNsd = synchronized(lock) {
                candidates.values.any { it.serviceName != null }
            }
            if (nsdManager == null) {
                startDiscovery()
            } else if (idle >= DISCOVERY_IDLE_MS && !hasNsd) {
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
                synchronized(lock) {
                    candidates.entries.removeAll {
                        it.value.serviceName == serviceInfo.serviceName
                    }
                }
                publishHosts()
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
        synchronized(lock) {
            candidates.entries.removeAll { it.value.serviceName != null }
        }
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
        if (resolveQueue.size >= DiscoveryRules.MAX_RESOLVE_QUEUE) {
            Log.i(TAG, "discovery: ignored ${serviceInfo.serviceName}: resolve queue is full")
            return
        }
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
                val address = addresses.filter(DiscoveryRules::usableAddress)
                    .let { usable ->
                        usable.firstOrNull { it.address.size == 4 } ?: usable.firstOrNull()
                    }
                if (address == null || !DiscoveryRules.validPort(info.port)) {
                    Log.i(TAG, "discovery: ignored ${info.serviceName}: unusable address or port")
                    pumpResolve()
                    return
                }
                val hostAddress = address.hostAddress
                if (hostAddress == null) {
                    Log.i(TAG, "discovery: ignored ${info.serviceName}: no address text")
                    pumpResolve()
                    return
                }
                val txt = txtRecords(info)
                val proto = txt["proto"]
                val hostId = txt["id"]?.lowercase()?.takeIf {
                    it.length == 32 && it.all { c -> c in '0'..'9' || c in 'a'..'f' }
                }
                val name = txt["name"]?.let(DiscoveryRules::sanitizeName)
                    ?.takeIf { it.isNotEmpty() }
                    ?: DiscoveryRules.sanitizeName(info.serviceName)
                val os = txt["os"].orEmpty()
                Log.i(
                    TAG,
                    "discovery: resolved ${info.serviceName} at $hostAddress:${info.port} id=$hostId",
                )
                val key = DiscoveryRules.nsdKey(info.serviceName, hostAddress, info.port)
                synchronized(lock) {
                    val known = candidates.containsKey(key)
                    val nsdCount = candidates.values.count { it.serviceName != null }
                    if (!known && nsdCount >= DiscoveryRules.MAX_NSD_CANDIDATES) {
                        Log.i(TAG, "discovery: ignored ${info.serviceName}: too many candidates")
                    } else {
                        candidates[key] = Candidate(
                            key = key,
                            transport = "wifi",
                            address = hostAddress,
                            port = info.port,
                            name = name,
                            os = os,
                            hostId = hostId,
                            serviceName = info.serviceName,
                            resolvedAt = SystemClock.uptimeMillis(),
                            outdated = proto != Protocol.VERSION.toString(),
                        )
                        if (hostId != null) {
                            retryAt.remove(hostId)
                            retryCounts.remove(hostId)
                        }
                    }
                }
                lastFoundMs = SystemClock.uptimeMillis()
                publishHosts()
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

    private fun txtRecords(info: NsdServiceInfo): Map<String, String> {
        val out = HashMap<String, String>()
        try {
            for ((key, value) in info.attributes) {
                if (value == null) continue
                out[key.lowercase()] = String(value, Charsets.UTF_8)
            }
        } catch (_: Throwable) {
        }
        return out
    }

    private fun readLong(buffer: ByteArray, offset: Int): Long {
        var value = 0L
        for (index in 0 until 8) value = (value shl 8) or (buffer[offset + index].toLong() and 0xFF)
        return value
    }

    private fun readShort(buffer: ByteArray, offset: Int): Int =
        ((buffer[offset].toInt() and 0xFF) shl 8) or (buffer[offset + 1].toInt() and 0xFF)

    private fun readFully(input: InputStream, buffer: ByteArray, offset: Int, length: Int) {
        var position = offset
        val end = offset + length
        while (position < end) {
            val read = input.read(buffer, position, end - position)
            if (read < 0) throw IOException("connection closed")
            position += read
        }
    }

    private fun sessionDescribe(t: Throwable): String = when (t) {
        is java.net.UnknownHostException -> "could not find that hostname"
        is java.net.SocketTimeoutException -> "no answer from the computer"
        is java.net.ConnectException -> "could not reach the computer"
        is IOException -> t.message ?: "connection lost"
        else -> t.message ?: t.javaClass.simpleName
    }

    private companion object {
        const val TAG = "Sidetab"
        const val TOUCH_TAG = "SidetabTouch"
        const val PORT = 7878
        const val LOOPBACK = "127.0.0.1"
        const val SERVICE_TYPE = "_sidetab._tcp"
        const val USB_KEY = "usb"
        const val MANUAL_PREFIX = "manual:"
        const val MAX_MESSAGE = 16 * 1024 * 1024
        const val PREFS = "sidetab"
        const val PREF_REGIONS_DISABLED = "regionsDisabled"
        const val MAX_HANDSHAKE = 65_536
        const val MAX_QUEUED = 512
        const val MAX_TILES = 8

        /** Longest wait between two region refresh requests. */
        const val REGION_KEYFRAME_MIN_MS = 400L

        const val TICK_MS = 400L
        /** Linux `TCP_QUICKACK` (not in [OsConstants]). */
        const val TCP_QUICKACK = 12
        const val RETRY_MS = 2000L
        const val RETRY_MAX_MS = 16000L
        const val STARTUP_GRACE_MS = 2000L
        const val USB_CONNECT_MS = 500
        const val WIFI_CONNECT_MS = 2500
        const val HELLO_TIMEOUT_MS = 20_000
        const val LIVE_SO_TIMEOUT_MS = 10_000
        const val ACTIVATION_TIMEOUT_MS = 25_000L
        const val PAIR_READ_TIMEOUT_MS = 95_000
        const val PAIR_TIMEOUT_MS = 90_000L
        const val SILENCE_MS = 4_000L
        const val SILENCE_STANDBY_MS = 8_000L
        const val PING_ACTIVE_MS = 1_000L
        const val PING_STANDBY_MS = 2_000L
        const val USB_BACKOFF_MAX_MS = 5_000L
        const val JOIN_MS = 1500L

        const val DISCOVERY_IDLE_MS = 15_000L
        const val WATCHDOG_TICK_MS = 5_000L
        const val RESTART_GAP_MS = 250L
        const val RESTART_BASE_MS = 1000L
        const val RESTART_MAX_MS = 8000L
        const val MAX_RESOLVE_ATTEMPTS = 2
        const val RESOLVE_RETRY_MS = 300L

        val POISON = Protocol.Message(-1, ByteArray(0))
    }
}

/**
 * The ack for a shown set or frame: the 16-byte form with the present and decode times in hybrid,
 * the pts-only 8-byte form otherwise (docs/protocol.md §"Hybrid motion stream").
 */
internal fun presentedAckFor(
    hybrid: Boolean,
    ptsUs: Long,
    tabletUs: Long,
    decodeUs: Long,
): Protocol.Message =
    if (hybrid) Protocol.presentedAck(ptsUs, tabletUs, decodeUs) else Protocol.presentedAck(ptsUs)
