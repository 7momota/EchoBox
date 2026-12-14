package com.echobox.app.data

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID

data class ServerProfile(
    val id: String,
    val name: String,
    val baseUrl: String,
    val accessToken: String,
)

data class OfflineQueueEntry(
    val id: String,
    val kind: String, // "text" | "media" | "voice"
    val rawText: String,
    val userNote: String,
    val collectionId: String,
    val localFilePath: String,
    val filename: String,
    val mimeType: String,
    val durationSec: Double,
    val createdAtMs: Long,
    val serverId: String = "",
)

class ServerConfigStore(private val context: Context) {

    private val encrypted: SharedPreferences? by lazy(LazyThreadSafetyMode.PUBLICATION) {
        synchronized(LOCK) {
            runCatching {
                val masterKey = MasterKey.Builder(context)
                    .setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build()
                EncryptedSharedPreferences.create(
                    context, "echobox_secure_prefs", masterKey,
                    EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                    EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
                ).also { migrateLegacy(it) }
            }.getOrNull()
        }
    }

    val storageAvailable: Boolean get() = encrypted != null
    // Never fall back to a plaintext file for a token or pending upload.
    private val prefs: SharedPreferences get() = checkNotNull(encrypted) { "Android 安全存储暂不可用" }

    private fun migrateLegacy(target: SharedPreferences) {
        val old = context.getSharedPreferences("echobox_fallback_prefs", Context.MODE_PRIVATE)
        val entries = old.all
        if (entries.isEmpty()) return
        // A prior fallback may contain pending uploads even when secure server
        // settings already exist. Never overwrite the secure copy on conflict.
        val changes = target.edit()
        for ((key, value) in entries) {
            if (target.contains(key)) continue
            if (key == KEY_OFFLINE_QUEUE && target.contains(KEY_SERVERS) &&
                entries[KEY_SERVERS] != target.getString(KEY_SERVERS, null)) continue
            when (value) {
                is String -> changes.putString(key, value)
                is Boolean -> changes.putBoolean(key, value)
                is Set<*> -> changes.putStringSet(key, value.filterIsInstance<String>().toSet())
                is Int -> changes.putInt(key, value)
                is Long -> changes.putLong(key, value)
                is Float -> changes.putFloat(key, value)
            }
        }
        if (changes.commit() && entries.all { target.all[it.key] == it.value }) {
            old.edit().clear().apply()
        }
    }

    private val offlineCacheDir: File
        get() = File(context.filesDir, "offline_cache").apply { mkdirs() }

    val offlineQueueDir: File
        get() = File(context.filesDir, "offline_queue").apply { mkdirs() }

    fun getServers(): List<ServerProfile> {
        if (!storageAvailable) return emptyList()
        val raw = prefs.getString(KEY_SERVERS, null)
        if (raw.isNullOrBlank()) {
            val defaultProfile = ServerProfile(
                id = "default_ecs",
                name = "EchoBox 云端默认",
                baseUrl = ServerTrust.DEFAULT,
                accessToken = "",
            )
            saveServers(listOf(defaultProfile))
            setActiveServerId(defaultProfile.id)
            return listOf(defaultProfile)
        }
        return try {
            val arr = JSONArray(raw)
            var upgraded = false
            val profiles = (0 until arr.length()).mapNotNull { i ->
                val o = arr.optJSONObject(i) ?: return@mapNotNull null
                val original = o.optString("baseUrl", "")
                if (original.isBlank()) return@mapNotNull null
                val normalized = normalizeBaseUrl(original)
                if (normalized != original) {
                    o.put("baseUrl", normalized)
                    upgraded = true
                }
                ServerProfile(
                    id = o.optString("id", UUID.randomUUID().toString()),
                    name = o.optString("name", "EchoBox"),
                    baseUrl = normalized,
                    accessToken = o.optString("accessToken", ""),
                )
            }
            if (upgraded && prefs.getString(KEY_SERVERS, null) == raw) {
                prefs.edit().putString(KEY_SERVERS, arr.toString()).apply()
            }
            profiles
        } catch (_: Exception) {
            emptyList()
        }
    }

