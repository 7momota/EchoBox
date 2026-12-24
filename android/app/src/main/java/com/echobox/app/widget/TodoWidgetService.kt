package com.echobox.app.widget

import android.content.Context
import android.content.Intent
import android.view.View
import android.widget.RemoteViews
import android.widget.RemoteViewsService
import com.echobox.app.R
import com.echobox.app.data.EchoBoxApiClient
import com.echobox.app.data.ServerConfigStore
import com.echobox.app.data.WidgetTodoItem

class TodoWidgetService : RemoteViewsService() {
    override fun onGetViewFactory(intent: Intent): RemoteViewsFactory = TodoRemoteViewsFactory(applicationContext)
}

private class TodoRemoteViewsFactory(private val context: Context) : RemoteViewsService.RemoteViewsFactory {

    private var items: List<WidgetTodoItem> = emptyList()
    private var owner = ""

    override fun onCreate() {}

    override fun onDataSetChanged() {
        val store = ServerConfigStore.getInstance(context)
        items = emptyList()
        owner = ""
        if (!store.storageAvailable || store.biometricLockEnabled) return
        val profile = store.getActiveServer()
        if (profile.accessToken.isBlank()) return
        val list = EchoBoxApiClient(store, profile).fetchOpenTodos().take(12)
        if (store.biometricLockEnabled || profile != store.getActiveServer()) return
        owner = profile.id
        items = list
    }

    override fun onDestroy() {
        items = emptyList()
    }

    override fun getCount(): Int = items.size

    override fun getViewAt(position: Int): RemoteViews {
        val rv = RemoteViews(context.packageName, R.layout.widget_todo_row)
        val todo = items.getOrNull(position) ?: return rv
        rv.setTextViewText(R.id.widgetTodoTitle, todo.title)
        if (todo.dueHint.isNotBlank()) {
            rv.setTextViewText(R.id.widgetTodoDue, "⏰ ${todo.dueHint}")
            rv.setViewVisibility(R.id.widgetTodoDue, View.VISIBLE)
        } else {
            rv.setViewVisibility(R.id.widgetTodoDue, View.GONE)
        }

        // Tapping checkbox completes the todo directly from the home screen!
        val checkFill = Intent().apply {
            putExtra(EchoBoxWidgetProvider.EXTRA_SERVER_ID, owner)
            putExtra(EchoBoxWidgetProvider.EXTRA_TODO_ID, todo.id)
            putExtra(EchoBoxWidgetProvider.EXTRA_ITEM_ID, todo.itemId)
            putExtra(EchoBoxWidgetProvider.EXTRA_CLICK_MODE, "toggle")
        }
        rv.setOnClickFillInIntent(R.id.widgetTodoCheck, checkFill)

        // Tapping title opens the linked item or Todos tab
        val openFill = Intent().apply {
            putExtra(EchoBoxWidgetProvider.EXTRA_SERVER_ID, owner)
            putExtra(EchoBoxWidgetProvider.EXTRA_TODO_ID, todo.id)
            putExtra(EchoBoxWidgetProvider.EXTRA_ITEM_ID, todo.itemId)
            putExtra(EchoBoxWidgetProvider.EXTRA_CLICK_MODE, "open")
        }
        rv.setOnClickFillInIntent(R.id.widgetTodoTitle, openFill)
        return rv
    }

    override fun getLoadingView(): RemoteViews? = null
    override fun getViewTypeCount(): Int = 1
    override fun getItemId(position: Int): Long = position.toLong()
    override fun hasStableIds(): Boolean = false
}
