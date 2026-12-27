package com.echobox.app.data

import android.content.ContentValues
import android.content.Context
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.MultipartBody
import okhttp3.Call
import okhttp3.Response
import okhttp3.Callback
import java.io.IOException
import java.util.Locale
import java.util.UUID
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlin.coroutines.resumeWithException
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.asRequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.security.MessageDigest
import com.echobox.app.BuildConfig
import java.util.concurrent.TimeUnit

@OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)
internal suspend fun Call.awaitResponse(): Response = suspendCancellableCoroutine { continuation ->
    continuation.invokeOnCancellation { cancel() }
    enqueue(object : Callback {
        override fun onFailure(call: Call, e: IOException) {
            if (continuation.isActive) continuation.resumeWithException(e)
        }
        override fun onResponse(call: Call, response: Response) {
            if (continuation.isActive) {
                continuation.resume(response) { response.close() }
            } else {
                response.close()
            }
        }
    })
}

data class IngestResult(
    val ok: Boolean,
    val itemId: String = "",
    val deduplicated: Boolean = false,
    val existingTitle: String = "",
    val noteAppended: Boolean = false,
    val error: String = "",
    val httpCode: Int = 0,
    val retryable: Boolean = !ok && (httpCode == 0 || httpCode == 408 || httpCode == 429 || httpCode in 500..599),
)

private fun invalidReceipt(code: Int) =
    IngestResult(false, error = "服务器返回无效入库回执", httpCode = code)

internal fun ingestReceipt(code: Int, field: (String) -> Any?): IngestResult {
    fun id(key: String): String = when (val value = field(key)) {
        is String -> value.trim()
        is Number -> value.toString()
        else -> ""
    }
    val itemId = id("item_id").ifBlank { id("id") }
    val status = (field("status") as? String)?.trim().orEmpty()
    val deduplicated = field("deduplicated") == true
    if (field("ok") == false || status.lowercase() in setOf("error", "failed", "failure", "rejected") ||
        (itemId.isBlank() && status.isBlank() && !deduplicated)
    ) return invalidReceipt(code)
    return IngestResult(
        ok = true, httpCode = code, itemId = itemId, deduplicated = deduplicated,
        existingTitle = field("existing_title") as? String ?: "",
        noteAppended = field("note_appended") == true,
    )
}

data class CollectionItem(val id: String, val name: String)

data class WidgetTodoItem(
    val id: String,
    val itemId: String,
    val title: String,
    val dueHint: String,
    val isCompleted: Boolean,
)

data class OtaReleaseInfo(
    val hasRelease: Boolean,
    val hasUpdate: Boolean,
    val versionCode: Int,
    val versionName: String,
    val downloadUrl: String,
    val changelog: String,
    val forceUpdate: Boolean,
    val sizeBytes: Long,
    val sha256: String,
    val serverId: String,
)

data class PollEvent(
    val kind: String,
    val id: String,
    val title: String,
    val subtitle: String,
    val timestamp: String,
)

internal fun cookieProbeResult(ok: Boolean, status: String, message: String): Pair<Boolean, String> =
    ok to message.ifBlank {
        when {
            ok -> "已同步"
            status == "restricted" -> "平台限制了检测，暂时无法确认登录态"
            status == "unknown" -> "暂时无法确认登录态，请稍后重试"
            else -> "登录态检测未通过"
        }
    }

