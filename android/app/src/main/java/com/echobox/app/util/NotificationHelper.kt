package com.echobox.app.util

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.echobox.app.MainActivity
import com.echobox.app.R

object NotificationHelper {
    const val CH_REMINDERS = "echobox_reminders"
    const val CH_SYNC = "echobox_sync"
    const val CH_DIGESTS = "echobox_digests"

    fun ensureChannels(context: Context) {
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val channels = listOf(
            NotificationChannel(CH_REMINDERS, "稍后提醒与待办", NotificationManager.IMPORTANCE_HIGH),
            NotificationChannel(CH_SYNC, "解析完成与离线续传", NotificationManager.IMPORTANCE_DEFAULT),
            NotificationChannel(CH_DIGESTS, "日报与周报送达", NotificationManager.IMPORTANCE_DEFAULT),
        )
        nm.createNotificationChannels(channels)
    }

    fun notifyItem(
        context: Context,
        channelId: String,
        notificationId: Int,
        title: String,
        text: String,
        itemId: String? = null,
        tab: String? = null,
    ) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            return
        }
        val intent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
            if (!itemId.isNullOrBlank()) putExtra(MainActivity.EXTRA_ITEM_ID, itemId)
            if (!tab.isNullOrBlank()) putExtra(MainActivity.EXTRA_TAB, tab)
        }
        val pi = PendingIntent.getActivity(
            context,
            notificationId,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val locked = com.echobox.app.data.ServerConfigStore.getInstance(context).biometricLockEnabled
        val visibleText = if (locked) "解锁后查看详情" else text
        val notif = NotificationCompat.Builder(context, channelId)
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .setSmallIcon(R.drawable.ic_tile_echobox)
            .setContentTitle(if (locked) "EchoBox 有新动态" else title)
            .setContentText(visibleText)
            .setStyle(NotificationCompat.BigTextStyle().bigText(visibleText))
            .setAutoCancel(true)
            .setContentIntent(pi)
            .build()
        NotificationManagerCompat.from(context).notify(notificationId, notif)
    }
}
