package com.echobox.app.data

import android.content.ContentValues
import android.content.Context
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.MultipartBody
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

data class IngestResult(
    val ok: Boolean,
    val itemId: String = "",
    val deduplicated: Boolean = false,
    val existingTitle: String = "",
    val noteAppended: Boolean = false,
    val error: String = "",
)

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

    fun ingestTextOrUrl(
        rawText: String,
        userNote: String = "",
        collectionId: String = "",
        connector: String = "android_share",
        appendOnDup: Boolean = false,
        forceDup: Boolean = false,
    ): IngestResult {
        return try {
            val bodyJson = JSONObject()
                .put("connector", connector)
                .put("raw_text", rawText)
                .put("force_duplicate", forceDup)
                .put("append_note_on_duplicate", appendOnDup)
            if (userNote.isNotBlank()) bodyJson.put("user_note", userNote)
            if (collectionId.isNotBlank()) bodyJson.put("collection_id", collectionId)

            val req = authReqBuilder("/api/v1/ingest")
                .post(bodyJson.toString().toRequestBody(jsonMedia))
                .build()
            http.newCall(req).execute().use { resp ->
                val txt = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    return IngestResult(false, error = parseError(txt, "上传失败 (${resp.code})"))
                }
                val j = JSONObject(txt)
                IngestResult(
                    ok = true,
                    itemId = j.optString("item_id", ""),
                    deduplicated = j.optBoolean("deduplicated", false),
                    existingTitle = j.optString("existing_title", ""),
                    noteAppended = j.optBoolean("note_appended", false),
                )
            }
        } catch (e: Exception) {
            IngestResult(false, error = e.message ?: "网络异常")
        }
    }

    fun ingestMediaFile(
        file: File,
        filename: String,
        mimeType: String,
        userNote: String = "",
        collectionId: String = "",
        connector: String = "android_share",
    ): IngestResult {
        return try {
            val mb = MultipartBody.Builder().setType(MultipartBody.FORM)
                .addFormDataPart("connector", connector)
                .addFormDataPart(
                    "file",
                    filename.ifBlank { file.name },
                    file.asRequestBody((mimeType.ifBlank { "application/octet-stream" }).toMediaTypeOrNull())
                )
            if (userNote.isNotBlank()) mb.addFormDataPart("user_note", userNote)
            if (collectionId.isNotBlank()) mb.addFormDataPart("collection_id", collectionId)

            val req = authReqBuilder("/api/v1/ingest/media").post(mb.build()).build()
            http.newCall(req).execute().use { resp ->
                val txt = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    return IngestResult(false, error = parseError(txt, "文件上传失败 (${resp.code})"))
                }
                val j = JSONObject(txt)
                IngestResult(ok = true, itemId = j.optString("item_id", ""))
            }
        } catch (e: Exception) {
            IngestResult(false, error = e.message ?: "网络异常")
        }
    }

    fun ingestVoiceFile(
        file: File,
        durationSec: Double,
        userNote: String = "",
        collectionId: String = "",
        connector: String = "android_voice",
    ): IngestResult {
        return try {
            val mb = MultipartBody.Builder().setType(MultipartBody.FORM)
                .addFormDataPart("connector", connector)
                .addFormDataPart("duration_sec", String.format("%.1f", durationSec))
                .addFormDataPart("file", file.name, file.asRequestBody("audio/mp4".toMediaTypeOrNull()))
            if (userNote.isNotBlank()) mb.addFormDataPart("user_note", userNote)
            if (collectionId.isNotBlank()) mb.addFormDataPart("collection_id", collectionId)

            val req = authReqBuilder("/api/v1/ingest/voice").post(mb.build()).build()
            http.newCall(req).execute().use { resp ->
                val txt = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    return IngestResult(false, error = parseError(txt, "语音上传失败 (${resp.code})"))
                }
                val j = JSONObject(txt)
                IngestResult(ok = true, itemId = j.optString("item_id", ""))
            }
        } catch (e: Exception) {
            IngestResult(false, error = e.message ?: "网络异常")
        }
    }

    fun fetchCollections(): List<CollectionItem> {
        val owner = pinnedServer ?: store.getActiveServer()
        if (owner.accessToken.isBlank() || owner != store.getActiveServer()) return emptyList()
        return try {
            val req = authReqBuilder("/api/v1/collections", owner).get().build()
            http.newCall(req).execute().use { resp ->
                val txt = resp.body?.string().orEmpty()
                if (resp.code in 400..499) return emptyList()
                if (!resp.isSuccessful) return loadCachedCollections(owner)
                if (store.getActiveServer() != owner) return emptyList()
                store.saveOfflineSnapshot("collections", txt, owner)
                parseCollections(txt)
            }
        } catch (_: Exception) {
            loadCachedCollections(owner)
        }
    }

    private fun loadCachedCollections(owner: ServerProfile): List<CollectionItem> {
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
                j.optBoolean("ok", false) to j.optString("message", "已同步")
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
