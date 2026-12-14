package com.echobox.app

import android.content.Intent
import android.os.Bundle
import android.view.View
import android.widget.Button
import androidx.appcompat.app.AppCompatActivity

class QuickLaunchActivity : AppCompatActivity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_quick_launch)

        findViewById<View>(R.id.quickBackdrop).setOnClickListener { finish() }
        findViewById<Button>(R.id.btnQuickIngest).setOnClickListener { openMain("ingest") }
        findViewById<Button>(R.id.btnQuickVoice).setOnClickListener { openMain("voice") }
        findViewById<Button>(R.id.btnQuickKb).setOnClickListener { openMain("kb") }
        findViewById<Button>(R.id.btnQuickTodos).setOnClickListener { openMain("todos") }
    }

    private fun openMain(tab: String) {
        val intent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
            putExtra(MainActivity.EXTRA_TAB, tab)
        }
        startActivity(intent)
        finish()
    }
}
