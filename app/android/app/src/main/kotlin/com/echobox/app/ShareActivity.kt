package com.echobox.app

import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import com.google.android.material.bottomsheet.BottomSheetDialog
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/**
 * Lightweight native translucent bottom-sheet share receiver.
 * Launches in <100ms without cold-starting the Flutter Engine, reads shared server config
 * from FlutterSharedPreferences, and posts directly to /api/v1/ingest or /api/v1/ingest/media.
 */
class ShareActivity : AppCompatActivity() {

    private val httpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .writeTimeout(30, TimeUnit.SECONDS)
        .readTimeout(20, TimeUnit.SECONDS)
        .build()

    private var sharedText: String? = null
    private var sharedImageUri: Uri? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val prefs = getSharedPreferences("FlutterSharedPreferences", MODE_PRIVATE)
        val serverUrl = (prefs.getString("flutter.server_url", "") ?: "").trim().trimEnd('/')
        val accessToken = (prefs.getString("flutter.access_token", "") ?: "").trim()

        if (serverUrl.isEmpty() || accessToken.isEmpty()) {
            Toast.makeText(this, "请先打开 EchoBox 配置服务器地址与密钥", Toast.LENGTH_LONG).show()
            val openMain = Intent(this, MainActivity::class.java).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            startActivity(openMain)
            finish()
            return
        }

        if (intent?.action == Intent.ACTION_SEND) {
            val mime = intent.type ?: ""
            if (mime.startsWith("text/")) {
                sharedText = intent.getStringExtra(Intent.EXTRA_TEXT)?.trim()
            } else if (mime.startsWith("image/")) {
                sharedImageUri = getParcelableUri(intent)
                sharedText = intent.getStringExtra(Intent.EXTRA_TEXT)?.trim()
            }
        }

        if (sharedText.isNullOrEmpty() && sharedImageUri == null) {
            Toast.makeText(this, "未识别到可投递的链接、文字或图片", Toast.LENGTH_SHORT).show()
            finish()
            return
        }

