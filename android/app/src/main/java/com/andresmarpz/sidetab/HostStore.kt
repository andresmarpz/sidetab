package com.andresmarpz.sidetab

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject

/**
 * The paired computers, in the user's order, and the manual addresses they added. Everything
 * lives in app-private SharedPreferences, per docs/pairing.md §1.
 */
class HostStore(context: Context) {

    class HostInfo(
        val id: String,
        val name: String,
        val os: String,
        val publicKey: String,
        val lastAddress: String,
        val lastPort: Int,
        val pairedAt: Long,
        val lastSeen: Long,
    )

    class ManualEndpoint(
        val address: String,
        val port: Int,
        val hostId: String?,
    ) {
        val key: String
            get() = ManualAddress.formatHostPort(address, port)
    }

    private class Record(
        val id: String,
        var name: String,
        var os: String,
        var publicKey: String,
        var lastAddress: String,
        var lastPort: Int,
        val pairedAt: Long,
        var lastSeen: Long,
    )

    private val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
    private val lock = Any()
    private val hosts = ArrayList<Record>()
    private val manual = ArrayList<ManualEndpoint>()

    init {
        synchronized(lock) {
            loadHosts()
            loadManual()
        }
    }

    var lastActiveId: String?
        get() = synchronized(lock) { prefs.getString(KEY_LAST_ACTIVE, null) }
        set(value) {
            synchronized(lock) { prefs.edit().putString(KEY_LAST_ACTIVE, value).apply() }
        }

    fun all(): List<HostInfo> = synchronized(lock) { hosts.map { it.info() } }

    fun find(id: String): HostInfo? = synchronized(lock) {
        hosts.firstOrNull { it.id == id }?.info()
    }

    fun first(): HostInfo? = synchronized(lock) { hosts.firstOrNull()?.info() }

    fun upsert(
        id: String,
        name: String,
        os: String,
        publicKey: String,
        address: String,
        port: Int,
    ): HostInfo = synchronized(lock) {
        val now = System.currentTimeMillis()
        val existing = hosts.firstOrNull { it.id == id }
        if (existing != null) {
            existing.name = name.ifEmpty { existing.name }
            existing.os = os.ifEmpty { existing.os }
            existing.publicKey = publicKey
            existing.lastAddress = address
            existing.lastPort = port
            existing.lastSeen = now
        } else {
            hosts.add(
                Record(
                    id = id,
                    name = name.ifEmpty { "Computer" },
                    os = os,
                    publicKey = publicKey,
                    lastAddress = address,
                    lastPort = port,
                    pairedAt = now,
                    lastSeen = now,
                ),
            )
        }
        saveHosts()
        hosts.first { it.id == id }.info()
    }

    fun markSeen(id: String, address: String, port: Int) = synchronized(lock) {
        val record = hosts.firstOrNull { it.id == id } ?: return@synchronized
        record.lastSeen = System.currentTimeMillis()
        if (address.isNotEmpty()) {
            record.lastAddress = address
            record.lastPort = port
        }
        saveHosts()
    }

    fun forget(id: String) = synchronized(lock) {
        hosts.removeAll { it.id == id }
        if (prefs.getString(KEY_LAST_ACTIVE, null) == id) {
            prefs.edit().remove(KEY_LAST_ACTIVE).apply()
        }
        var changed = false
        for (index in manual.indices) {
            if (manual[index].hostId == id) {
                val endpoint = manual[index]
                manual[index] = ManualEndpoint(endpoint.address, endpoint.port, null)
                changed = true
            }
        }
        if (changed) saveManual()
        saveHosts()
    }

    fun rename(id: String, name: String) = synchronized(lock) {
        val record = hosts.firstOrNull { it.id == id } ?: return@synchronized
        record.name = name.ifBlank { record.name }
        saveHosts()
    }

    /** Moves a host one slot left (-1) or right (+1), keeping the list order stable. */
    fun move(id: String, delta: Int): Boolean = synchronized(lock) {
        val index = hosts.indexOfFirst { it.id == id }
        if (index < 0) return@synchronized false
        val target = index + delta
        if (target !in hosts.indices) return@synchronized false
        val record = hosts.removeAt(index)
        hosts.add(target, record)
        saveHosts()
        true
    }

    fun manualEndpoints(): List<ManualEndpoint> = synchronized(lock) { manual.toList() }

