package com.echobox.app.util

import com.echobox.app.data.ShareUploadCoordinator
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.FileOutputStream
import java.nio.charset.Charset
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

class WeChatZipHelperTest {

    @get:Rule
    val tempFolder = TemporaryFolder()

    private fun writeZip(
        name: String,
        entries: List<Pair<String, ByteArray>>,
        charset: Charset = Charsets.UTF_8,
    ): File {
        val file = tempFolder.newFile(name)
        ZipOutputStream(FileOutputStream(file), charset).use { zos ->
            for ((entryName, bytes) in entries) {
                zos.putNextEntry(ZipEntry(entryName))
                zos.write(bytes)
                zos.closeEntry()
            }
        }
        return file
    }

    @Test
    fun inspectStagedZipExtractsPureUrls() {
        val chatContent = """
            张三 2026-12-20 14:30:00
            [链接] 深度解析 EchoBox 架构
            https://example.com/posts/echobox-arch
            [文章] 第二篇好文 https://example.com/posts/second-article
        """.trimIndent()
        val zip = writeZip("聊天记录_链接.zip", listOf("聊天记录.txt" to chatContent.toByteArray(Charsets.UTF_8)))

        val preview = WeChatZipHelper.inspectStagedZip(zip, "聊天记录_链接.zip")
        assertTrue(preview.isChatExport)
        assertEquals("urls", preview.mode)
        assertEquals(0, preview.attachmentCount)
        assertEquals(2, preview.links.size)
        assertEquals("https://example.com/posts/echobox-arch", preview.links[0].url)
        assertEquals("深度解析 EchoBox 架构", preview.links[0].title)
        assertEquals("https://example.com/posts/second-article", preview.links[1].url)
        assertEquals("第二篇好文", preview.links[1].title)
    }

    @Test
    fun inspectStagedZipExtractsChatText() {
        val chatContent = buildString {
            appendLine("Alice 2026-12-20 09:00:00")
            appendLine("今天我们复盘了整个移动端的分享链路性能，发现几个关键瓶颈。")
            appendLine("Bob 2026-12-20 09:02:11")
            appendLine("第一是不要在主线程解析 ContentResolver 缩略图，第二是先把内容落盘再秒退。")
            appendLine("Alice 2026-12-20 09:05:30")
            appendLine("第三点是上传长图之前按宽高比智能压缩，既能提速又能保证 OCR 清晰度。")
            appendLine("Bob 2026-12-20 09:07:00")
            appendLine("完全赞同，这样微信转发一次就能做到毫秒级返回。")
        }
        val zip = writeZip("聊天记录_讨论.zip", listOf("聊天记录.txt" to chatContent.toByteArray(Charsets.UTF_8)))

        val preview = WeChatZipHelper.inspectStagedZip(zip, "聊天记录_讨论.zip")
        assertTrue(preview.isChatExport)
        assertEquals("chat_text", preview.mode)
        assertEquals(0, preview.attachmentCount)
        assertTrue(preview.chatText.contains("分享链路性能"))
        assertTrue(preview.chatText.contains("毫秒级返回"))
    }

    @Test
    fun inspectStagedZipInspectsAttachmentsViaCentralDirectoryWithoutDecompressing() {
        val chatContent = "张三 2026-12-20 10:00:00\n[图片]\n这是会议白板和 PDF 资料"
        val bigDummyAttachment = ByteArray(2 * 1024 * 1024) { (it % 17).toByte() }
        val zip = writeZip(
            "聊天记录_带附件.zip",
            listOf(
                "聊天记录.txt" to chatContent.toByteArray(Charsets.UTF_8),
                "images/whiteboard.jpg" to bigDummyAttachment,
                "files/slides.pdf" to ByteArray(512 * 1024) { 0x25 },
            ),
        )

        // Corrupt compressed payload bytes inside the attachment entry so attempting to decompress it would fail,
        // while keeping the Central Directory and chat.txt intact!
        val raw = zip.readBytes()
        val marker = "images/whiteboard.jpg".toByteArray(Charsets.UTF_8)
        val markerPos = indexOfBytes(raw, marker)
        assertTrue("Expected local header for attachment", markerPos > 0)
        // Flip bytes well inside the compressed data stream of whiteboard.jpg (after its local header)
        val corruptStart = markerPos + marker.size + 64
        for (i in corruptStart until minOf(corruptStart + 64, raw.size - 256)) {
            raw[i] = (raw[i].toInt() xor 0xFF).toByte()
        }
        zip.writeBytes(raw)

        val preview = WeChatZipHelper.inspectStagedZip(zip, "聊天记录_带附件.zip")
        assertTrue(preview.isChatExport)
        assertEquals("server_unpack", preview.mode)
        assertEquals(2, preview.attachmentCount)
        assertTrue(preview.chatText.contains("会议白板"))
    }

