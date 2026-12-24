package com.echobox.app.data

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.ImageDecoder
import android.graphics.Matrix
import android.media.ExifInterface
import android.net.Uri
import android.os.Build
import android.provider.OpenableColumns
import com.echobox.app.util.NotificationHelper
import com.echobox.app.widget.EchoBoxWidgetProvider
import com.echobox.app.worker.OfflineSyncWorker
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import java.io.File
import java.io.FileOutputStream
import java.util.Locale
import java.util.UUID

data class StagedFileResult(
    val file: File,
    val filename: String,
    val mimeType: String,
    val sizeBytes: Long,
)

data class DrainOutcome(
    val syncedCount: Int = 0,
    val retryNeeded: Boolean = false,
    val authPaused: Boolean = false,
    val permanentFailedCount: Int = 0,
)

/**
 * Application-scoped upload coordinator decoupled from ShareReceiveActivity lifecycle.
 * Guarantees idempotent external_msg_id uploads, bounded concurrency, batch text ingest,
 * smart client-side image compression, and conflict-free deduplication with OfflineSyncWorker.
 */
object ShareUploadCoordinator {

    const val MAX_UPLOAD_BYTES = 20L * 1024L * 1024L
    private const val COMPRESS_THRESHOLD_BYTES = 350L * 1024L
    private const val RECEIPT_CHECK_MIN_BYTES = 512L * 1024L
    private const val MAX_ATTEMPTS = 12
    private const val ORPHAN_MAX_AGE_MS = 24L * 60L * 60L * 1000L

    private val COMPRESSIBLE_MIMES = setOf(
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/webp",
        "image/heic",
        "image/heif",
    )
    private val COMPRESSIBLE_EXTS = setOf("jpg", "jpeg", "png", "webp", "heic", "heif")

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val uploadSemaphore = Semaphore(2)
    private val claimLock = Any()
    private val inFlightIds = HashSet<String>()

    fun externalMsgId(entry: OfflineQueueEntry): String = "android_share:${entry.id}"

    fun kick(context: Context) {
        val appContext = context.applicationContext
        scope.launch {
            val outcome = drainAll(appContext, notifyOnSuccess = false)
            if (outcome.retryNeeded) {
                OfflineSyncWorker.scheduleNow(appContext, replace = false)
            }
        }
    }

    suspend fun drainAll(context: Context, notifyOnSuccess: Boolean = false): DrainOutcome {
        val appContext = context.applicationContext
        val store = ServerConfigStore.getInstance(appContext)
        if (!store.storageAvailable) return DrainOutcome(retryNeeded = true)
        store.pinExistingQueue()

        var totalSynced = 0
        var anyRetryNeeded = false
        var anyAuthPaused = false
        var totalPermanentFailed = 0
        var lastPermanentError = ""
        val attemptedThisPass = HashSet<String>()

        while (true) {
            val servers = store.getServers().associateBy { it.id }
            val queue = store.getOfflineQueue()
            if (queue.isEmpty()) break

            val claimable = queue.filter { entry ->
                !entry.pausedAuth &&
                    entry.id !in attemptedThisPass &&
                    servers[entry.serverId]?.accessToken?.isNotBlank() == true
            }
            if (claimable.isEmpty()) break

            // 1) Drain text entries first in batches of up to 10 per server
            val claimedText = synchronized(claimLock) {
                claimable.filter { it.kind == "text" && it.id !in inFlightIds }.also { list ->
                    list.forEach {
                        inFlightIds.add(it.id)
                        attemptedThisPass.add(it.id)
                    }
                }
            }
            if (claimedText.isNotEmpty()) {
                val textOutcome = drainTextBatches(store, servers, claimedText)
                totalSynced += textOutcome.syncedCount
                anyRetryNeeded = anyRetryNeeded || textOutcome.retryNeeded
                anyAuthPaused = anyAuthPaused || textOutcome.authPaused
                totalPermanentFailed += textOutcome.permanentFailedCount
                if (textOutcome.lastPermanentError.isNotBlank()) {
                    lastPermanentError = textOutcome.lastPermanentError
                }
                continue
            }

            // 2) Then drain media/voice entries concurrently (bounded by Semaphore(2))
            val claimedMedia = synchronized(claimLock) {
                claimable.filter { it.kind != "text" && it.id !in inFlightIds }.also { list ->
                    list.forEach {
                        inFlightIds.add(it.id)
                        attemptedThisPass.add(it.id)
                    }
                }
            }
            if (claimedMedia.isEmpty()) break

            val mediaOutcome = drainMediaEntries(store, servers, claimedMedia)
            totalSynced += mediaOutcome.syncedCount
            anyRetryNeeded = anyRetryNeeded || mediaOutcome.retryNeeded
            anyAuthPaused = anyAuthPaused || mediaOutcome.authPaused
            totalPermanentFailed += mediaOutcome.permanentFailedCount
            if (mediaOutcome.lastPermanentError.isNotBlank()) {
                lastPermanentError = mediaOutcome.lastPermanentError
            }
        }

        if (totalSynced > 0) {
            runCatching { EchoBoxWidgetProvider.requestRefresh(appContext) }
            if (notifyOnSuccess) {
                NotificationHelper.notifyItem(
                    context = appContext,
                    channelId = NotificationHelper.CH_SYNC,
                    notificationId = 3001,
                    title = "EchoBox 离线续传完成",
                    text = "已自动将 $totalSynced 条暂存内容同步给云端 AI 解析。",
                    tab = "feed",
                )
            }
        }

        if (anyAuthPaused) {
            NotificationHelper.notifyItem(
                context = appContext,
                channelId = NotificationHelper.CH_SYNC,
                notificationId = 3002,
                title = "EchoBox 登录态已失效",
                text = "有待同步的收藏已暂停，请打开 EchoBox 重新登录或更新 ACCESS_TOKEN 后自动续传。",
                tab = "feed",
            )
        }

        if (totalPermanentFailed > 0) {
            val detail = lastPermanentError.ifBlank { "内容格式不支持或超过服务器限制" }
            NotificationHelper.notifyItem(
                context = appContext,
                channelId = NotificationHelper.CH_SYNC,
                notificationId = 3003,
                title = "EchoBox 有 $totalPermanentFailed 条收藏未能入库",
                text = detail,
                tab = "feed",
            )
        }

        return DrainOutcome(
            syncedCount = totalSynced,
            retryNeeded = anyRetryNeeded,
            authPaused = anyAuthPaused,
            permanentFailedCount = totalPermanentFailed,
        )
    }

