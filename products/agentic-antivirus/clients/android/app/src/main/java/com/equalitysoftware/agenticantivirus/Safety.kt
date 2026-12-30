package com.equalitysoftware.agenticantivirus

import java.io.InputStream
import java.net.URI
import java.security.MessageDigest

/** Compare the complete HTTPS origin and raw mount before handing a page the billing bridge. */
internal object AavScope {
    fun accepts(base: String, target: String): Boolean = runCatching {
        val root = URI(base)
        val url = URI(target)
        val mount = root.rawPath.trimEnd('/')
        val path = url.rawPath
        root.scheme == "https" && !root.host.isNullOrEmpty() && root.rawUserInfo == null &&
            url.scheme == "https" && root.host.equals(url.host, ignoreCase = true) &&
            (if (root.port < 0) 443 else root.port) == (if (url.port < 0) 443 else url.port) &&
            url.rawUserInfo == null && (path == mount || path.startsWith("$mount/")) &&
            !path.contains("//") && !Regex("(?i)%(2e|2f|5c|25|00)").containsMatchIn(path) &&
            path.split('/').none { it == "." || it == ".." || ';' in it }
    }.getOrDefault(false)
}

internal data class FileFinding(val bytes: Long, val digest: String, val result: String)
internal object LocalInspection {
    const val REMOTE_LIMIT = 10 * 1024 * 1024
    fun readVerified(stream: InputStream, expected: FileFinding): ByteArray {
        require(expected.bytes in 1L..REMOTE_LIMIT.toLong())
        val data = ByteArray(expected.bytes.toInt())
        java.io.DataInputStream(stream).readFully(data)
        require(stream.read() == -1 && inspect(data.inputStream()).digest == expected.digest)
        return data
    }

    const val LIMIT = 32L * 1024 * 1024
    fun inspect(stream: InputStream, limit: Long = LIMIT): FileFinding {
        val md = MessageDigest.getInstance("SHA-256")
        val buf = ByteArray(32768)
        val head = ByteArray(8)
        var size = 0L
        while (true) {
            val n = stream.read(buf)
            if (n == -1) break
            require(n > 0 && size + n <= limit)
            if (size < head.size) buf.copyInto(head, size.toInt(), 0, minOf(n, head.size - size.toInt()))
            md.update(buf, 0, n)
            size += n
        }
        val digest = md.digest().joinToString("") { "%02x".format(it) }
        val prefix = String(head, Charsets.ISO_8859_1)
        val result = when {
            size == 0L -> "Empty file. No content to inspect."
            prefix.startsWith("MZ") || prefix.startsWith("\u007fELF") ||
                prefix.startsWith("dex\n") || prefix.startsWith("#!") ->
                "Executable or script header. Verify the source before running it."
            prefix.startsWith("PK\u0003\u0004") ->
                "Archive or app package. Contents have not been unpacked or verified."
            else -> "No recognised executable header. This does not establish that the file is safe."
        }
        return FileFinding(size, digest, result)
    }
}