    fun saveServers(list: List<ServerProfile>) {
        val arr = JSONArray()
        for (s in list) {
            arr.put(
                JSONObject()
                    .put("id", s.id)
                    .put("name", s.name.trim().ifEmpty { "EchoBox" })
                    .put("baseUrl", normalizeBaseUrl(s.baseUrl))
                    .put("accessToken", s.accessToken.trim())
            )
        }
        prefs.edit().putString(KEY_SERVERS, arr.toString()).apply()
    }

    fun getActiveServer(): ServerProfile {
        val servers = getServers()
        val activeId = encrypted?.getString(KEY_ACTIVE_SERVER_ID, null)
        return servers.firstOrNull { it.id == activeId }
            ?: servers.firstOrNull()
            ?: ServerProfile("default_ecs", "EchoBox 云端默认", ServerTrust.DEFAULT, "")
    }

    fun setActiveServerId(id: String) {
        prefs.edit().putString(KEY_ACTIVE_SERVER_ID, id).apply()
    }

    fun upsertAndActivateServer(name: String, baseUrl: String, accessToken: String): ServerProfile {
        val cleanUrl = normalizeBaseUrl(baseUrl)
        require(ServerTrust.valid(cleanUrl))
        val cleanName = name.trim().ifEmpty { cleanUrl.removePrefix("https://").removePrefix("http://") }
        val cleanTok = accessToken.trim()
        val list = getServers().toMutableList()
        val existingIdx = list.indexOfFirst { it.baseUrl.equals(cleanUrl, ignoreCase = true) }
        val profile = if (existingIdx >= 0) {
            val prev = list[existingIdx]
            prev.copy(
                name = cleanName,
                baseUrl = cleanUrl,
                accessToken = if (cleanTok.isNotEmpty()) cleanTok else prev.accessToken,
            ).also { list[existingIdx] = it }
        } else {
            ServerProfile(
                id = UUID.randomUUID().toString(),
                name = cleanName,
                baseUrl = cleanUrl,
                accessToken = cleanTok,
            ).also { list.add(it) }
        }
        saveServers(list)
        setActiveServerId(profile.id)
        return profile
    }

    fun updateActiveToken(owner: ServerProfile, token: String): Boolean = synchronized(LOCK) {
        if (!storageAvailable || owner != getActiveServer()) return@synchronized false
        val clean = token.trim()
        if (owner.accessToken != clean) {
            saveServers(getServers().map {
                if (it.id == owner.id) it.copy(accessToken = clean) else it
            })
        }
        true
    }

    fun deleteServer(id: String) {
        val list = getServers().filterNot { it.id == id }
        if (list.isEmpty()) return
        saveServers(list)
        if (prefs.getString(KEY_ACTIVE_SERVER_ID, null) == id) {
            setActiveServerId(list.first().id)
        }
    }

    var biometricLockEnabled: Boolean
        get() = encrypted?.getBoolean(KEY_BIOMETRIC_LOCK, false) ?: true
        set(value) = prefs.edit().putBoolean(KEY_BIOMETRIC_LOCK, value).apply()

    var screenshotHints: Boolean
        get() = encrypted?.getBoolean("suggest_recent_screens", false) == true
        set(value) = prefs.edit().putBoolean("suggest_recent_screens", value).apply()

    var clipboardHints: Boolean
        get() = encrypted?.getBoolean("suggest_clipboard_links", false) == true
        set(value) = prefs.edit().putBoolean("suggest_clipboard_links", value).apply()

    var lastPollIso: String?
        get() = encrypted?.getString(KEY_LAST_POLL_ISO, null)
        set(value) = prefs.edit().putString(KEY_LAST_POLL_ISO, value).apply()