    private data class BatchStats(
        val syncedCount: Int = 0,
        val retryNeeded: Boolean = false,
        val authPaused: Boolean = false,
        val permanentFailedCount: Int = 0,
        val lastPermanentError: String = "",
    )

    private suspend fun drainTextBatches(
        store: ServerConfigStore,
        servers: Map<String, ServerProfile>,
        entries: List<OfflineQueueEntry>,
    ): BatchStats {
        val chunks = entries.groupBy { it.serverId }
            .flatMap { (serverId, list) -> list.chunked(10).map { serverId to it } }

        val statsList = coroutineScope {
            chunks.map { (serverId, batch) ->
                async {
                    try {
                        uploadSemaphore.withPermit {
                            val server = servers[serverId]
                            if (server == null || server.accessToken.isBlank()) {
                                return@withPermit BatchStats()
                            }
                            val api = EchoBoxApiClient(store, server)
                            val results = api.ingestBatch(batch)
                            settleBatchResults(store, batch, results)
                        }
                    } catch (e: CancellationException) {
                        throw e
                    } catch (_: Exception) {
                        val updates = batch.associate { entry ->
                            entry.id to nextRetryState(entry, "网络或响应异常")
                        }
                        runCatching { store.settle(updates) }
                        BatchStats(retryNeeded = updates.values.any { it != null })
                    } finally {
                        synchronized(claimLock) {
                            batch.forEach { inFlightIds.remove(it.id) }
                        }
                    }
                }
            }.awaitAll()
        }

        return mergeStats(statsList)
    }

