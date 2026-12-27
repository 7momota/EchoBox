package com.echobox.app

import com.echobox.app.data.OfflineQueueEntry
import com.echobox.app.data.ServerConfigStore
import com.echobox.app.data.ShareUploadCoordinator
import com.echobox.app.data.UploadClaims
import com.echobox.app.data.cookieProbeResult
import com.echobox.app.data.ingestReceipt
import com.echobox.app.util.WeChatZipHelper
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.ByteArrayOutputStream
import java.io.FilterInputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.zip.Deflater
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

class HardeningV461Test {
    @get:Rule val temp = TemporaryFolder()

    @Test
    fun loginRequiresHttpsAndAnExactHostOrSubdomain() {
        fun allowed(url: String?) = CookieLoginActivity.isAllowedHost(url, setOf("xiaoheihe.cn"))
        assertTrue(allowed("https://www.xiaoheihe.cn/login"))
        assertTrue(allowed("HTTPS://XIAOHEIHE.CN/"))
        assertFalse(allowed("http://www.xiaoheihe.cn/"))
        assertFalse(allowed("https://evil-xiaoheihe.cn"))
        assertFalse(allowed("https://xiaoheihe.cn.evil.com/"))
        assertFalse(allowed("https://evil.com/?next=https://xiaoheihe.cn"))
        assertFalse(allowed("https://xiaoheihe.cn" + "@" + "evil.com/"))
        assertFalse(allowed("heybox://www.xiaoheihe.cn/"))
        assertFalse(allowed("https://bad host"))
        assertFalse(allowed(null))
    }

    @Test
    fun fingerprintIsStableTrimmedAndEmptyForBlankTokens() {
        assertEquals("", ServerConfigStore.tokenFingerprint("  \n"))
        assertEquals("ba7816bf8f01cfea", ServerConfigStore.tokenFingerprint(" abc "))
        assertEquals("ba7816bf8f01cfea", ServerConfigStore.tokenFingerprint("abc"))
        assertFalse(ServerConfigStore.tokenFingerprint("ABC") == ServerConfigStore.tokenFingerprint("abc"))
    }

    private val entry = OfflineQueueEntry(
        id = "one", kind = "media", rawText = "", userNote = "", collectionId = "",
        localFilePath = "staged.upload", filename = "photo.png", mimeType = "image/png",
        durationSec = 0.0, createdAtMs = 1L, attempts = 10,
    )

    @Test
    fun externalMessageIdUsesWebIdOrStableAndroidFallback() {
        assertEquals("web-1", ShareUploadCoordinator.externalMsgId(entry.copy(externalMsgId = "web-1")))
        assertEquals("android_share:one", ShareUploadCoordinator.externalMsgId(entry))
        assertEquals("android_share:one", ShareUploadCoordinator.externalMsgId(entry.copy(externalMsgId = " ")))
    }

    @Test
    fun retryKeepsExplicitDuplicateOptionsEvenWithANote() {
        assertFalse(entry.forceDuplicate)
        assertEquals(null, entry.appendNoteOnDuplicate)
        val queued = entry.copy(kind = "text", userNote = "备注", forceDuplicate = true, appendNoteOnDuplicate = false)
        val retry = queued.copy(attempts = queued.attempts + 1)
        assertTrue(retry.forceDuplicate)
        assertEquals(false, retry.appendNoteOnDuplicate)
    }

    @Test
    fun zhihuVerifiesLoginAfterSync() {
        assertTrue(CookieLoginActivity.zhihuSpec().verifyAfterSync)
    }

    @Test
    fun inconclusiveCookieProbesKeepServerMessageOrExplainUncertainty() {
        for (status in listOf("restricted", "unknown")) {
            assertEquals(false to "稍后再试", cookieProbeResult(false, status, "稍后再试"))
            assertTrue(cookieProbeResult(false, status, "").second.contains("无法确认"))
        }
    }

    @Test
    fun staleReleaseCannotFreeAnotherBatch() {
        val claims = UploadClaims()
        val text = entry.copy(id = "two", kind = "text")
        fun claim(token: String) = claims.claimBatch(token) { listOf(entry, text) }
        assertEquals(listOf(text), claim("first"))
        assertEquals(listOf(entry), claim("second"))
        claims.releaseClaim(listOf(text.id), "first")
        assertEquals(listOf(text), claim("third"))
        claims.releaseClaim(listOf(text.id, entry.id), "first")
        assertTrue(claim("fourth")!!.isEmpty())
        claims.releaseClaim(listOf(entry.id), "second")
        assertEquals(listOf(entry), claim("fourth"))
    }

