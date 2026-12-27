package com.echobox.app.data

import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.AtomicFile
import java.io.DataInputStream
import java.io.File
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** Small read-only copies of the inbox and todos. Never used as a source of truth. */
internal object PrivateSnapshots {
    private const val KEY = "echobox_private_snapshots_1"
    private const val LIMIT = 8 * 1024 * 1024

    @Volatile private var cachedKey: SecretKey? = null

    private fun secret(): SecretKey = cachedKey ?: loadKey().also { cachedKey = it }

    private fun loadKey(): SecretKey {
        val keys = KeyStore.getInstance("AndroidKeyStore").also { it.load(null) }
        (keys.getKey(KEY, null) as? SecretKey)?.let { return it }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(KeyGenParameterSpec.Builder(KEY,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256).build())
        return generator.generateKey()
    }

    @Synchronized
    fun save(root: File, name: String, content: String): Boolean = runCatching {
        require(name.isNotEmpty() && content.length <= LIMIT)
        val data = content.toByteArray(Charsets.UTF_8)
        require(data.size <= LIMIT)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, secret())
        cipher.updateAAD(name.toByteArray(Charsets.UTF_8))
        val record = cipher.iv + cipher.doFinal(data)
        val file = AtomicFile(File(root, "$name.sec"))
        val out = file.startWrite()
        try {
            out.write(record)
            file.finishWrite(out)
        } catch (e: Exception) {
            file.failWrite(out)
            throw e
        }
        true
    }.getOrDefault(false)

    @Synchronized
    fun deleteForPrefix(root: File, prefix: String) {
        if (prefix.isBlank()) return
        root.listFiles()?.forEach { file ->
            if (file.name.startsWith("${prefix}_") && file.name.endsWith(".sec") && file.isFile) {
                runCatching { AtomicFile(file).delete() }
            }
        }
    }

    @Synchronized
    fun read(root: File, name: String): String? = runCatching {
        val target = File(root, "$name.sec")
        if (!target.isFile) return null
        val size = target.length()
        require(size in 28L..(LIMIT + 28L))
        val record = ByteArray(size.toInt())
        AtomicFile(target).openRead().use { input ->
            // AtomicFile may restore a backup between the length check and openRead.
            require(input.channel.size() == size)
            DataInputStream(input).readFully(record)
            require(input.channel.size() == size)
        }
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, secret(), GCMParameterSpec(128, record, 0, 12))
        cipher.updateAAD(name.toByteArray(Charsets.UTF_8))
        cipher.doFinal(record, 12, record.size - 12).toString(Charsets.UTF_8)
    }.getOrNull()
}
