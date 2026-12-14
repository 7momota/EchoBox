package com.echobox.app.worker

import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.echobox.app.data.EchoBoxApiClient
import com.echobox.app.data.ServerConfigStore
import com.echobox.app.util.NotificationHelper
import java.io.File

class OfflineSyncWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val store = ServerConfigStore(applicationContext)
        if (!store.storageAvailable) return Result.retry()
        store.pinExistingQueue()
        val queue = store.getOfflineQueue()
        if (queue.isEmpty()) return Result.success()

        val servers = store.getServers().associateBy { it.id }
        var syncedCount = 0
        var retryNeeded = false

        for (entry in queue) {
            // Keep pending uploads assigned to their original server even after a profile change.
            val server = servers[entry.serverId] ?: continue
            if (server.accessToken.isBlank()) continue
            val api = EchoBoxApiClient(store, server)
            if (entry.kind in setOf("media", "voice") &&
                File(entry.localFilePath).canonicalFile.parentFile != store.offlineQueueDir.canonicalFile) continue
            val res = when (entry.kind) {
                "voice" -> {
                    val f = File(entry.localFilePath)
                    if (f.isFile) {
                        api.ingestVoiceFile(
                            file = f,
                            durationSec = entry.durationSec.coerceAtLeast(1.0),
                            userNote = entry.userNote,
                            collectionId = entry.collectionId,
                            connector = "android_offline",
                        )
                    } else {
                        store.removeOfflineEntry(entry.id)
                        continue
                    }
                }
                "media" -> {
                    val f = File(entry.localFilePath)
                    if (f.isFile) {
                        api.ingestMediaFile(
                            file = f,
                            filename = entry.filename.ifBlank { f.name },
                            mimeType = entry.mimeType,
                            userNote = entry.userNote,
                            collectionId = entry.collectionId,
                            connector = "android_offline",
                        )
                    } else {
                        store.removeOfflineEntry(entry.id)
                        continue
                    }
                }
                else -> api.ingestTextOrUrl(
                    rawText = entry.rawText,
                    userNote = entry.userNote,
                    collectionId = entry.collectionId,
                    connector = "android_offline",
                )
            }

            if (res.ok) {
                store.removeOfflineEntry(entry.id)
                syncedCount++
            } else {
                retryNeeded = true
            }
        }

        if (syncedCount > 0) {
            NotificationHelper.notifyItem(
                context = applicationContext,
                channelId = NotificationHelper.CH_SYNC,
                notificationId = 3001,
                title = "EchoBox 离线续传完成",
                text = "已自动将 $syncedCount 条断网暂存的内容同步给云端 AI 解析。",
                tab = "feed",
            )
        }

        return if (retryNeeded) Result.retry() else Result.success()
    }

    companion object {
        fun scheduleIfNeeded(context: Context) {
            val store = ServerConfigStore(context)
            if (!store.storageAvailable) return
            store.pinExistingQueue()
            if (store.getOfflineQueue().isEmpty()) return
            scheduleNow(context)
        }

        fun scheduleNow(context: Context) {
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()
            val req = OneTimeWorkRequestBuilder<OfflineSyncWorker>()
                .setConstraints(constraints)
                .build()
            WorkManager.getInstance(context).enqueueUniqueWork(
                "echobox_offline_sync",
                // Never interrupt a request whose server may have already committed it.
                ExistingWorkPolicy.APPEND_OR_REPLACE,
                req,
            )
        }
    }
}