    private suspend fun drainMediaEntries(
        store: ServerConfigStore,
        servers: Map<String, ServerProfile>,
        entries: List<OfflineQueueEntry>,
    ): BatchStats {
        val queueRoot = runCatching { store.offlineQueueDir.canonicalFile }.getOrNull()

        val statsList = coroutineScope {
            entries.map { entry ->
                async {
                    try {
                        uploadSemaphore.withPermit {
                            val server = servers[entry.serverId]
                            if (server == null || server.accessToken.isBlank()) {
                                return@withPermit BatchStats()
                            }
                            val file = File(entry.localFilePath)
                            val canonicalParent = runCatching { file.canonicalFile.parentFile }.getOrNull()
                            if (queueRoot == null || canonicalParent != queueRoot || !file.isFile || file.length() <= 0L) {
                                runCatching { store.settle(mapOf(entry.id to null)) }
                                return@withPermit BatchStats(
                                    permanentFailedCount = 1,
                                    lastPermanentError = "本地暂存文件已失效：${entry.filename.ifBlank { "附件" }}",
                                )
                            }

                            val api = EchoBoxApiClient(store, server)
                            val msgId = externalMsgId(entry)

                            // Reconcile already-committed large media before re-uploading on retry
                            if (entry.attempts > 0 && file.length() > RECEIPT_CHECK_MIN_BYTES) {
                                if (api.checkReceipt(msgId)) {
                                    runCatching { store.settle(mapOf(entry.id to null)) }
                                    return@withPermit BatchStats(syncedCount = 1)
                                }
                            }

                            val res = when (entry.kind) {
                                "voice" -> api.ingestVoiceFile(
                                    file = file,
                                    durationSec = entry.durationSec.coerceAtLeast(1.0),
                                    userNote = entry.userNote,
                                    collectionId = entry.collectionId,
                                    externalMsgId = msgId,
                                    connector = "android_voice",
                                )
                                else -> api.ingestMediaFile(
                                    file = file,
                                    filename = entry.filename.ifBlank { file.name },
                                    mimeType = entry.mimeType,
                                    userNote = entry.userNote,
                                    collectionId = entry.collectionId,
                                    externalMsgId = msgId,
                                    connector = "android_share",
                                )
                            }
                            settleBatchResults(store, listOf(entry), listOf(res))
                        }
                    } catch (e: CancellationException) {
                        throw e
                    } catch (_: Exception) {
                        val updated = nextRetryState(entry, "网络或响应异常")
                        runCatching { store.settle(mapOf(entry.id to updated)) }
                        BatchStats(retryNeeded = updated != null)
                    } finally {
                        synchronized(claimLock) {
                            inFlightIds.remove(entry.id)
                        }
                    }
                }
            }.awaitAll()
        }

        return mergeStats(statsList)
    }

    private fun settleBatchResults(
        store: ServerConfigStore,
        entries: List<OfflineQueueEntry>,
        results: List<IngestResult>,
    ): BatchStats {
        val updates = LinkedHashMap<String, OfflineQueueEntry?>(entries.size)
        var synced = 0
        var retryNeeded = false
        var authPaused = false
        var permanentFailed = 0
        var lastPermanentError = ""

        for (i in entries.indices) {
            val entry = entries[i]
            val res = results.getOrNull(i) ?: IngestResult(false, error = "响应数量不匹配")
            when {
                res.ok -> {
                    updates[entry.id] = null
                    synced++
                }
                res.httpCode == 401 || res.httpCode == 403 -> {
                    updates[entry.id] = entry.copy(
                        pausedAuth = true,
                        lastError = res.error.ifBlank { "认证失败 (HTTP ${res.httpCode})" },
                    )
                    authPaused = true
                }
                res.httpCode in setOf(400, 413, 415, 422) || (!res.retryable && res.httpCode in 400..499) -> {
                    updates[entry.id] = null
                    permanentFailed++
                    val label = entry.filename.ifBlank { entry.rawText.take(28) }.ifBlank { "内容" }
                    lastPermanentError = "${label}：${res.error.ifBlank { "HTTP ${res.httpCode}" }}"
                }
                else -> {
                    val next = nextRetryState(entry, res.error.ifBlank { "网络异常" })
                    updates[entry.id] = next
                    if (next == null) {
                        permanentFailed++
                        val label = entry.filename.ifBlank { entry.rawText.take(28) }.ifBlank { "内容" }
                        lastPermanentError = "${label}：多次重试仍未成功"
                    } else {
                        retryNeeded = true
                    }
                }
            }
        }

        runCatching { store.settle(updates) }
        return BatchStats(
            syncedCount = synced,
            retryNeeded = retryNeeded,
            authPaused = authPaused,
            permanentFailedCount = permanentFailed,
            lastPermanentError = lastPermanentError,
        )
    }

    private fun nextRetryState(entry: OfflineQueueEntry, errorMsg: String): OfflineQueueEntry? {
        val nextAttempts = entry.attempts + 1
        return if (nextAttempts >= MAX_ATTEMPTS) null
        else entry.copy(attempts = nextAttempts, lastError = errorMsg)
    }

    private fun mergeStats(items: List<BatchStats>): BatchStats {
        var synced = 0
        var retry = false
        var paused = false
        var perm = 0
        var lastErr = ""
        for (s in items) {
            synced += s.syncedCount
            retry = retry || s.retryNeeded
            paused = paused || s.authPaused
            perm += s.permanentFailedCount
            if (s.lastPermanentError.isNotBlank()) lastErr = s.lastPermanentError
        }
        return BatchStats(synced, retry, paused, perm, lastErr)
    }