class EchoBoxApiClient(
    private val store: ServerConfigStore,
    private val pinnedServer: ServerProfile? = null,
) {

    // Share sockets and dispatcher between activities, widgets and workers.
    // Each request still resolves credentials from its own store.
    private companion object {
        val http = OkHttpClient.Builder()
            .followRedirects(false)
            .followSslRedirects(false)
            .connectTimeout(15, TimeUnit.SECONDS)
            .readTimeout(90, TimeUnit.SECONDS)
            .writeTimeout(90, TimeUnit.SECONDS)
            .build()
        val fastClient = http.newBuilder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .writeTimeout(15, TimeUnit.SECONDS)
            .callTimeout(20, TimeUnit.SECONDS).build()
        val mediaClient = http.newBuilder()
            .connectTimeout(8, TimeUnit.SECONDS)
            .readTimeout(45, TimeUnit.SECONDS)
            .writeTimeout(45, TimeUnit.SECONDS)
            .callTimeout(60, TimeUnit.SECONDS).build()
        val singles = Semaphore(3)
    }

    private val jsonMedia = "application/json; charset=utf-8".toMediaType()

    private fun authReqBuilder(path: String, profile: ServerProfile = pinnedServer ?: store.getActiveServer()): Request.Builder {
        val b = Request.Builder().url(ServerTrust.apiUrl(profile.baseUrl, path))
        if (profile.accessToken.isNotBlank()) {
            b.header("Authorization", "Bearer ${profile.accessToken}")
        }
        return b
    }

    fun testServer(baseUrl: String, token: String): Pair<Boolean, String> {
        val cleanBase = ServerConfigStore.normalizeBaseUrl(baseUrl)
        if (!ServerTrust.valid(cleanBase)) return false to "请填写 HTTPS 地址，未发送凭证"
        return try {
            val hReq = Request.Builder().url("$cleanBase/health").get().build()
            http.newCall(hReq).execute().use { resp ->
                if (!resp.isSuccessful) return false to "健康检查失败 (HTTP ${resp.code})"
            }
            if (token.isNotBlank()) {
                val aReq = Request.Builder()
                    .url("$cleanBase/api/v1/settings")
                    .header("Authorization", "Bearer ${token.trim()}")
                    .get()
                    .build()
                http.newCall(aReq).execute().use { resp ->
                    if (resp.code == 401) return false to "服务器可连，但 ACCESS_TOKEN 无效"
                    if (!resp.isSuccessful) return false to "认证接口异常 (HTTP ${resp.code})"
                }
            }
            true to "连接正常且鉴权通过！"
        } catch (e: Exception) {
            false to "无法连接服务器：${e.message}"
        }
    }

    fun claimPairCode(baseUrl: String, rawCode: String): Pair<Boolean, String> {
        val cleanBase = ServerConfigStore.normalizeBaseUrl(baseUrl)
        if (ServerTrust.isPlaceholder(cleanBase) || !ServerTrust.valid(cleanBase)) {
            return false to "请先填写你自己的受信任 HTTPS 服务器地址"
        }
        val code = rawCode.trim()
        if (code.length < 4) return false to "请填写 8 位配对码（例如 K7M9-P2QX）"
        return try {
            val body = JSONObject().put("code", code).toString().toRequestBody(jsonMedia)
            val req = Request.Builder()
                .url(ServerTrust.apiUrl(cleanBase, "/api/v1/settings/pair/claim"))
                .post(body)
                .build()
            http.newCall(req).execute().use { resp ->
                val txt = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    return false to parseError(txt, "配对码无效或已过期，请在电脑/网页端重新生成")
                }
                val token = JSONObject(txt).optString("access_token", "").trim()
                if (token.isBlank()) return false to "服务器未返回有效访问密钥"
                true to token
            }
        } catch (e: Exception) {
            false to "配对请求失败：${e.message}"
        }
    }

    suspend fun warmConnection() {
        val base = (pinnedServer ?: store.getActiveServer()).baseUrl
        if (!ServerTrust.valid(base) || ServerTrust.isPlaceholder(base)) return
        try {
            val call = fastClient.newCall(Request.Builder().url("$base/health").get().build())
            call.timeout().timeout(3, TimeUnit.SECONDS)
            call.awaitResponse().use { it.body?.bytes() }
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) { /* Optional connection warmup. */ }
    }

    suspend fun checkReceipt(externalMsgId: String): Boolean = try {
        val encoded = java.net.URLEncoder.encode(externalMsgId, "UTF-8")
            .replace("+", "%20")
            .replace("%3A", ":")
        val path = "/api/v1/ingest/receipts/$encoded"
        fastClient.newCall(authReqBuilder(path).get().build()).awaitResponse().use {
            it.isSuccessful && JSONObject(it.body?.string().orEmpty()).optBoolean("found")
        }
    } catch (e: CancellationException) {
        throw e
    } catch (_: Exception) {
        false
    }

    private fun textPayload(entry: OfflineQueueEntry) = JSONObject()
        .put("connector", "android_share")
        .put("external_msg_id", entry.externalMsgId.ifBlank { ShareUploadCoordinator.externalMsgId(entry) })
        .put("raw_text", entry.rawText)
        .put("force_duplicate", entry.forceDuplicate)
        .put("append_note_on_duplicate", entry.appendNoteOnDuplicate ?: entry.userNote.isNotBlank())
        .apply {
            if (entry.userNote.isNotBlank()) put("user_note", entry.userNote)
            if (entry.collectionId.isNotBlank()) put("collection_id", entry.collectionId)
        }

    private fun success(j: JSONObject?, code: Int): IngestResult =
        if (j == null) invalidReceipt(code) else ingestReceipt(code, j::opt)

    private suspend fun send(client: OkHttpClient, req: Request, count: Int? = null): List<IngestResult> {
        fun failed(code: Int = 0, msg: String? = null) = List(count ?: 1) {
            val fallback = if (code == 0) "网络或响应异常" else "上传失败 (HTTP $code)"
            IngestResult(false, error = msg?.ifBlank { fallback } ?: fallback, httpCode = code)
        }
        return try {
            client.newCall(req).awaitResponse().use { resp ->
                val rawBody = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    return failed(resp.code, parseError(rawBody, "上传失败 (HTTP ${resp.code})"))
                }
                val json = runCatching {
                    val input = org.json.JSONTokener(rawBody)
                    val obj = input.nextValue() as JSONObject
                    require(input.nextClean() == '\u0000')
                    obj
                }.getOrNull()
                if (count == null) return listOf(success(json, resp.code))
                val rows = json?.optJSONArray("results")
                if (rows == null || rows.length() != count) return List(count) { invalidReceipt(resp.code) }
                List(count) { success(rows.optJSONObject(it), resp.code) }
            }
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            failed()
        }
    }

    suspend fun ingestTextOrUrl(entry: OfflineQueueEntry): IngestResult {
        val req = authReqBuilder("/api/v1/ingest")
            .post(textPayload(entry).toString().toRequestBody(jsonMedia)).build()
        return send(fastClient, req).single()
    }

    suspend fun ingestBatch(entries: List<OfflineQueueEntry>): List<IngestResult> {
        require(entries.size in 1..10)
        if (entries.size == 1) return listOf(ingestTextOrUrl(entries[0]))
        val body = JSONObject().put("items", JSONArray(entries.map(::textPayload)))
        val req = authReqBuilder("/api/v1/ingest/batch")
            .post(body.toString().toRequestBody(jsonMedia)).build()
        val results = send(fastClient, req, entries.size)
        val firstCode = results.first().httpCode
        if (firstCode !in listOf(404, 405) && firstCode !in listOf(400, 422)) return results
        return coroutineScope {
            entries.map { entry -> async { singles.withPermit { ingestTextOrUrl(entry) } } }.awaitAll()
        }
    }

    suspend fun ingestMediaFile(
        file: File,
        filename: String,
        mimeType: String,
        userNote: String = "",
        collectionId: String = "",
        externalMsgId: String = "android_share:${UUID.randomUUID()}",
        connector: String = "android_share",
    ): IngestResult {
        val mb = MultipartBody.Builder().setType(MultipartBody.FORM)
            .addFormDataPart("connector", connector)
            .addFormDataPart("external_msg_id", externalMsgId)
            .addFormDataPart(
                "file",
                filename.ifBlank { file.name },
                file.asRequestBody((mimeType.ifBlank { "application/octet-stream" }).toMediaTypeOrNull())
            )
        if (userNote.isNotBlank()) mb.addFormDataPart("user_note", userNote)
        if (collectionId.isNotBlank()) mb.addFormDataPart("collection_id", collectionId)

        val req = authReqBuilder("/api/v1/ingest/media").post(mb.build()).build()
        return send(mediaClient, req).single()
    }

    suspend fun ingestVoiceFile(
        file: File,
        durationSec: Double,
        userNote: String = "",
        collectionId: String = "",
        externalMsgId: String = "android_share:${UUID.randomUUID()}",
        connector: String = "android_voice",
    ): IngestResult {
        val mb = MultipartBody.Builder().setType(MultipartBody.FORM)
            .addFormDataPart("connector", connector)
            .addFormDataPart("external_msg_id", externalMsgId)
            .addFormDataPart("duration_sec", String.format(Locale.US, "%.1f", durationSec))
            .addFormDataPart("file", file.name, file.asRequestBody("audio/mp4".toMediaTypeOrNull()))
        if (userNote.isNotBlank()) mb.addFormDataPart("user_note", userNote)
        if (collectionId.isNotBlank()) mb.addFormDataPart("collection_id", collectionId)

        val req = authReqBuilder("/api/v1/ingest/voice").post(mb.build()).build()
        return send(mediaClient, req).single()
    }

    suspend fun fetchCollections(): List<CollectionItem> {
        val owner = pinnedServer ?: store.getActiveServer()
        if (owner.accessToken.isBlank() || owner != store.getActiveServer()) return emptyList()
        return try {
            val req = authReqBuilder("/api/v1/collections", owner).get().build()
            fastClient.newCall(req).awaitResponse().use { resp ->
                val txt = resp.body?.string().orEmpty()
                if (resp.code in 400..499) return emptyList()
                if (!resp.isSuccessful) return loadCachedCollections(owner)
                if (store.getActiveServer() != owner) return emptyList()
                store.saveOfflineSnapshot("collections", txt, owner)
                parseCollections(txt)
            }
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            loadCachedCollections(owner)
        }
    }

    fun loadCachedCollections(owner: ServerProfile): List<CollectionItem> {
        val raw = store.readOfflineSnapshot("collections", owner)
        return if (raw.isNotBlank() && store.getActiveServer() == owner) parseCollections(raw) else emptyList()
    }

    private fun parseCollections(raw: String): List<CollectionItem> {
        return try {
            val arr = JSONArray(raw)
            (0 until arr.length()).mapNotNull { i ->
                val o = arr.optJSONObject(i) ?: return@mapNotNull null
                CollectionItem(o.optString("id"), o.optString("name"))
            }
        } catch (_: Exception) {
            emptyList()
        }
    }

    fun fetchOpenTodos(): List<WidgetTodoItem> {
        val owner = pinnedServer ?: store.getActiveServer()
        if (owner.accessToken.isBlank() || owner != store.getActiveServer()) return emptyList()
        return try {
            val req = authReqBuilder("/api/v1/todos?completed=false", owner).get().build()
            http.newCall(req).execute().use { resp ->
                val txt = resp.body?.string().orEmpty()
                if (resp.code in 400..499) return emptyList()
                if (!resp.isSuccessful) return loadCachedTodos(owner)
                if (store.getActiveServer() != owner) return emptyList()
                store.saveOfflineSnapshot("todos_open", txt, owner)
                parseTodos(txt)
            }
        } catch (_: Exception) {
            loadCachedTodos(owner)
        }
    }

    private fun loadCachedTodos(owner: ServerProfile): List<WidgetTodoItem> {
        val raw = store.readOfflineSnapshot("todos_open", owner)
        return if (raw.isNotBlank() && store.getActiveServer() == owner) parseTodos(raw) else emptyList()
    }

    private fun parseTodos(raw: String): List<WidgetTodoItem> {
        return try {
            val arr = JSONArray(raw)
            (0 until arr.length()).mapNotNull { i ->
                val o = arr.optJSONObject(i) ?: return@mapNotNull null
                WidgetTodoItem(
                    id = o.optString("id"),
                    itemId = o.optString("item_id", ""),
                    title = o.optString("title", ""),
                    dueHint = o.optString("due_hint", ""),
                    isCompleted = o.optBoolean("is_completed", false),
                )
            }
        } catch (_: Exception) {
            emptyList()
        }
    }

    fun toggleTodo(todoId: String, completed: Boolean): Boolean {
        return try {
            val body = JSONObject().put("is_completed", completed).toString().toRequestBody(jsonMedia)
            val req = authReqBuilder("/api/v1/todos/$todoId").patch(body).build()
            http.newCall(req).execute().use { it.isSuccessful }
        } catch (_: Exception) {
            false
        }
    }

    fun updatePlatformCookie(platform: String, cookieValue: String): Pair<Boolean, String> {
        val key = when (platform.lowercase()) {
            "bilibili" -> "bilibili_sessdata"
            "heybox" -> "heybox_cookie"
            "douyin" -> "douyin_cookie"
            "xiaohongshu" -> "xiaohongshu_cookie"
            "zhihu" -> "zhihu_cookie"
            else -> return false to "不支持的平台: $platform"
        }
        return try {
            val body = JSONObject().put(key, cookieValue.trim()).toString().toRequestBody(jsonMedia)
            val req = authReqBuilder("/api/v1/settings/cookies").put(body).build()
            http.newCall(req).execute().use { resp ->
                if (resp.isSuccessful) true to "Cookie 已加密同步到云端！"
                else false to parseError(resp.body?.string().orEmpty(), "同步失败 (${resp.code})")
            }
        } catch (e: Exception) {
            false to "同步失败：${e.message}"
        }
    }

    fun testPlatformCookie(platform: String): Pair<Boolean, String> {
        val target = when (platform.lowercase()) {
            "bilibili" -> "cookie_bilibili"
            "heybox" -> "cookie_heybox"
            "douyin" -> "cookie_douyin"
            "xiaohongshu" -> "cookie_xiaohongshu"
            "zhihu" -> "cookie_zhihu"
            else -> return false to "不支持的检测目标: $platform"
        }
        return try {
            val body = JSONObject().put("target", target).toString().toRequestBody(jsonMedia)
            val req = authReqBuilder("/api/v1/settings/test").post(body).build()
            http.newCall(req).execute().use { resp ->
                val txt = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    return false to parseError(txt, "登录态验活失败 (${resp.code})")
                }
                val j = JSONObject(txt)
                cookieProbeResult(
                    ok = j.optBoolean("ok", false),
                    status = j.optString("status", ""),
                    message = if (j.isNull("message")) "" else j.optString("message", ""),
                )
            }
        } catch (e: Exception) {
            false to "验活请求异常：${e.message}"
        }
    }

    fun checkOtaVersion(currentVersionCode: Int): OtaReleaseInfo? {
        return try {
            val profile = store.getActiveServer()
            val req = authReqBuilder("/api/v1/app/version?current_version_code=$currentVersionCode", profile)
                .get().build()
            http.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return null
                val j = JSONObject(resp.body?.string().orEmpty())
                OtaReleaseInfo(
                    hasRelease = j.optBoolean("has_release", false),
                    hasUpdate = j.optBoolean("has_update", false),
                    versionCode = j.optInt("version_code", 0),
                    versionName = j.optString("version_name", ""),
                    downloadUrl = j.optString("download_url", "/api/v1/app/apk/latest"),
                    changelog = j.optString("changelog", ""),
                    forceUpdate = j.optBoolean("force_update", false),
                    sizeBytes = j.optLong("size_bytes", 0L),
                    sha256 = j.optString("sha256", ""),
                    serverId = profile.id,
                )
            }
        } catch (_: Exception) {
            null
        }
    }

    fun downloadOtaApk(context: Context, release: OtaReleaseInfo, destFile: File): Boolean {
        if (!ServerTrust.validUpdate(BuildConfig.VERSION_CODE, release.versionCode, release.sizeBytes, release.sha256)) {
            return false
        }
        val profile = store.getActiveServer()
        if (release.serverId != profile.id) return false
        val parent = destFile.parentFile ?: return false
        parent.mkdirs()
        val tmp = runCatching { File.createTempFile("ota-", ".apk", parent) }.getOrNull() ?: return false
        return try {
            val url = ServerTrust.apkUrl(profile.baseUrl, release.downloadUrl)
            val req = authReqBuilder(url.toString(), profile).get().build()
            val digest = MessageDigest.getInstance("SHA-256")
            http.newCall(req).execute().use { resp ->
                if (resp.code != 200) return false
                val body = resp.body ?: return false
                if (body.contentLength() != -1L && body.contentLength() != release.sizeBytes) return false
                var received = 0L
                body.byteStream().use { input ->
                    FileOutputStream(tmp).use { output ->
                        val chunk = ByteArray(64 * 1024)
                        while (true) {
                            val n = input.read(chunk)
                            if (n < 0) break
                            received += n
                            if (received > release.sizeBytes) return false
                            digest.update(chunk, 0, n)
                            output.write(chunk, 0, n)
                        }
                    }
                }
                if (received != release.sizeBytes) return false
            }
            if (!ServerTrust.digestHex(digest.digest()).equals(release.sha256, ignoreCase = true)) return false
            if (profile != store.getActiveServer() || !UpdateVerifier.verify(context, tmp, release)) return false
            tmp.renameTo(destFile)
        } catch (_: Exception) {
            false
        } finally {
            tmp.delete()
        }
    }

    fun pollEvents(sinceIso: String?): Pair<String, List<PollEvent>>? {
        return try {
            val qs = if (!sinceIso.isNullOrBlank()) "?since=${java.net.URLEncoder.encode(sinceIso, "UTF-8")}" else ""
            val req = authReqBuilder("/api/v1/events/poll$qs").get().build()
            http.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return null
                val j = JSONObject(resp.body?.string().orEmpty())
                val serverTime = j.optString("server_time", "")
                val arr = j.optJSONArray("events") ?: JSONArray()
                val events = (0 until arr.length()).mapNotNull { i ->
                    val o = arr.optJSONObject(i) ?: return@mapNotNull null
                    PollEvent(
                        kind = o.optString("kind"),
                        id = o.optString("id"),
                        title = o.optString("title"),
                        subtitle = o.optString("subtitle"),
                        timestamp = o.optString("timestamp"),
                    )
                }
                serverTime to events
            }
        } catch (_: Exception) {
            null
        }
    }

    fun downloadFileToDownloads(context: Context, url: String, rawFilename: String, tokenOverride: String): Pair<Boolean, String> {
        val safeName = rawFilename.replace(Regex("[\\\\/:*?\"<>|]"), "_").trim().ifEmpty { "echobox_file.bin" }
        return try {
            val active = pinnedServer ?: store.getActiveServer()
            if (active != store.getActiveServer() || active.accessToken.isBlank() ||
                (tokenOverride.isNotBlank() && tokenOverride.trim() != active.accessToken)) {
                return false to "账户已切换，请重试"
            }
            val effectiveToken = active.accessToken
            val reqBuilder = Request.Builder().url(ServerTrust.apiUrl(active.baseUrl, url)).get()
            if (effectiveToken.isNotBlank()) {
                reqBuilder.header("Authorization", "Bearer $effectiveToken")
            }
            http.newCall(reqBuilder.build()).execute().use { resp ->
                if (active != store.getActiveServer()) return false to "账户已切换，下载已取消"
                if (!resp.isSuccessful) return false to "下载失败 (HTTP ${resp.code})"
                val body = resp.body ?: return false to "响应内容为空"
                val mime = resp.header("Content-Type")?.substringBefore(";")?.trim().orEmpty()
                    .ifEmpty { guessMime(safeName) }

                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    val values = ContentValues().apply {
                        put(MediaStore.Downloads.DISPLAY_NAME, safeName)
                        put(MediaStore.Downloads.MIME_TYPE, mime)
                        put(MediaStore.Downloads.RELATIVE_PATH, "${Environment.DIRECTORY_DOWNLOADS}/EchoBox")
                        put(MediaStore.Downloads.IS_PENDING, 1)
                    }
                    val resolver = context.contentResolver
                    val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                        ?: return false to "无法创建下载文件"
                    resolver.openOutputStream(uri)?.use { out ->
                        body.byteStream().use { inp -> inp.copyTo(out) }
                    } ?: return false to "无法写入下载文件"
                    values.clear()
                    values.put(MediaStore.Downloads.IS_PENDING, 0)
                    resolver.update(uri, values, null, null)
                } else {
                    @Suppress("DEPRECATION")
                    val dir = File(
                        Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS),
                        "EchoBox",
                    ).apply { mkdirs() }
                    val outFile = File(dir, safeName)
                    body.byteStream().use { inp ->
                        FileOutputStream(outFile).use { out -> inp.copyTo(out) }
                    }
                }
                true to "已保存到 Download/EchoBox/$safeName"
            }
        } catch (e: Exception) {
            false to "下载异常：${e.message}"
        }
    }

    private fun guessMime(filename: String): String = when (filename.substringAfterLast('.', "").lowercase()) {
        "webp" -> "image/webp"
        "png" -> "image/png"
        "jpg", "jpeg" -> "image/jpeg"
        "pdf" -> "application/pdf"
        "zip" -> "application/zip"
        "apk" -> "application/vnd.android.package-archive"
        "m4a" -> "audio/mp4"
        "mp3" -> "audio/mpeg"
        "md", "txt" -> "text/plain"
        else -> "application/octet-stream"
    }

    private fun parseError(raw: String, fallback: String): String {
        return try {
            val j = JSONObject(raw)
            j.optString("detail", fallback).ifBlank { fallback }
        } catch (_: Exception) {
            fallback
        }
    }
}
