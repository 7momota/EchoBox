package com.echobox.app.data

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import org.json.JSONArray
import org.json.JSONObject
import org.json.JSONTokener
import java.io.File
import java.security.MessageDigest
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
    val batchId: String = "",
    val attempts: Int = 0,
    val lastError: String = "",
    val pausedAuth: Boolean = false,
    val authFingerprint: String = "",
    val permanentlyFailed: Boolean = false,
    val externalMsgId: String = "",
    val forceDuplicate: Boolean = false,
    val appendNoteOnDuplicate: Boolean? = null,
)

internal sealed class QueueLoadResult {
    data class Ok(val entries: List<OfflineQueueEntry>, val needsPin: Boolean = false) : QueueLoadResult()
    object Corrupted : QueueLoadResult()
}

class ServerConfigStore private constructor(context: Context) {
    private val context = context.applicationContext
    @Volatile private var servers: List<ServerProfile>? = null
    @Volatile private var activeServerId: String? = null

    private val encrypted: SharedPreferences? by lazy(LOCK) {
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

    fun getServers(): List<ServerProfile> = synchronized(LOCK) {
        servers ?: java.util.Collections.unmodifiableList(loadServers()).also { servers = it }
    }

    private fun loadServers(): List<ServerProfile> {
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

    private fun saveServers(list: List<ServerProfile>) {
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
        servers = null
    }

    fun getActiveServer(): ServerProfile = synchronized(LOCK) {
        val servers = getServers()
        val activeId = activeServerId ?: encrypted?.getString(KEY_ACTIVE_SERVER_ID, "")?.also { activeServerId = it }
        return servers.firstOrNull { it.id == activeId }
            ?: servers.firstOrNull()
            ?: ServerProfile("default_ecs", "EchoBox 云端默认", ServerTrust.DEFAULT, "")
    }

    fun setActiveServerId(id: String) = synchronized(LOCK) {
        prefs.edit().putString(KEY_ACTIVE_SERVER_ID, id).apply()
        activeServerId = id
    }

    fun upsertAndActivateServer(name: String, baseUrl: String, accessToken: String): ServerProfile = synchronized(LOCK) {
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

    fun deleteServer(id: String): Unit = synchronized(LOCK) {
        val queue = loadOfflineQueueStrict() as? QueueLoadResult.Ok ?: return
        val removedServer = getServers().firstOrNull { it.id == id } ?: return
        val list = getServers().filterNot { it.id == id }
        if (list.isEmpty() || queue.entries.any { it.serverId == id }) return
        saveServers(list)
        if (prefs.getString(KEY_ACTIVE_SERVER_ID, null) == id) {
            setActiveServerId(list.first().id)
        }
        synchronized(CACHE_LOCK) {
            PrivateSnapshots.deleteForPrefix(offlineCacheDir, ServerTrust.keyForProfile(removedServer))
        }
    }

    @Volatile private var biometricLockEnabledCache: Boolean? = null
    var biometricLockEnabled: Boolean
        get() = biometricLockEnabledCache ?: synchronized(LOCK) {
            biometricLockEnabledCache ?: (encrypted?.getBoolean(KEY_BIOMETRIC_LOCK, false) ?: true)
                .also { biometricLockEnabledCache = it }
        }
        set(value) = synchronized(LOCK) {
            prefs.edit().putBoolean(KEY_BIOMETRIC_LOCK, value).apply()
            biometricLockEnabledCache = value
        }

    @Volatile private var screenshotHintsEnabledCache: Boolean? = null
    var screenshotHintsEnabled: Boolean
        get() = screenshotHintsEnabledCache ?: synchronized(LOCK) {
            screenshotHintsEnabledCache ?: (encrypted?.getBoolean("suggest_recent_screens", false) ?: false)
                .also { screenshotHintsEnabledCache = it }
        }
        set(value) = synchronized(LOCK) {
            prefs.edit().putBoolean("suggest_recent_screens", value).apply()
            screenshotHintsEnabledCache = value
        }

    @Volatile private var clipboardHintsEnabledCache: Boolean? = null
    var clipboardHintsEnabled: Boolean
        get() = clipboardHintsEnabledCache ?: synchronized(LOCK) {
            clipboardHintsEnabledCache ?: (encrypted?.getBoolean("suggest_clipboard_links", false) ?: false)
                .also { clipboardHintsEnabledCache = it }
        }
        set(value) = synchronized(LOCK) {
            prefs.edit().putBoolean("suggest_clipboard_links", value).apply()
            clipboardHintsEnabledCache = value
        }

    @Volatile private var instantShareEnabledCache: Boolean? = null
    var instantShareEnabled: Boolean
        get() = instantShareEnabledCache ?: synchronized(LOCK) {
            instantShareEnabledCache ?: (encrypted?.getBoolean("instant_share", true) ?: true)
                .also { instantShareEnabledCache = it }
        }
        set(value) = synchronized(LOCK) {
            prefs.edit().putBoolean("instant_share", value).apply()
            instantShareEnabledCache = value
        }

    @Volatile private var autoSubmitShareEnabledCache: Boolean? = null
    var autoSubmitShareEnabled: Boolean
        get() = autoSubmitShareEnabledCache ?: synchronized(LOCK) {
            autoSubmitShareEnabledCache ?: (encrypted?.getBoolean("auto_submit_share", false) ?: false)
                .also { autoSubmitShareEnabledCache = it }
        }
        set(value) = synchronized(LOCK) {
            prefs.edit().putBoolean("auto_submit_share", value).apply()
            autoSubmitShareEnabledCache = value
        }

    var lastPollIso: String?
        get() = encrypted?.getString(KEY_LAST_POLL_ISO, null)
        set(value) = prefs.edit().putString(KEY_LAST_POLL_ISO, value).apply()

    var lastSeenClipboardUrl: String
        get() = prefs.getString(KEY_LAST_CLIP_URL, "") ?: ""
        set(value) = prefs.edit().putString(KEY_LAST_CLIP_URL, value).apply()

    private fun notifiedEvents(): List<String> {
        val raw = prefs.getString("notified_order", null)
            ?: return prefs.getStringSet(KEY_NOTIFIED_EVENTS, emptySet()).orEmpty().toList()
        return runCatching {
            val array = JSONArray(raw)
            List(array.length()) { array.getString(it) }
        }.getOrDefault(emptyList())
    }

    fun isEventNotified(eventKey: String) = synchronized(LOCK) { eventKey in notifiedEvents() }

    fun markEventNotified(eventKey: String) = synchronized(LOCK) {
        val ordered = (notifiedEvents() + eventKey).distinct().takeLast(80)
        prefs.edit().remove(KEY_NOTIFIED_EVENTS).putString("notified_order", JSONArray(ordered).toString()).apply()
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
    fun getOfflineQueue(): List<OfflineQueueEntry> =
        (loadOfflineQueueStrict() as? QueueLoadResult.Ok)?.entries.orEmpty()

    internal fun loadOfflineQueueStrict(): QueueLoadResult = synchronized(LOCK) {
        try {
            val raw = prefs.getString(KEY_OFFLINE_QUEUE, null)
            if (raw.isNullOrBlank()) return@synchronized QueueLoadResult.Ok(emptyList())
            val originalOwner = getActiveServer().id
            val input = JSONTokener(raw)
            val arr = input.nextValue() as? JSONArray ?: return@synchronized QueueLoadResult.Corrupted
            if (input.nextClean() != '\u0000') return@synchronized QueueLoadResult.Corrupted
            val ids = HashSet<String>()
            var needsPin = false
            val entries = List(arr.length()) { i ->
                val o = arr.getJSONObject(i)
                val id = o.optString("id", "")
                val serverId = o.optString("serverId", "")
                if (id.isBlank() || serverId.isBlank()) needsPin = true
                require(id.isBlank() || ids.add(id))
                OfflineQueueEntry(
                    id = id.ifBlank { UUID.randomUUID().toString() },
                    kind = o.optString("kind", "text"),
                    rawText = o.optString("rawText", ""),
                    userNote = o.optString("userNote", ""),
                    collectionId = o.optString("collectionId", ""),
                    localFilePath = o.optString("localFilePath", ""),
                    filename = o.optString("filename", ""),
                    mimeType = o.optString("mimeType", "application/octet-stream"),
                    durationSec = o.optDouble("durationSec", 0.0),
                    createdAtMs = o.optLong("createdAtMs", System.currentTimeMillis()),
                    batchId = o.optString("batchId", ""),
                    attempts = o.optInt("attempts", 0),
                    lastError = o.optString("lastError", ""),
                    pausedAuth = o.optBoolean("pausedAuth", false),
                    authFingerprint = o.optString("authFingerprint", ""),
                    permanentlyFailed = o.optBoolean("permanentlyFailed", false),
                    externalMsgId = o.optString("externalMsgId", ""),
                    forceDuplicate = o.optBoolean("forceDuplicate", false),
                    appendNoteOnDuplicate = if (o.isNull("appendNoteOnDuplicate")) null
                        else o.optBoolean("appendNoteOnDuplicate"),
                    serverId = serverId.ifBlank { originalOwner },
                )
            }
            QueueLoadResult.Ok(entries, needsPin)
        } catch (_: Exception) {
            QueueLoadResult.Corrupted
        }
    }

    fun pinExistingQueue(): Boolean = synchronized(LOCK) {
        val queue = loadOfflineQueueStrict() as? QueueLoadResult.Ok ?: return@synchronized false
        !queue.needsPin || saveOfflineQueue(queue.entries)
    }

    fun enqueueOffline(entry: OfflineQueueEntry) = enqueueAll(listOf(entry), getActiveServer())

    fun enqueueAll(entries: List<OfflineQueueEntry>, owner: ServerProfile): Boolean = synchronized(LOCK) {
        val current = loadOfflineQueueStrict() as? QueueLoadResult.Ok ?: return@synchronized false
        if (owner != getActiveServer() || entries.any { it.serverId.isNotBlank() && it.serverId != owner.id }) {
            return@synchronized false
        }
        val fingerprint = tokenFingerprint(owner.accessToken)
        val added = entries.map {
            it.copy(serverId = owner.id, authFingerprint = it.authFingerprint.ifBlank { fingerprint })
        }
        saveOfflineQueue(current.entries + added)
    }

    fun resumeAuthorized(server: ServerProfile) = synchronized(LOCK) {
        if (server.accessToken.isBlank() || server !in getServers()) return@synchronized
        val queue = (loadOfflineQueueStrict() as? QueueLoadResult.Ok)?.entries ?: return@synchronized
        val fingerprint = tokenFingerprint(server.accessToken)
        fun canResume(entry: OfflineQueueEntry) = entry.serverId == server.id && entry.pausedAuth &&
            !entry.permanentlyFailed && (entry.authFingerprint.isBlank() || entry.authFingerprint == fingerprint)
        if (queue.any(::canResume)) {
            saveOfflineQueue(queue.map { if (canResume(it)) it.copy(pausedAuth = false) else it })
        }
    }

    // Apply only claimed rows so concurrent shares and other server queues survive.
    fun settle(updates: Map<String, OfflineQueueEntry?>): Boolean = synchronized(LOCK) {
        val current = (loadOfflineQueueStrict() as? QueueLoadResult.Ok)?.entries ?: return@synchronized false
        val remaining = current.mapNotNull { if (updates.containsKey(it.id)) updates[it.id] else it }
        if (!saveOfflineQueue(remaining)) return@synchronized false
        for (entry in current) {
            if (entry.id !in updates || updates[entry.id] != null || entry.localFilePath.isBlank()) continue
            if (remaining.any { it.localFilePath == entry.localFilePath }) continue
            runCatching {
                val file = File(entry.localFilePath).canonicalFile
                if (file.parentFile == offlineQueueDir.canonicalFile) file.delete()
            }
        }
        true
    }

    private fun saveOfflineQueue(list: List<OfflineQueueEntry>): Boolean = runCatching {
        require(list.all { it.id.isNotBlank() } && list.distinctBy { it.id }.size == list.size)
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
                    .put("batchId", e.batchId)
                    .put("attempts", e.attempts)
                    .put("lastError", e.lastError)
                    .put("pausedAuth", e.pausedAuth)
                    .put("authFingerprint", e.authFingerprint)
                    .put("permanentlyFailed", e.permanentlyFailed)
                    .put("externalMsgId", e.externalMsgId)
                    .put("forceDuplicate", e.forceDuplicate)
                    .putOpt("appendNoteOnDuplicate", e.appendNoteOnDuplicate)
                    .put("localFilePath", e.localFilePath)
                    .put("filename", e.filename)
                    .put("mimeType", e.mimeType)
                    .put("durationSec", e.durationSec)
                    .put("createdAtMs", e.createdAtMs)
            )
        }
        val previous = prefs.getString(KEY_OFFLINE_QUEUE, null)
        if (!prefs.edit().putString(KEY_OFFLINE_QUEUE, arr.toString()).commit()) {
            // SharedPreferences updates its memory map even on an unsuccessful disk write.
            prefs.edit().putString(KEY_OFFLINE_QUEUE, previous).commit()
            return@runCatching false
        }
        true
    }.getOrDefault(false)

    companion object {
        fun tokenFingerprint(token: String): String {
            val clean = token.trim()
            if (clean.isEmpty()) return ""
            val digest = MessageDigest.getInstance("SHA-256").digest(clean.toByteArray(Charsets.UTF_8))
            return digest.take(8).joinToString("") { "%02x".format(it) }
        }

        @Volatile private var instance: ServerConfigStore? = null

        fun getInstance(context: Context): ServerConfigStore =
            instance ?: synchronized(LOCK) {
                instance ?: ServerConfigStore(context.applicationContext).also { instance = it }
            }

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
