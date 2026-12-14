package com.echobox.app

import android.content.res.ColorStateList
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import org.json.JSONArray
import org.json.JSONObject

/** This view has no JavaScript, network access or HTML parsing. Data is decrypted off the UI thread. */
internal class OfflinePanel(
    private val root: FrameLayout,
    private val retry: () -> Unit,
    private val read: () -> Unit,
    private val settings: () -> Unit,
) {
    data class Entry(val title: String, val summary: String, val quality: String)
    data class Content(val entries: List<Entry>, val todos: List<String>)

    companion object {
        fun parse(feed: String, tasks: String): Content {
            val items = runCatching {
                if (feed.trimStart().startsWith("[")) JSONArray(feed)
                else JSONObject(feed).optJSONArray("items")
            }.getOrNull() ?: JSONArray()
            val todos = runCatching { JSONArray(tasks) }.getOrNull() ?: JSONArray()
            val cards = (0 until minOf(items.length(), 50)).mapNotNull { i ->
                val item = items.optJSONObject(i) ?: return@mapNotNull null
                val title = item.optString("parsed_title").takeUnless { it == "null" || it.isBlank() }
                    ?: item.optString("title").ifBlank { "未命名收藏" }
                val summary = item.optString("summary_tldr").takeUnless { it == "null" }.orEmpty()
                Entry(title.take(160), summary.trim().take(1600), item.optString("quality_level"))
            }
            return Content(cards, (0 until minOf(todos.length(), 20)).mapNotNull { i ->
                val t = todos.optJSONObject(i) ?: return@mapNotNull null
                if (t.optBoolean("is_completed")) return@mapNotNull null
                t.optString("title").take(240).takeIf { it.isNotBlank() && it != "null" }
            })
        }
    }

    private val ctx = root.context
    private val dark = (ctx.resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) ==
        Configuration.UI_MODE_NIGHT_YES
    private fun tone(light: String, night: String) = Color.parseColor(if (dark) night else light)
    private val bg = tone("#FFFFFF", "#131314")
    private val surface = tone("#F1F5FC", "#20232B")
    private val ink = tone("#162138", "#E8ECF7")
    private val muted = tone("#53647D", "#BBC6DC")
    private val accent = tone("#214DC0", "#ABC5FF")
    private val blue = tone("#E4EEFF", "#23395A")
    private val lilac = tone("#F4EBFF", "#362C50")
    private val wide = ViewGroup.LayoutParams.MATCH_PARENT
    private val wrap = ViewGroup.LayoutParams.WRAP_CONTENT
    private fun dp(n: Int) = (n * ctx.resources.displayMetrics.density + .5f).toInt()
    private fun rounded(vararg colors: Int) = GradientDrawable(
        GradientDrawable.Orientation.TL_BR, if (colors.size == 1) intArrayOf(colors[0], colors[0]) else colors
    ).apply { cornerRadius = dp(20).toFloat() }

    private fun LinearLayout.line(value: String, sp: Float, color: Int = ink, bold: Boolean = false, gap: Int = 0) =
        TextView(ctx).also { v ->
            v.text = value
            v.textSize = sp
            v.setTextColor(color)
            if (bold) v.setTypeface(Typeface.DEFAULT, Typeface.BOLD)
            v.setLineSpacing(dp(3).toFloat(), 1f)
            addView(v, LinearLayout.LayoutParams(wide, wrap).apply { topMargin = dp(gap) })
        }

    private fun LinearLayout.action(value: String, primary: Boolean = false, gap: Int = 10, click: () -> Unit) =
        Button(ctx).also { v ->
            v.text = value
            v.textSize = 15f
            v.isAllCaps = false
            v.stateListAnimator = null
            v.elevation = 0f
            v.minimumHeight = dp(48)
            v.setTextColor(if (primary) Color.WHITE else accent)
            v.backgroundTintList = null
            val shape = if (primary) rounded(Color.parseColor("#155CE0"), Color.parseColor("#5946CD")) else rounded(blue)
            v.background = RippleDrawable(ColorStateList.valueOf(0x225E81FF), shape, null)
            v.setPadding(dp(12), dp(9), dp(12), dp(9))
            v.setOnClickListener { click() }
            addView(v, LinearLayout.LayoutParams(wide, wrap).apply { topMargin = dp(gap) })
        }

    private fun LinearLayout.panel(featured: Boolean = false) = LinearLayout(ctx).also { v ->
        v.orientation = LinearLayout.VERTICAL
        v.setPadding(dp(18), dp(16), dp(18), dp(16))
        v.background = if (featured) rounded(blue, lilac) else rounded(surface)
        addView(v, LinearLayout.LayoutParams(wide, wrap).apply { topMargin = dp(12) })
    }

    private fun page(center: Boolean): LinearLayout {
        root.removeAllViews()
        root.setBackgroundColor(bg)
        val scroll = ScrollView(ctx).apply { isFillViewport = true }
        val column = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            gravity = if (center) Gravity.CENTER_VERTICAL else Gravity.TOP
            setPadding(dp(18), dp(20), dp(18), dp(28))
        }
        scroll.addView(column, FrameLayout.LayoutParams(wide, wrap))
        root.addView(scroll, FrameLayout.LayoutParams(wide, wide))
        root.visibility = View.VISIBLE
        return column
    }

    fun setup() {
        with(page(center = true)) {
            panel(featured = true).apply {
                line("✦   EchoBox     /     自托管首次配置", 14f, accent, true)
                line("连接你的 EchoBox 服务器", 23f, bold = true, gap = 14)
                line("开源版不绑定任何默认服务器。请先配置你自己的 HTTPS 地址与 ACCESS_TOKEN，凭据仅加密保存在本机。", 15f, muted, gap = 8)
            }
            action("配置自托管服务器", true, gap = 24, click = settings)
            action("重新连接", click = retry)
            action("离线阅读", click = read)
        }
    }

    fun connection() {
        with(page(center = true)) {
            panel(featured = true).apply {
                line("✦   EchoBox     /     离线", 14f, accent, true)
                line("暂时连不上服务器", 23f, bold = true, gap = 14)
                line("可以先读本机保存的收藏，或用标题做一次回忆练习。", 15f, muted, gap = 8)
            }
            action("重新连接", true, gap = 24, click = retry)
            action("离线阅读", click = read)
            action("服务器设置", click = settings)
        }
    }

    fun content(data: Content, recall: Boolean = false) {
        with(page(center = false)) {
            line("✦   EchoBox     /     仅本机可见", 14f, accent, true)
            line(if (recall) "先回想，再核对" else "离线阅读", 26f, bold = true, gap = 12)
            line("${data.entries.size} 条收藏  ·  ${data.todos.size} 条待办  ·  最近一次缓存", 13f, muted, gap = 4)
            if (data.entries.isNotEmpty()) {
                action(if (recall) "返回摘要列表" else "用标题练习回忆", true) { content(data, !recall) }
            }
            action("重新连接", click = retry)
            if (!recall && data.todos.isNotEmpty()) {
                panel(featured = true).apply {
                    line("待办", 17f, accent, true)
                    data.todos.forEach { line("•  $it", 15f, gap = 7) }
                }
            }
            if (data.entries.isEmpty()) {
                panel().line("还没有可见的收藏缓存。联网登录并打开收件箱后，最近的摘要会加密保存在这台设备上。", 15f, muted)
            }
            data.entries.forEachIndexed { i, item ->
                panel().apply {
                    val note = when (item.quality) {
                        "low", "caution" -> "   ·   需要核实"
                        else -> ""
                    }
                    line("${i + 1} / ${data.entries.size}$note", 13f, accent, true)
                    line(item.title, 17f, bold = true, gap = 5)
                    val body = line(item.summary.ifBlank { "暂无摘要，需要联网打开原文。" }, 15f, muted, gap = 9)
                    if (recall && item.summary.isNotBlank()) {
                        body.visibility = View.GONE
                        val hint = line("你会怎样向朋友解释其中一个观点？", 14f, muted, gap = 8)
                        val reveal = action("核对摘要") {}
                        reveal.setOnClickListener {
                            val hidden = body.visibility == View.GONE
                            body.visibility = if (hidden) View.VISIBLE else View.GONE
                            hint.visibility = if (hidden) View.GONE else View.VISIBLE
                            reveal.text = if (hidden) "收起摘要" else "核对摘要"
                        }
                    }
                }
            }
        }
    }

    fun clear() {
        root.visibility = View.GONE
        root.removeAllViews()
    }
}
