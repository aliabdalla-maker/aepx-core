package com.equalitysoftware.agenticantivirus

import org.junit.Assert.*
import org.junit.Test

class SafetyTest {
    private val base = "https://api.example.org/apps/agentic-antivirus/"

    @Test fun scopeIncludesAavCallbackButNeverTheSharedRoot() {
        assertTrue(AavScope.accepts(base, base + "api/v1/auth/oidc/callback"))
        assertTrue(AavScope.accepts(base, base + "login/?next=%2F"))
        for (path in listOf("/", "/apps/bam/", "/apps/agentic-antivirus-copy/",
                "/apps/agentic-antivirus/../bam", "/apps/agentic-antivirus/%252e%252e/bam",
                "/apps/agentic-antivirus/%2Fbam", "/apps/agentic-antivirus/..;/bam")) {
            assertFalse(path, AavScope.accepts(base, "https://api.example.org" + path))
        }
        for (host in listOf("api.example.org:444", "user@api.example.org", "api.example.org.invalid")) {
            assertFalse(AavScope.accepts(base, base.replace("api.example.org", host)))
        }
        assertFalse(AavScope.accepts(base, base.replace("https:", "http:")))
    }

    @Test fun fileHeaderAndLimit() {
        assertTrue(LocalInspection.inspect("MZ".byteInputStream()).result.contains("Executable"))
        assertTrue(LocalInspection.inspect("PK\u0003\u0004".byteInputStream()).result.contains("Archive"))
        assertTrue(LocalInspection.inspect("".byteInputStream()).result.contains("Empty"))
        val sample = LocalInspection.inspect("abc".byteInputStream(), 3)
        assertEquals("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad", sample.digest)
        assertArrayEquals("abc".toByteArray(), LocalInspection.readVerified("abc".byteInputStream(), sample))
        assertThrows(IllegalArgumentException::class.java) { LocalInspection.readVerified("abd".byteInputStream(), sample) }
        assertThrows(IllegalArgumentException::class.java) { LocalInspection.readVerified("abcd".byteInputStream(), sample) }
        assertTrue(sample.result.contains("does not establish"))
        assertThrows(IllegalArgumentException::class.java) { LocalInspection.inspect("abcd".byteInputStream(), 3) }
    }
}
