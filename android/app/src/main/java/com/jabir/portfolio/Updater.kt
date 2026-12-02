package com.jabir.portfolio

import android.content.Context
import java.io.File
import java.io.FileInputStream
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL

/**
 * Loads the app screens (index.html) from GitHub so changes appear without a new APK.
 * The copy built into the APK is the fallback. A downloaded copy that fails to start twice
 * is thrown away automatically.
 */
object Updater {
    const val DEFAULT_URL =
        "https://raw.githubusercontent.com/jabirabdulkader/PORTFOLIO-MONITOR/main/android/app/src/main/assets/www/index.html"
    private val BUILD_RE = Regex("""<meta\s+name="app-build"\s+content="(\d+)"""")

    fun buildOf(text: String): Int = BUILD_RE.find(text)?.groupValues?.get(1)?.toIntOrNull() ?: 0

    private fun prefs(ctx: Context) = ctx.getSharedPreferences("updater", Context.MODE_PRIVATE)
    private fun file(ctx: Context) = File(File(ctx.filesDir, "www"), "index.html")

    fun url(ctx: Context): String = prefs(ctx).getString("url", null) ?: DEFAULT_URL
    fun setUrl(ctx: Context, u: String) {
        val e = prefs(ctx).edit()
        if (u.isBlank()) e.remove("url") else e.putString("url", u.trim())
        e.apply()
    }

    fun bundledBuild(ctx: Context): Int = try {
        ctx.assets.open("www/index.html").bufferedReader().use { r ->
            val buf = CharArray(16384)
            val n = r.read(buf)
            buildOf(String(buf, 0, if (n > 0) n else 0))
        }
    } catch (e: Exception) { 0 }

    fun downloadedBuild(ctx: Context): Int = if (file(ctx).exists()) prefs(ctx).getInt("dl", 0) else 0

    private fun useDownloaded(ctx: Context): Boolean {
        val d = downloadedBuild(ctx)
        if (d <= 0 || d <= bundledBuild(ctx)) return false
        val p = prefs(ctx)
        if (p.getInt("ok", 0) != d && p.getInt("fails", 0) >= 2) {
            file(ctx).delete()
            p.edit().remove("dl").putInt("bad", d).putInt("fails", 0).apply()
            return false
        }
        return true
    }

    /** Opens the screens to show now; returns the stream and its build number. */
    fun open(ctx: Context): Pair<InputStream, Int> {
        if (useDownloaded(ctx)) {
            val d = downloadedBuild(ctx)
            val p = prefs(ctx)
            if (p.getInt("ok", 0) != d) p.edit().putInt("fails", p.getInt("fails", 0) + 1).apply()
            return Pair(FileInputStream(file(ctx)), d)
        }
        return Pair(ctx.assets.open("www/index.html"), bundledBuild(ctx))
    }

    fun markReady(ctx: Context, build: Int) {
        prefs(ctx).edit().putInt("ok", build).putInt("fails", 0).apply()
    }

    fun lastCheck(ctx: Context): Long = prefs(ctx).getLong("checked", 0L)

    /**
     * Downloads a newer version if there is one. Runs on a background thread.
     * Returns the new build number, 0 if already up to date, or -1 on error.
     */
    fun check(ctx: Context, current: Int): Int {
        prefs(ctx).edit().putLong("checked", System.currentTimeMillis()).apply()
        return try {
            val u = url(ctx)
            val c = URL(u + (if (u.contains("?")) "&" else "?") + "t=" + System.currentTimeMillis() / 300_000)
                .openConnection() as HttpURLConnection
            c.connectTimeout = 20_000
            c.readTimeout = 60_000
            c.setRequestProperty("Cache-Control", "no-cache")
            if (c.responseCode != 200) { c.disconnect(); return -1 }
            val text = c.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
            c.disconnect()
            val b = buildOf(text)
            val have = maxOf(current, bundledBuild(ctx), downloadedBuild(ctx))
            if (b <= have || b == prefs(ctx).getInt("bad", -1)) return 0
            if (!text.contains("</html>") || text.length < 50_000) return -1
            val dir = File(ctx.filesDir, "www").apply { mkdirs() }
            val tmp = File(dir, "index.html.tmp")
            tmp.writeText(text, Charsets.UTF_8)
            val f = file(ctx)
            if (f.exists()) f.delete()
            if (!tmp.renameTo(f)) { f.writeText(text, Charsets.UTF_8); tmp.delete() }
            prefs(ctx).edit().putInt("dl", b).putInt("fails", 0).apply()
            b
        } catch (e: Exception) { -1 }
    }

    /** Removes the downloaded copy and goes back to the screens built into the APK. */
    fun reset(ctx: Context) {
        file(ctx).delete()
        prefs(ctx).edit().remove("dl").remove("ok").putInt("fails", 0).apply()
    }
}