    /**
     * Stage a content:// URI into offlineQueueDir while read permission is active,
     * rejecting files > maxBytes upfront and compressing large non-GIF raster images
     * (keeping tall vertical screenshots sharp up to 4096px height for OCR).
     */
    fun stageAndCompressUri(
        context: Context,
        uri: Uri,
        filename: String,
        mimeType: String,
        maxBytes: Long = MAX_UPLOAD_BYTES,
    ): StagedFileResult? {
        if (uri.scheme != "content") return null
        val store = ServerConfigStore.getInstance(context)
        val resolver = context.contentResolver

        // Check declared size upfront to reject >20 MiB immediately without reading disk
        val declaredSize = runCatching {
            resolver.query(uri, arrayOf(OpenableColumns.SIZE), null, null, null)?.use { c ->
                if (c.moveToFirst() && !c.isNull(0)) c.getLong(0) else -1L
            }
        }.getOrNull() ?: -1L
        if (declaredSize > maxBytes) return null

        val queueDir = store.offlineQueueDir
        val rawFile = File(queueDir, "${UUID.randomUUID()}.upload")
        var copiedOk = false
        var rawSize = 0L
        try {
            val stream = resolver.openInputStream(uri) ?: return null
            stream.use { input ->
                FileOutputStream(rawFile).use { output ->
                    val buf = ByteArray(64 * 1024)
                    while (true) {
                        val n = input.read(buf)
                        if (n <= 0) break
                        rawSize += n
                        if (rawSize > maxBytes) return null
                        output.write(buf, 0, n)
                    }
                }
            }
            copiedOk = rawFile.isFile && rawSize > 0L
            if (!copiedOk) return null
        } catch (_: Exception) {
            return null
        } finally {
            if (!copiedOk) runCatching { rawFile.delete() }
        }

        val cleanName = filename.ifBlank { "share_${System.currentTimeMillis()}" }
        val cleanMime = mimeType.ifBlank { "application/octet-stream" }
        val lowerMime = cleanMime.lowercase(Locale.US)
        val ext = cleanName.substringAfterLast('.', "").lowercase(Locale.US)
        val isGif = lowerMime == "image/gif" || ext == "gif"
        val isCompressible = !isGif && (lowerMime in COMPRESSIBLE_MIMES || ext in COMPRESSIBLE_EXTS)

        if (!isCompressible || rawSize <= COMPRESS_THRESHOLD_BYTES) {
            return StagedFileResult(rawFile, cleanName, cleanMime, rawSize)
        }

        return compressStagedImage(queueDir, rawFile, cleanName, cleanMime, rawSize)
    }