    fun findManual(key: String): ManualEndpoint? = synchronized(lock) {
        manual.firstOrNull { it.key == key }
    }

    fun addManualEndpoint(address: String, port: Int): ManualEndpoint = synchronized(lock) {
        val existing = manual.firstOrNull { it.address == address && it.port == port }
        if (existing != null) {
            existing
        } else {
            val endpoint = ManualEndpoint(address, port, null)
            manual.add(endpoint)
            saveManual()
            endpoint
        }
    }

    fun setManualHost(address: String, port: Int, hostId: String?) = synchronized(lock) {
        if (hostId != null) {
            val stale = manual.filter {
                it.hostId == hostId && (it.address != address || it.port != port)
            }
            if (stale.isNotEmpty()) {
                manual.removeAll(stale)
                saveManual()
            }
        }
        val index = manual.indexOfFirst { it.address == address && it.port == port }
        if (index < 0) return@synchronized
        val endpoint = manual[index]
        if (endpoint.hostId == hostId) return@synchronized
        manual[index] = ManualEndpoint(address, port, hostId)
        saveManual()
    }

    fun removeManualEndpoint(address: String, port: Int): Boolean = synchronized(lock) {
        val removed = manual.removeAll { it.address == address && it.port == port }
        if (removed) saveManual()
        removed
    }

    fun removeManualByKey(key: String): Boolean = synchronized(lock) {
        val removed = manual.removeAll { it.key == key }
        if (removed) saveManual()
        removed
    }

    private fun Record.info() = HostInfo(
        id = id,
        name = name,
        os = os,
        publicKey = publicKey,
        lastAddress = lastAddress,
        lastPort = lastPort,
        pairedAt = pairedAt,
        lastSeen = lastSeen,
    )

    private fun loadHosts() {
        hosts.clear()
        val text = prefs.getString(KEY_HOSTS, null) ?: return
        try {
            val array = JSONArray(text)
            for (index in 0 until array.length()) {
                val json = array.getJSONObject(index)
                val id = json.optString("id", "")
                val publicKey = json.optString("publicKey", "")
                if (id.length != 32 || publicKey.isEmpty()) continue
                hosts.add(
                    Record(
                        id = id,
                        name = json.optString("name", "Computer"),
                        os = json.optString("os", ""),
                        publicKey = publicKey,
                        lastAddress = json.optString("lastAddress", ""),
                        lastPort = json.optInt("lastPort", 7878),
                        pairedAt = json.optLong("pairedAt", 0),
                        lastSeen = json.optLong("lastSeen", 0),
                    ),
                )
            }
        } catch (t: Throwable) {
            hosts.clear()
        }
    }

    private fun loadManual() {
        manual.clear()
        val text = prefs.getString(KEY_MANUAL, null) ?: return
        try {
            val array = JSONArray(text)
            for (index in 0 until array.length()) {
                val json = array.getJSONObject(index)
                val address = json.optString("address", "")
                val port = json.optInt("port", 7878)
                if (address.isEmpty() || port !in 1..65535) continue
                val hostId = json.optString("hostId", "").ifEmpty { null }
                manual.add(ManualEndpoint(address, port, hostId))
            }
        } catch (t: Throwable) {
            manual.clear()
        }
    }

    private fun saveHosts() {
        val array = JSONArray()
        for (record in hosts) {
            array.put(
                JSONObject()
                    .put("id", record.id)
                    .put("name", record.name)
                    .put("os", record.os)
                    .put("publicKey", record.publicKey)
                    .put("lastAddress", record.lastAddress)
                    .put("lastPort", record.lastPort)
                    .put("pairedAt", record.pairedAt)
                    .put("lastSeen", record.lastSeen),
            )
        }
        prefs.edit().putString(KEY_HOSTS, array.toString()).apply()
    }

    private fun saveManual() {
        val array = JSONArray()
        for (endpoint in manual) {
            array.put(
                JSONObject()
                    .put("address", endpoint.address)
                    .put("port", endpoint.port)
                    .put("hostId", endpoint.hostId ?: ""),
            )
        }
        prefs.edit().putString(KEY_MANUAL, array.toString()).apply()
    }

    private companion object {
        const val PREFS = "sidetab_hosts"
        const val KEY_HOSTS = "hosts"
        const val KEY_MANUAL = "manual"
        const val KEY_LAST_ACTIVE = "lastActive"
    }
}