        showShareSheet(serverUrl, accessToken)
    }

    @Suppress("DEPRECATION")
    private fun getParcelableUri(intent: Intent): Uri? {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableExtra(Intent.EXTRA_STREAM, Uri::class.java)
        } else {
            intent.getParcelableExtra(Intent.EXTRA_STREAM)
        }
    }

    private fun dp(value: Int): Int =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), resources.displayMetrics).toInt()

    private fun showShareSheet(serverUrl: String, accessToken: String) {
        val dialog = BottomSheetDialog(this)
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(18), dp(20), dp(22))
            background = GradientDrawable().apply {
                setColor(Color.WHITE)
                cornerRadii = floatArrayOf(
                    dp(20).toFloat(), dp(20).toFloat(),
                    dp(20).toFloat(), dp(20).toFloat(),
                    0f, 0f, 0f, 0f
                )
            }
        }

        val header = TextView(this).apply {
            text = if (sharedImageUri != null) "📷 投递截图到 EchoBox" else "⚡ 投递到 EchoBox AI 收件箱"
            textSize = 16f
            setTextColor(Color.parseColor("#111827"))
            setPadding(0, 0, 0, dp(10))
        }
        root.addView(header)

        // Content preview (Image thumbnail or text/link snippet)
        if (sharedImageUri != null) {
            val thumb = loadPreviewBitmap(sharedImageUri!!)
            if (thumb != null) {
                val imageView = ImageView(this).apply {
                    setImageBitmap(thumb)
                    scaleType = ImageView.ScaleType.CENTER_CROP
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        dp(150)
                    ).apply { bottomMargin = dp(12) }
                }
                root.addView(imageView)
            }
        } else if (!sharedText.isNullOrEmpty()) {
            val preview = TextView(this).apply {
                text = sharedText
                maxLines = 3
                ellipsize = TextUtils.TruncateAt.END
                textSize = 13f
                setTextColor(Color.parseColor("#4B5563"))
                setPadding(dp(12), dp(10), dp(12), dp(10))
                background = GradientDrawable().apply {
                    setColor(Color.parseColor("#F3F4F6"))
                    cornerRadius = dp(10).toFloat()
                }
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT
                ).apply { bottomMargin = dp(12) }
            }
            root.addView(preview)
        }

        val noteInput = EditText(this).apply {
            hint = "顺手补一句批注（可选，如：周末抄这个配装）"
            textSize = 14f
            maxLines = 2
            setTextColor(Color.parseColor("#111827"))
            setHintTextColor(Color.parseColor("#9CA3AF"))
            setPadding(dp(12), dp(10), dp(12), dp(10))
            background = GradientDrawable().apply {
                setColor(Color.parseColor("#F9FAFB"))
                setStroke(dp(1), Color.parseColor("#E5E7EB"))
                cornerRadius = dp(10).toFloat()
            }
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dp(14) }
        }
        root.addView(noteInput)

        val actionRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.END or Gravity.CENTER_VERTICAL
        }

        val progress = ProgressBar(this).apply {
            visibility = View.GONE
            layoutParams = LinearLayout.LayoutParams(dp(24), dp(24)).apply { marginEnd = dp(12) }
        }

        val cancelBtn = Button(this).apply {
            text = "取消"
            setTextColor(Color.parseColor("#6B7280"))
            setBackgroundColor(Color.TRANSPARENT)
            setOnClickListener {
                dialog.dismiss()
                finish()
            }
        }

        val sendBtn = Button(this).apply {
            text = "立即投递"
            setTextColor(Color.WHITE)
            background = GradientDrawable().apply {
                setColor(Color.parseColor("#2563EB"))
                cornerRadius = dp(10).toFloat()
            }
            setPadding(dp(20), dp(8), dp(20), dp(8))
        }

        sendBtn.setOnClickListener {
            sendBtn.isEnabled = false
            cancelBtn.isEnabled = false
            progress.visibility = View.VISIBLE
            val note = noteInput.text.toString().trim().ifEmpty { null }

            lifecycleScope.launch {
                val (ok, msg) = withContext(Dispatchers.IO) {
                    uploadPayload(serverUrl, accessToken, note)
                }
                Toast.makeText(this@ShareActivity, msg, Toast.LENGTH_SHORT).show()
                dialog.dismiss()
                finish()
            }
        }

        actionRow.addView(progress)
        actionRow.addView(cancelBtn)
        actionRow.addView(sendBtn)
        root.addView(actionRow)

        dialog.setContentView(root)
        dialog.setOnCancelListener { finish() }
        dialog.show()
    }

    private fun loadPreviewBitmap(uri: Uri): Bitmap? {
        return try {
            val opts = BitmapFactory.Options().apply { inSampleSize = 4 }
            contentResolver.openInputStream(uri)?.use { stream ->
                BitmapFactory.decodeStream(stream, null, opts)
            }
        } catch (_: Exception) {
            null
        }
    }

    private fun uploadPayload(serverUrl: String, accessToken: String, userNote: String?): Pair<Boolean, String> {
        return try {
            val request = if (sharedImageUri != null) {
                val bytes = contentResolver.openInputStream(sharedImageUri!!)?.use { it.readBytes() }
                    ?: return Pair(false, "无法读取图片内容")
                val multipart = MultipartBody.Builder()
                    .setType(MultipartBody.FORM)
                    .addFormDataPart(
                        "file",
                        "share_image.jpg",
                        bytes.toRequestBody("image/jpeg".toMediaType())
                    )
                    .addFormDataPart("connector", "android_share")
                    .apply {
                        if (!userNote.isNullOrEmpty()) {
                            addFormDataPart("user_note", userNote)
                        }
                    }
                    .build()
                Request.Builder()
                    .url("$serverUrl/api/v1/ingest/media")
                    .header("Authorization", "Bearer $accessToken")
                    .post(multipart)
                    .build()
            } else {
                val json = JSONObject().apply {
                    put("connector", "android_share")
                    put("raw_text", sharedText ?: "")
                    if (!userNote.isNullOrEmpty()) {
                        put("user_note", userNote)
                    }
                }
                Request.Builder()
                    .url("$serverUrl/api/v1/ingest")
                    .header("Authorization", "Bearer $accessToken")
                    .post(json.toString().toRequestBody("application/json; charset=utf-8".toMediaType()))
                    .build()
            }

            httpClient.newCall(request).execute().use { resp ->
                if (resp.isSuccessful) {
                    Pair(true, "✅ 已投递到 EchoBox，后台总结中")
                } else {
                    Pair(false, "投递失败 (HTTP ${resp.code})")
                }
            }
        } catch (e: Exception) {
            Pair(false, "网络异常：${e.message ?: "请检查服务器连接"}")
        }
    }
}
