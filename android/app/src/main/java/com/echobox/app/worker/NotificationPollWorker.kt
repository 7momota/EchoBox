package com.echobox.app.worker

import android.content.Context
import androidx.work.CoroutineWorker
import androidx.work.WorkerParameters
import com.echobox.app.data.EchoBoxApiClient
import com.echobox.app.data.ServerConfigStore
import com.echobox.app.util.NotificationHelper
import com.echobox.app.widget.EchoBoxWidgetProvider

class NotificationPollWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val store = ServerConfigStore.getInstance(applicationContext)
        val active = store.getActiveServer()
        if (active.accessToken.isBlank()) return Result.success()

        val api = EchoBoxApiClient(store, active)
        val polled = api.pollEvents(store.lastPollIso) ?: return Result.success()
        if (store.getActiveServer() != active) return Result.success()
        val (serverTime, events) = polled

        for (ev in events) {
            val dedupeKey = "${active.id}:${ev.kind}:${ev.id}:${ev.timestamp}"
            if (store.isEventNotified(dedupeKey)) continue
            store.markEventNotified(dedupeKey)

            when (ev.kind) {
                "reminder_due" -> NotificationHelper.notifyItem(
                    context = applicationContext,
                    channelId = NotificationHelper.CH_REMINDERS,
                    notificationId = ("rem_" + ev.id).hashCode(),
                    title = "⏰ 稍后提醒：${ev.title}",
                    text = ev.subtitle.ifBlank { "点击回看这条收藏" },
                    itemId = ev.id,
                )
                "item_completed" -> NotificationHelper.notifyItem(
                    context = applicationContext,
                    channelId = NotificationHelper.CH_SYNC,
                    notificationId = ("done_" + ev.id).hashCode(),
                    title = "✅ AI 总结完成：${ev.title}",
                    text = ev.subtitle.ifBlank { "点击查看结构化笔记" },
                    itemId = ev.id,
                )
                "digest_ready" -> NotificationHelper.notifyItem(
                    context = applicationContext,
                    channelId = NotificationHelper.CH_DIGESTS,
                    notificationId = ("dig_" + ev.id).hashCode(),
                    title = "📰 ${ev.title}",
                    text = ev.subtitle.ifBlank { "新日报/周报已送达，点击速览" },
                    tab = "digest",
                )
            }
        }

        if (serverTime.isNotBlank()) {
            store.lastPollIso = serverTime
        }

        // Keep desktop widget todos fresh in background
        api.fetchOpenTodos()
        EchoBoxWidgetProvider.requestRefresh(applicationContext)
        return Result.success()
    }
}