    var lastSeenClipboardUrl: String
        get() = prefs.getString(KEY_LAST_CLIP_URL, "") ?: ""
        set(value) = prefs.edit().putString(KEY_LAST_CLIP_URL, value).apply()

    fun isEventNotified(eventKey: String): Boolean {
        val set = prefs.getStringSet(KEY_NOTIFIED_EVENTS, emptySet()) ?: emptySet()
        return set.contains(eventKey)
    }

    fun markEventNotified(eventKey: String) {
        val cur = (prefs.getStringSet(KEY_NOTIFIED_EVENTS, emptySet()) ?: emptySet()).toMutableSet()
        cur.add(eventKey)
        // Bound history size cleanly
        val trimmed = if (cur.size > 120) cur.toList().takeLast(80).toSet() else cur
        prefs.edit().putStringSet(KEY_NOTIFIED_EVENTS, trimmed).apply()
    }

    // ==================== Offline Cache (Feed / Details / Todos / Collections) ====================
    // 4.3 used unscoped JSON. Bind a single-owner cache once, before a server or login can change.
    // An ambiguous cache is retained, encrypted, but never attached to an arbitrary account.
    fun pinLegacyCache() = synchronized(LOCK) {
        if (!storageAvailable || prefs.contains(KEY_LEGACY_CACHE)) return@synchronized
        val only = getServers().singleOrNull()?.takeIf { it.accessToken.isNotBlank() }
        val ownerKey = only?.let { ServerTrust.keyForProfile(it) } ?: "unassigned"
        prefs.edit().putString(KEY_LEGACY_CACHE, ownerKey).commit()
    }

    fun migrateLegacyCache() {
        pinLegacyCache()
        val prefix = encrypted?.getString(KEY_LEGACY_CACHE, null) ?: return
        offlineCacheDir.listFiles()?.forEach { file ->
            if (file.extension != "json" || !file.isFile || file.length() > 8 * 1024 * 1024) return@forEach
            val key = file.nameWithoutExtension
            if (!CACHE_KEY.matches(key)) return@forEach
            synchronized(CACHE_LOCK) {
                runCatching {
                    val name = prefix + "_" + key
                    val content = file.readText()
                    // Never replace a newer encrypted snapshot with stale data.
                    val target = if (PrivateSnapshots.read(offlineCacheDir, name) == null) name else "legacy_" + name
                    if (PrivateSnapshots.save(offlineCacheDir, target, content) &&
                        PrivateSnapshots.read(offlineCacheDir, target) == content) file.delete()
                }
            }
        }
    }

    fun saveOfflineSnapshot(key: String, json: String, owner: ServerProfile = getActiveServer()) {
        if (owner.accessToken.isBlank() || owner != getActiveServer() || !CACHE_KEY.matches(key)) return
        val name = ServerTrust.keyForProfile(owner) + "_" + key
        synchronized(CACHE_LOCK) { PrivateSnapshots.save(offlineCacheDir, name, json) }
    }

    fun readOfflineSnapshot(key: String, owner: ServerProfile = getActiveServer()): String {
        if (owner.accessToken.isBlank() || owner != getActiveServer() || !CACHE_KEY.matches(key)) return ""
        val prefix = ServerTrust.keyForProfile(owner)
        val name = prefix + "_" + key
        val content = synchronized(CACHE_LOCK) {
            PrivateSnapshots.read(offlineCacheDir, name) ?: run {
                if (prefs.getString(KEY_LEGACY_CACHE, null) != prefix) return ""
                val file = File(offlineCacheDir, "$key.json")
                runCatching { if (file.isFile && file.length() <= 8 * 1024 * 1024) file.readText() else "" }
                    .getOrDefault("")
            }
        }
        return if (owner == getActiveServer()) content else ""
    }

