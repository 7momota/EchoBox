package com.echobox.app.worker

import android.content.Context
import androidx.core.app.NotificationCompat
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.ForegroundInfo
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.OutOfQuotaPolicy
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.echobox.app.R
import com.echobox.app.data.ServerConfigStore
import com.echobox.app.data.ShareUploadCoordinator
import com.echobox.app.util.NotificationHelper
import java.util.concurrent.TimeUnit

class OfflineSyncWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun getForegroundInfo(): ForegroundInfo {
        NotificationHelper.ensureChannels(applicationContext)
        val notification = NotificationCompat.Builder(applicationContext, NotificationHelper.CH_SYNC)
            .setSmallIcon(R.drawable.ic_tile_echobox)
            .setContentTitle("EchoBox 正在同步收藏")
            .setContentText("正在将暂存的内容极速同步到你的服务器…")
            .setOngoing(true)
            .setSilent(true)
            .build()
        return ForegroundInfo(FOREGROUND_NOTIFICATION_ID, notification)
    }

    override suspend fun doWork(): Result {
        val store = ServerConfigStore.getInstance(applicationContext)
        if (!store.storageAvailable) return Result.retry()
        val outcome = ShareUploadCoordinator.drainAll(applicationContext, notifyOnSuccess = true)
        ShareUploadCoordinator.pruneOrphanedStagedFiles(applicationContext)
        return if (outcome.retryNeeded) Result.retry() else Result.success()
    }

    companion object {
        private const val UNIQUE_WORK_NAME = "echobox_offline_sync"
        private const val FOREGROUND_NOTIFICATION_ID = 3099

        fun scheduleIfNeeded(context: Context) {
            val appContext = context.applicationContext
            val store = ServerConfigStore.getInstance(appContext)
            if (!store.storageAvailable) return
            store.pinExistingQueue()
            if (store.getOfflineQueue().none { !it.pausedAuth }) return
            scheduleNow(appContext, replace = false)
        }

        fun scheduleNow(context: Context, replace: Boolean = true) {
            val appContext = context.applicationContext
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()
            val req = OneTimeWorkRequestBuilder<OfflineSyncWorker>()
                .setConstraints(constraints)
                .setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 15, TimeUnit.SECONDS)
                .build()
            WorkManager.getInstance(appContext).enqueueUniqueWork(
                UNIQUE_WORK_NAME,
                if (replace) ExistingWorkPolicy.REPLACE else ExistingWorkPolicy.KEEP,
                req,
            )
        }
    }
}
