package com.echobox.app.widget

import android.app.PendingIntent
import android.appwidget.AppWidgetManager
import android.appwidget.AppWidgetProvider
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.widget.RemoteViews
import com.echobox.app.MainActivity
import com.echobox.app.R
import com.echobox.app.data.EchoBoxApiClient
import com.echobox.app.data.ServerConfigStore
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch

class EchoBoxWidgetProvider : AppWidgetProvider() {

    override fun onUpdate(context: Context, appWidgetManager: AppWidgetManager, appWidgetIds: IntArray) {
        for (widgetId in appWidgetIds) {
            updateWidgetView(context, appWidgetManager, widgetId)
        }
        refreshTodosAsync(context)
    }

    override fun onReceive(context: Context, intent: Intent) {
        super.onReceive(context, intent)
        when (intent.action) {
            ACTION_REFRESH -> refreshTodosAsync(context)
            ACTION_TOGGLE_TODO -> {
                val todoId = intent.getStringExtra(EXTRA_TODO_ID).orEmpty()
                val itemId = intent.getStringExtra(EXTRA_ITEM_ID).orEmpty()
                val mode = intent.getStringExtra(EXTRA_CLICK_MODE).orEmpty()
                val store = ServerConfigStore.getInstance(context)
                val profile = store.getActiveServer()
                if (!store.storageAvailable || store.biometricLockEnabled || profile.accessToken.isBlank() ||
                    intent.getStringExtra(EXTRA_SERVER_ID) != profile.id) {
                    requestRefresh(context)
                    return
                }
                if (mode == "open") {
                    val launch = Intent(context, MainActivity::class.java).apply {
                        flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
                        if (itemId.isNotBlank()) putExtra(MainActivity.EXTRA_ITEM_ID, itemId)
                        else putExtra(MainActivity.EXTRA_TAB, "todos")
                    }
                    context.startActivity(launch)
                } else if (mode == "toggle" && todoId.matches(Regex("[a-zA-Z0-9_-]{1,128}"))) {
                    val pendingResult = goAsync()
                    CoroutineScope(Dispatchers.IO).launch {
                        try {
                            if (store.biometricLockEnabled || store.getActiveServer() != profile) return@launch
                            val api = EchoBoxApiClient(store, profile)
                            api.toggleTodo(todoId, true)
                            api.fetchOpenTodos()
                            notifyDataChanged(context)
                        } finally {
                            pendingResult.finish()
                        }
                    }
                }
            }
        }
    }

    private fun refreshTodosAsync(context: Context) {
        val pendingResult = goAsync()
        CoroutineScope(Dispatchers.IO).launch {
            try {
                notifyDataChanged(context)
            } finally {
                pendingResult.finish()
            }
        }
    }

    companion object {
        const val ACTION_REFRESH = "com.echobox.app.ACTION_WIDGET_REFRESH"
        const val ACTION_TOGGLE_TODO = "com.echobox.app.ACTION_WIDGET_TOGGLE_TODO"
        const val EXTRA_TODO_ID = "extra_todo_id"
        const val EXTRA_ITEM_ID = "extra_item_id"
        const val EXTRA_CLICK_MODE = "extra_click_mode"
        const val EXTRA_SERVER_ID = "extra_server_id"

        fun requestRefresh(context: Context) {
            val mgr = AppWidgetManager.getInstance(context)
            val ids = mgr.getAppWidgetIds(ComponentName(context, EchoBoxWidgetProvider::class.java))
            if (ids.isEmpty()) return
            for (id in ids) {
                updateWidgetView(context, mgr, id)
            }
            @Suppress("DEPRECATION")
            mgr.notifyAppWidgetViewDataChanged(ids, R.id.widgetTodoList)
        }

        fun notifyDataChanged(context: Context) {
            val mgr = AppWidgetManager.getInstance(context)
            val ids = mgr.getAppWidgetIds(ComponentName(context, EchoBoxWidgetProvider::class.java))
            if (ids.isEmpty()) return
            @Suppress("DEPRECATION")
            mgr.notifyAppWidgetViewDataChanged(ids, R.id.widgetTodoList)
        }

        private fun updateWidgetView(context: Context, mgr: AppWidgetManager, widgetId: Int) {
            val rv = RemoteViews(context.packageName, R.layout.appwidget_echobox)
            if (ServerConfigStore.getInstance(context).biometricLockEnabled) {
                rv.setTextViewText(R.id.widgetEmptyView, "已锁定，打开 EchoBox 查看待办")
            }

            // Header title opens Todos tab
            rv.setOnClickPendingIntent(R.id.widgetTitle, mainActivityPending(context, 101, "todos"))
            // Quick Ingest button
            rv.setOnClickPendingIntent(R.id.widgetBtnIngest, mainActivityPending(context, 102, "ingest"))
            // Quick Voice Memo button
            rv.setOnClickPendingIntent(R.id.widgetBtnVoice, mainActivityPending(context, 103, "voice"))
            // Refresh button
            val refreshIntent = Intent(context, EchoBoxWidgetProvider::class.java).apply { action = ACTION_REFRESH }
            val refreshPi = PendingIntent.getBroadcast(
                context,
                104,
                refreshIntent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            rv.setOnClickPendingIntent(R.id.widgetBtnRefresh, refreshPi)

            // Bind RemoteViewsService for scrollable interactive todo list
            val svcIntent = Intent(context, TodoWidgetService::class.java).apply {
                putExtra(AppWidgetManager.EXTRA_APPWIDGET_ID, widgetId)
                data = Uri.parse(toUri(Intent.URI_INTENT_SCHEME))
            }
            @Suppress("DEPRECATION")
            rv.setRemoteAdapter(R.id.widgetTodoList, svcIntent)
            rv.setEmptyView(R.id.widgetTodoList, R.id.widgetEmptyView)

            // Item click template (mutable required for fillInIntent)
            val tplIntent = Intent(context, EchoBoxWidgetProvider::class.java).apply {
                action = ACTION_TOGGLE_TODO
            }
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_MUTABLE
            val tplPi = PendingIntent.getBroadcast(context, 105, tplIntent, flags)
            rv.setPendingIntentTemplate(R.id.widgetTodoList, tplPi)

            mgr.updateAppWidget(widgetId, rv)
        }

        private fun mainActivityPending(context: Context, reqCode: Int, tab: String): PendingIntent {
            val i = Intent(context, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
                putExtra(MainActivity.EXTRA_TAB, tab)
            }
            return PendingIntent.getActivity(
                context,
                reqCode,
                i,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
        }
    }
}