    // ==================== Persistent Offline Ingest Queue ====================
    @Synchronized
    fun getOfflineQueue(): List<OfflineQueueEntry> {
        val raw = encrypted?.getString(KEY_OFFLINE_QUEUE, null) ?: return emptyList()
        val originalOwner = getActiveServer().id
        return try {
            val arr = JSONArray(raw)
            (0 until arr.length()).mapNotNull { i ->
                val o = arr.optJSONObject(i) ?: return@mapNotNull null
                OfflineQueueEntry(
                    id = o.optString("id", UUID.randomUUID().toString()),
                    kind = o.optString("kind", "text"),
                    rawText = o.optString("rawText", ""),
                    userNote = o.optString("userNote", ""),
                    collectionId = o.optString("collectionId", ""),
                    localFilePath = o.optString("localFilePath", ""),
                    filename = o.optString("filename", ""),
                    mimeType = o.optString("mimeType", "application/octet-stream"),
                    durationSec = o.optDouble("durationSec", 0.0),
                    createdAtMs = o.optLong("createdAtMs", System.currentTimeMillis()),
                    serverId = o.optString("serverId", "").ifBlank { originalOwner },
                )
            }
        } catch (_: Exception) {
            emptyList()
        }
    }

    fun pinExistingQueue() = synchronized(LOCK) {
        val old = encrypted?.getString(KEY_OFFLINE_QUEUE, null) ?: return@synchronized
        val entries = getOfflineQueue()
        if (entries.isNotEmpty() && runCatching {
            val rows = JSONArray(old)
            rows.length() == entries.size && (0 until rows.length()).any {
                rows.getJSONObject(it).optString("serverId").isBlank()
            }
        }.getOrDefault(false)) saveOfflineQueue(entries)
    }

    fun enqueueOffline(entry: OfflineQueueEntry) = synchronized(LOCK) {
        val list = getOfflineQueue().toMutableList()
        list.add(entry.copy(serverId = entry.serverId.ifBlank { getActiveServer().id }))
        saveOfflineQueue(list)
    }

    fun removeOfflineEntry(id: String) = synchronized(LOCK) {
        val cur = getOfflineQueue()
        cur.firstOrNull { it.id == id }?.localFilePath?.takeIf { it.isNotBlank() }?.let { path ->
            runCatching {
                val owned = File(path).canonicalFile
                if (owned.parentFile == offlineQueueDir.canonicalFile) owned.delete()
            }
        }
        saveOfflineQueue(cur.filterNot { it.id == id })
    }

    private fun saveOfflineQueue(list: List<OfflineQueueEntry>) {
        val arr = JSONArray()
        for (e in list) {
            arr.put(
                JSONObject()
                    .put("id", e.id)
                    .put("kind", e.kind)
                    .put("rawText", e.rawText)
                    .put("userNote", e.userNote)
                    .put("collectionId", e.collectionId)
                    .put("serverId", e.serverId)
                    .put("localFilePath", e.localFilePath)
                    .put("filename", e.filename)
                    .put("mimeType", e.mimeType)
                    .put("durationSec", e.durationSec)
                    .put("createdAtMs", e.createdAtMs)
            )
        }
        prefs.edit().putString(KEY_OFFLINE_QUEUE, arr.toString()).apply()
    }

    companion object {
        private val LOCK = Any()
        private val CACHE_LOCK = Any()
        private val CACHE_KEY = Regex("[a-zA-Z0-9._-]{1,90}")
        private const val KEY_LEGACY_CACHE = "legacy_snapshot_owner_v1"
        private const val KEY_SERVERS = "servers_json"
        private const val KEY_ACTIVE_SERVER_ID = "active_server_id"
        private const val KEY_BIOMETRIC_LOCK = "biometric_lock"
        private const val KEY_LAST_POLL_ISO = "last_poll_iso"
        private const val KEY_LAST_CLIP_URL = "last_clip_url"
        private const val KEY_NOTIFIED_EVENTS = "notified_events"
        private const val KEY_OFFLINE_QUEUE = "offline_queue_json"

        fun normalizeBaseUrl(raw: String): String = ServerTrust.normalize(raw)
    }
}