    @Test
    fun inspectStagedZipSupportsGb18030ChineseFilenamesAndContent() {
        val gb = Charset.forName("GB18030")
        val chatContent = "李四 2026-12-21 18:20:00\n[链接] 微信中文编码测试\nhttps://example.com/gb18030-ok"
        val zip = writeZip(
            "gbk_chat.zip",
            listOf("聊天记录.txt" to chatContent.toByteArray(gb)),
            charset = gb,
        )

        val preview = WeChatZipHelper.inspectStagedZip(zip, "gbk_chat.zip")
        assertTrue(preview.isChatExport)
        assertEquals("urls", preview.mode)
        assertEquals(1, preview.links.size)
        assertEquals("微信中文编码测试", preview.links[0].title)
        assertEquals("https://example.com/gb18030-ok", preview.links[0].url)
    }

    @Test
    fun inspectStagedZipRejectsTooManyEntriesAndOversizedUncompressedBudget() {
        val tooManyEntries = (1..101).map { idx ->
            "file_$idx.txt" to "line $idx".toByteArray(Charsets.UTF_8)
        }
        val zipMany = writeZip("too_many.zip", tooManyEntries)
        val previewMany = WeChatZipHelper.inspectStagedZip(zipMany, "too_many.zip")
        assertFalse(previewMany.isChatExport)
        assertEquals("none", previewMany.mode)

        // 36 MiB of zeros compresses down to ~36 KiB but exceeds the 35 MiB uncompressed budget
        val bombFile = tempFolder.newFile("bomb_36mb.zip")
        ZipOutputStream(FileOutputStream(bombFile)).use { zos ->
            zos.putNextEntry(ZipEntry("聊天记录.txt"))
            zos.write("hello".toByteArray(Charsets.UTF_8))
            zos.closeEntry()

            zos.putNextEntry(ZipEntry("huge.bin"))
            val chunk = ByteArray(1024 * 1024)
            repeat(36) { zos.write(chunk) }
            zos.closeEntry()
        }
        val previewBomb = WeChatZipHelper.inspectStagedZip(bombFile, "bomb_36mb.zip")
        assertFalse(previewBomb.isChatExport)
        assertEquals("none", previewBomb.mode)
    }

    @Test
    fun inspectStagedZipTruncatesChatTextUnder95000Chars() {
        val longLine = "A".repeat(99) + "\n"
        val overLimitText = longLine.repeat(1200) // 120,000 chars (< 512 KiB bytes, > 95,000 chars)
        val zip = writeZip(
            "聊天记录_超长.zip",
            listOf("聊天记录.txt" to overLimitText.toByteArray(Charsets.UTF_8)),
        )

        val preview = WeChatZipHelper.inspectStagedZip(zip, "聊天记录_超长.zip")
        assertTrue(preview.isChatExport)
        assertEquals("chat_text", preview.mode)
        assertTrue(
            "Expected truncated chatText <= 95000 chars, got ${preview.chatText.length}",
            preview.chatText.length <= WeChatZipHelper.MAX_CHAT_TEXT_CHARS,
        )
        assertTrue(preview.chatText.length > 90_000)
        assertTrue(preview.chatText.contains("截断"))
    }

    @Test
    fun inspectStagedZipRejectsOfficeDocxContainers() {
        val docx = writeZip(
            "report.zip",
            listOf(
                "word/document.xml" to "<w:document/>".toByteArray(Charsets.UTF_8),
                "聊天记录.txt" to "fake".toByteArray(Charsets.UTF_8),
            ),
        )
        val preview = WeChatZipHelper.inspectStagedZip(docx, "report.zip")
        assertFalse(preview.isChatExport)
        assertEquals("none", preview.mode)
    }

    @Test
    fun computeTargetDimensionsPreservesTallScreenshotsForOcr() {
        assertEquals(2048 to 1536, ShareUploadCoordinator.computeTargetDimensions(4000, 3000))
        assertEquals(1080 to 3200, ShareUploadCoordinator.computeTargetDimensions(1080, 3200))
        val (w, h) = ShareUploadCoordinator.computeTargetDimensions(1080, 5400)
        assertEquals(4096, h)
        assertEquals(819, w)
    }

    private fun indexOfBytes(haystack: ByteArray, needle: ByteArray): Int {
        outer@ for (i in 0..(haystack.size - needle.size)) {
            for (j in needle.indices) {
                if (haystack[i + j] != needle[j]) continue@outer
            }
            return i
        }
        return -1
    }
}
