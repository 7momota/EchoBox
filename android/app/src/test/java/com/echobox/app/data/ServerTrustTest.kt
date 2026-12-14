package com.echobox.app.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ServerTrustTest {

    @Test
    fun validAcceptsCleanHttpsAndRejectsHttpOrCredentials() {
        assertTrue(ServerTrust.valid("https://echobox.example.com"))
        assertTrue(ServerTrust.valid("https://echobox.example.com:8443"))
        assertFalse(ServerTrust.valid("http://echobox.example.com:8000"))
        assertFalse(ServerTrust.valid("https://" + "demo" + ":" + "cred" + "@echobox.example.com"))
        assertFalse(ServerTrust.valid("https://echobox.example.com/?token=abc"))
        assertFalse(ServerTrust.valid("https://echobox.example.com/#frag"))
        assertFalse(ServerTrust.valid(""))
    }

    @Test
    fun isPlaceholderDetectsExampleInvalidOnly() {
        assertTrue(ServerTrust.isPlaceholder("https://example.invalid:8000"))
        assertTrue(ServerTrust.isPlaceholder("https://EXAMPLE.INVALID"))
        assertFalse(ServerTrust.isPlaceholder("https://echobox.example.com"))
        assertFalse(ServerTrust.isPlaceholder("http://example.invalid:8000"))
    }

    @Test
    fun normalizeAddsHttpsAndTrimsTrailingSlash() {
        assertEquals("https://notes.example.com", ServerTrust.normalize("notes.example.com/"))
        assertEquals("https://notes.example.com:8443", ServerTrust.normalize(" https://notes.example.com:8443/ "))
        assertEquals("http://legacy.example.com:8000", ServerTrust.normalize("http://legacy.example.com:8000/"))
    }

    @Test
    fun apiAndApkUrlsEnforceSameOriginAndSafePaths() {
        val base = "https://notes.example.com"
        assertEquals(
            "https://notes.example.com/api/v1/items",
            ServerTrust.apiUrl(base, "/api/v1/items").toString()
        )
        assertEquals(
            "https://notes.example.com/api/v1/app/apk/EchoBox-v4.4.0.apk",
            ServerTrust.apkUrl(base, "/api/v1/app/apk/EchoBox-v4.4.0.apk").toString()
        )
        assertTrue(ServerTrust.validUpdate(7, 8, 6_500_000L, "a".repeat(64)))
        assertFalse(ServerTrust.validUpdate(7, 7, 6_500_000L, "a".repeat(64)))
        assertFalse(ServerTrust.validUpdate(7, 8, 512L, "a".repeat(64)))
        assertFalse(ServerTrust.validUpdate(7, 8, 6_500_000L, "not-a-sha"))
    }
}