    private fun compressStagedImage(
        queueDir: File,
        rawFile: File,
        filename: String,
        mimeType: String,
        rawSize: Long,
    ): StagedFileResult {
        val compressedFile = File(queueDir, "${UUID.randomUUID()}.upload")
        var decoded: Bitmap? = null
        try {
            decoded = decodeDownsampledBitmap(rawFile) ?: return StagedFileResult(rawFile, filename, mimeType, rawSize)
            val useWebp = Build.VERSION.SDK_INT >= Build.VERSION_CODES.R
            val outMime = if (useWebp) "image/webp" else "image/jpeg"
            val outExt = if (useWebp) "webp" else "jpg"

            val bitmapToSave = if (!useWebp && decoded.hasAlpha()) {
                val opaque = Bitmap.createBitmap(decoded.width, decoded.height, Bitmap.Config.ARGB_8888)
                val canvas = Canvas(opaque)
                canvas.drawColor(Color.WHITE)
                canvas.drawBitmap(decoded, 0f, 0f, null)
                decoded.recycle()
                decoded = opaque
                opaque
            } else {
                decoded
            }

            val ok = FileOutputStream(compressedFile).use { out ->
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    bitmapToSave.compress(Bitmap.CompressFormat.WEBP_LOSSY, 82, out)
                } else {
                    bitmapToSave.compress(Bitmap.CompressFormat.JPEG, 82, out)
                }
            }
            val newSize = if (ok && compressedFile.isFile) compressedFile.length() else 0L
            if (newSize in 1 until rawSize) {
                runCatching { rawFile.delete() }
                val base = filename.substringBeforeLast('.', filename).ifBlank { "image" }
                return StagedFileResult(compressedFile, "$base.$outExt", outMime, newSize)
            }
            runCatching { compressedFile.delete() }
            return StagedFileResult(rawFile, filename, mimeType, rawSize)
        } catch (_: Exception) {
            runCatching { compressedFile.delete() }
            return StagedFileResult(rawFile, filename, mimeType, rawSize)
        } finally {
            runCatching { decoded?.recycle() }
        }
    }

    private fun decodeDownsampledBitmap(file: File): Bitmap? {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            val source = ImageDecoder.createSource(file)
            ImageDecoder.decodeBitmap(source) { decoder, info, _ ->
                val srcW = info.size.width.coerceAtLeast(1)
                val srcH = info.size.height.coerceAtLeast(1)
                val (targetW, targetH) = computeTargetDimensions(srcW, srcH)
                if (targetW < srcW || targetH < srcH) {
                    decoder.setTargetSize(targetW, targetH)
                }
                decoder.allocator = ImageDecoder.ALLOCATOR_SOFTWARE
            }
        } else {
            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeFile(file.absolutePath, bounds)
            val rawW = bounds.outWidth
            val rawH = bounds.outHeight
            if (rawW <= 0 || rawH <= 0) return null

            val rotation = readExifRotationDegrees(file)
            val rotatedW = if (rotation == 90 || rotation == 270) rawH else rawW
            val rotatedH = if (rotation == 90 || rotation == 270) rawW else rawH
            val (targetW, targetH) = computeTargetDimensions(rotatedW, rotatedH)

            var sample = 1
            while ((rotatedW / (sample * 2)) >= targetW && (rotatedH / (sample * 2)) >= targetH) {
                sample *= 2
            }
            val opts = BitmapFactory.Options().apply { inSampleSize = sample }
            var bmp = BitmapFactory.decodeFile(file.absolutePath, opts) ?: return null
            if (rotation != 0) {
                val matrix = Matrix().apply { postRotate(rotation.toFloat()) }
                val rotated = Bitmap.createBitmap(bmp, 0, 0, bmp.width, bmp.height, matrix, true)
                if (rotated !== bmp) {
                    bmp.recycle()
                    bmp = rotated
                }
            }
            if (bmp.width > targetW || bmp.height > targetH) {
                val scaled = Bitmap.createScaledBitmap(bmp, targetW, targetH, true)
                if (scaled !== bmp) {
                    bmp.recycle()
                    bmp = scaled
                }
            }
            bmp
        }
    }

    private fun readExifRotationDegrees(file: File): Int = runCatching {
        when (ExifInterface(file.absolutePath).getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL)) {
            ExifInterface.ORIENTATION_ROTATE_90 -> 90
            ExifInterface.ORIENTATION_ROTATE_180 -> 180
            ExifInterface.ORIENTATION_ROTATE_270 -> 270
            else -> 0
        }
    }.getOrDefault(0)

    internal fun computeTargetDimensions(srcW: Int, srcH: Int): Pair<Int, Int> {
        if (srcW <= 0 || srcH <= 0) return srcW to srcH
        val isTallScreenshot = (srcH.toDouble() / srcW.toDouble()) > 2.5
        val maxW = 2048
        val maxH = if (isTallScreenshot) 4096 else 2048
        if (srcW <= maxW && srcH <= maxH) return srcW to srcH
        val scale = minOf(maxW.toDouble() / srcW.toDouble(), maxH.toDouble() / srcH.toDouble())
        return (srcW * scale).toInt().coerceAtLeast(1) to (srcH * scale).toInt().coerceAtLeast(1)
    }

    /**
     * Remove staged files inside offlineQueueDir older than 24h that are no longer
     * referenced by any entry in the persistent queue.
     */
    fun pruneOrphanedStagedFiles(context: Context) {
        val store = ServerConfigStore.getInstance(context.applicationContext)
        if (!store.storageAvailable) return
        val dir = store.offlineQueueDir
        val referenced = store.getOfflineQueue()
            .mapNotNull { entry ->
                entry.localFilePath.takeIf { it.isNotBlank() }?.let {
                    runCatching { File(it).canonicalPath }.getOrNull()
                }
            }
            .toHashSet()
        val cutoffMs = System.currentTimeMillis() - ORPHAN_MAX_AGE_MS
        dir.listFiles()?.forEach { file ->
            if (!file.isFile) return@forEach
            val path = runCatching { file.canonicalPath }.getOrNull() ?: return@forEach
            if (path !in referenced && file.lastModified() < cutoffMs) {
                runCatching { file.delete() }
            }
        }
    }
}
