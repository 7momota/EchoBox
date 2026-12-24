package com.echobox.app

import android.app.Application
import com.echobox.app.data.ServerConfigStore
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import com.echobox.app.util.NotificationHelper
import com.echobox.app.worker.NotificationPollWorker
import com.echobox.app.worker.OfflineSyncWorker
import java.util.concurrent.TimeUnit

class EchoBoxApp : Application() {
    val appScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    override fun onCreate() {
        super.onCreate()
        NotificationHelper.ensureChannels(this)
        appScope.launch {
            val store = ServerConfigStore.getInstance(this@EchoBoxApp)
            if (store.storageAvailable) {
                store.getActiveServer()
                store.biometricLockEnabled
                store.pinLegacyCache()
            }
            runCatching { scheduleBackgroundWorkers() }
        }
    }

    private fun scheduleBackgroundWorkers() {
        val wm = WorkManager.getInstance(this)
        val pollConstraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()
        val pollWork = PeriodicWorkRequestBuilder<NotificationPollWorker>(15, TimeUnit.MINUTES)
            .setConstraints(pollConstraints)
            .build()
        wm.enqueueUniquePeriodicWork(
            "echobox_notification_poll",
            ExistingPeriodicWorkPolicy.KEEP,
            pollWork,
        )
        OfflineSyncWorker.scheduleIfNeeded(this)
    }
}