    @Test
    fun onlyRowsWithValidReceiptsCanBeSettledAsSuccess() {
        fun receipt(vararg fields: Pair<String, Any?>) = ingestReceipt(200, mapOf(*fields)::get)
        val empty = receipt()
        assertFalse(empty.ok)
        assertEquals(200, empty.httpCode)
        assertEquals("服务器返回无效入库回执", empty.error)
        assertFalse(receipt("item_id" to " ", "status" to null, "deduplicated" to false).ok)
        assertFalse(receipt("id" to 9, "ok" to false).ok)
        assertFalse(receipt("status" to "failed").ok)
        assertFalse(receipt("deduplicated" to "true").ok)
        assertTrue(receipt("status" to "accepted").ok)
        assertTrue(receipt("deduplicated" to true).ok)
        assertEquals("9", receipt("id" to 9).itemId)
        assertEquals("item", receipt("item_id" to "item").itemId)
    }

    @Test
    fun retryLimitPreservesAttachmentAndStopsRetries() {
        val retry = ShareUploadCoordinator.nextRetryState(entry, "first")
        assertFalse(retry.permanentlyFailed)
        val failed = ShareUploadCoordinator.nextRetryState(retry, "last")
        assertEquals(entry.copy(attempts = 12, lastError = "last", permanentlyFailed = true), failed)
    }

    // DEFLATED entries use data descriptors, so sizes are unknown to the streaming reader.
    private fun ZipOutputStream.writeZeros(name: String, size: Long) {
        putNextEntry(ZipEntry(name))
        val block = ByteArray(64 * 1024)
        var left = size
        while (left > 0) {
            val n = minOf(left, block.size.toLong()).toInt()
            write(block, 0, n)
            left -= n
        }
        closeEntry()
    }

    private fun archive(vararg entries: Pair<String, Long>): ByteArray {
        val bytes = ByteArrayOutputStream()
        ZipOutputStream(bytes).use { zip ->
            for ((name, size) in entries) zip.writeZeros(name, size)
        }
        return bytes.toByteArray()
    }

    @Test
    fun streamCountsSkippedAttachmentsAndTextBeyondPreviewCapTogether() {
        val half = WeChatZipHelper.MAX_TOTAL_UNCOMPRESSED_BYTES / 2
        val data = archive("chat.txt" to half, "photo.bin" to half, "__MACOSX/._photo" to 1L)
        var opens = 0
        val result = WeChatZipHelper.inspectStream("chat.zip") {
            opens++
            data.inputStream()
        }
        assertTrue(result.limitExceeded)
        assertFalse(result.isChatExport)
        assertEquals(1, opens)
    }

    @Test
    fun streamingBudgetAllowsExactlyTheLimitAndRejectsOneMoreByteInADirectory() {
        val limit = WeChatZipHelper.MAX_TOTAL_UNCOMPRESSED_BYTES
        val exact = archive("attachment.bin" to limit)
        assertFalse(WeChatZipHelper.inspectStream("exact.zip") { exact.inputStream() }.limitExceeded)
        val over = archive("folder/" to limit + 1)
        assertTrue(WeChatZipHelper.inspectStream("over.zip") { over.inputStream() }.limitExceeded)
    }

    @Test
    fun compressedInputStopsAtOneByteOverLimitWithoutReopening() {
        val file = temp.newFile("large.zip")
        ZipOutputStream(file.outputStream()).use {
            it.setLevel(Deflater.NO_COMPRESSION)
            it.writeZeros("attachment.bin", WeChatZipHelper.MAX_COMPRESSED_BYTES + 65536)
        }
        var consumed = 0L
        val result = WeChatZipHelper.inspectStream(file.name) {
            object : FilterInputStream(file.inputStream()) {
                override fun read(b: ByteArray, off: Int, len: Int): Int {
                    val n = super.read(b, off, len)
                    if (n > 0) consumed += n
                    return n
                }
            }
        }
        assertTrue(result.limitExceeded)
        assertEquals(WeChatZipHelper.MAX_COMPRESSED_BYTES + 1, consumed)
        assertTrue(WeChatZipHelper.inspectStagedZip(file).limitExceeded)
    }

    @Test
    fun stagedTextCannotUnderstateItsInflatedSize() {
        val data = archive("chat.txt" to WeChatZipHelper.MAX_TOTAL_UNCOMPRESSED_BYTES + 1)
        val buffer = ByteBuffer.wrap(data).order(ByteOrder.LITTLE_ENDIAN)
        val centralDirectory = buffer.getInt(data.size - 22 + 16)
        buffer.putInt(centralDirectory + 24, 1)
        val file = temp.newFile("misreported.zip")
        file.writeBytes(data)
        assertTrue(WeChatZipHelper.inspectStagedZip(file).limitExceeded)
    }
}
