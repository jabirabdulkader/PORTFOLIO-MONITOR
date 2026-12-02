package com.jabir.portfolio

import android.Manifest
import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.print.PrintAttributes
import android.print.PrintManager
import android.provider.OpenableColumns
import android.provider.Settings
import android.webkit.JavascriptInterface
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.FileProvider
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.webkit.WebViewAssetLoader
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

/**
 * My Portfolio: a WebView shell around assets/www/index.html.
 * The page talks to the phone through the "Android" bridge below.
 */
class MainActivity : ComponentActivity() {

    private lateinit var root: FrameLayout
    private lateinit var web: WebView
    private val io = Executors.newFixedThreadPool(6)
    private val main = Handler(Looper.getMainLooper())
    private val prefs by lazy { getSharedPreferences("prefs", Context.MODE_PRIVATE) }
    private var pageReady = false
    private var pendingImport: String? = null

    private val createDoc = registerForActivityResult(
        ActivityResultContracts.CreateDocument("application/json")
    ) { uri: Uri? -> onDriveFileChosen(uri) }

    private var fileCb: ValueCallback<Array<Uri>>? = null
    @Volatile private var activeBuild = 0
    private var pendingOpen: String? = null
    private val notifPerm = registerForActivityResult(ActivityResultContracts.RequestPermission()) { ok: Boolean ->
        js("window.onNotifyPerm && onNotifyPerm($ok)")
    }

    private val pickFile = registerForActivityResult(ActivityResultContracts.GetContent()) { uri: Uri? ->
        fileCb?.onReceiveValue(if (uri != null) arrayOf(uri) else null)
        fileCb = null
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)

        root = FrameLayout(this)
        web = WebView(this)
        root.addView(web, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
        setContentView(root)
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val b = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime())
            v.setPadding(b.left, b.top, b.right, b.bottom)
            WindowInsetsCompat.CONSUMED
        }
        applyBars(isNight())

        val assets = WebViewAssetLoader.Builder()
            .addPathHandler("/app/", WebViewAssetLoader.PathHandler { path ->
                if (path.isEmpty() || path == "index.html") {
                    try {
                        val (s, b) = Updater.open(this)
                        activeBuild = b
                        WebResourceResponse("text/html", "utf-8", s)
                    } catch (e: Exception) { null }
                } else null
            })
            .addPathHandler("/assets/", WebViewAssetLoader.AssetsPathHandler(this))
            .build()

        web.settings.javaScriptEnabled = true
        web.settings.domStorageEnabled = true
        web.settings.allowFileAccess = false
        web.webViewClient = object : WebViewClient() {
            override fun shouldInterceptRequest(view: WebView?, request: WebResourceRequest?): WebResourceResponse? =
                request?.let { assets.shouldInterceptRequest(it.url) }

            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                if (request == null || request.url.host == HOST) return false
                try {
                    startActivity(Intent(Intent.ACTION_VIEW, request.url))
                } catch (e: ActivityNotFoundException) {
                    toast("No app can open this link")
                }
                return true
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                pageReady = true
                pendingImport?.let { deliverImport(it) }
                pendingImport = null
                pendingOpen?.let { js("window.onNotifOpen && onNotifOpen(${q(it)})") }
                pendingOpen = null
            }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(view: WebView?, cb: ValueCallback<Array<Uri>>?, params: FileChooserParams?): Boolean {
                fileCb?.onReceiveValue(null)
                fileCb = cb
                return try { pickFile.launch("*/*"); true } catch (e: Exception) { fileCb = null; false }
            }
        }
        web.addJavascriptInterface(Bridge(), "Android")

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                web.evaluateJavascript("(window.nativeBack && window.nativeBack()) ? 'y' : 'n'") { r ->
                    if (r == null || !r.contains("y")) {
                        isEnabled = false
                        onBackPressedDispatcher.onBackPressed()
                        isEnabled = true
                    }
                }
            }
        })

        migratePrefs()
        web.loadUrl(START)
        handleIntent(intent)
        if (System.currentTimeMillis() - Updater.lastCheck(this) > 30 * 60_000L) io.execute { Updater.check(this, activeBuild) }
        if (getSharedPreferences("alerts", Context.MODE_PRIVATE).contains("spec")) AlertWorker.schedule(applicationContext)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleIntent(intent)
    }

    override fun onDestroy() {
        io.shutdown()
        super.onDestroy()
    }

    // ------------------------------------------------------------------ bridge
    inner class Bridge {
        // ---- updates without reinstalling
        @JavascriptInterface fun appBuild(): Int = activeBuild
        @JavascriptInterface fun bundledBuild(): Int = Updater.bundledBuild(this@MainActivity)
        @JavascriptInterface fun pendingUpdate(): Int {
            val d = Updater.downloadedBuild(this@MainActivity)
            return if (d > activeBuild) d else 0
        }
        @JavascriptInterface fun appReady() { Updater.markReady(this@MainActivity, activeBuild) }
        @JavascriptInterface fun checkUpdate() {
            io.execute {
                val n = Updater.check(this@MainActivity, activeBuild)
                js("window.onAppUpdate && onAppUpdate($n)")
            }
        }
        @JavascriptInterface fun updateUrl(): String = Updater.url(this@MainActivity)
        @JavascriptInterface fun setUpdateUrl(u: String) { Updater.setUrl(this@MainActivity, u) }
        @JavascriptInterface fun resetUpdate() { Updater.reset(this@MainActivity) }
        @JavascriptInterface fun reloadApp() {
            main.post { pageReady = false; web.loadUrl(START) }
        }

        // ---- notifications
        @JavascriptInterface fun notifyEnabled(): Boolean = Notifier.enabled(this@MainActivity)
        @JavascriptInterface fun requestNotify() {
            main.post {
                if (Build.VERSION.SDK_INT >= 33 && !Notifier.enabled(this@MainActivity)) {
                    try { notifPerm.launch(Manifest.permission.POST_NOTIFICATIONS) } catch (e: Exception) { openNotifSettings() }
                } else openNotifSettings()
            }
        }
        @JavascriptInterface fun openNotifSettings() {
            main.post {
                try {
                    startActivity(Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, packageName))
                } catch (e: Exception) { toast("Open Settings → Apps → My Portfolio → Notifications") }
            }
        }
        @JavascriptInterface fun setAlerts(json: String) {
            getSharedPreferences("alerts", Context.MODE_PRIVATE).edit().putString("spec", json).apply()
            AlertWorker.schedule(applicationContext)
        }
        @JavascriptInterface fun notifyTest() {
            io.execute {
                try { AlertWorker.check(applicationContext, true) } catch (e: Exception) {
                    Notifier.post(applicationContext, "test", "My Portfolio", "Notifications are working.", "notif")
                }
            }
        }
        @JavascriptInterface fun runAlertsNow() { AlertWorker.runNow(applicationContext) }

        @JavascriptInterface fun isAndroid(): Boolean = true

        @JavascriptInterface fun appVersion(): String = try {
            packageManager.getPackageInfo(packageName, 0).versionName ?: ""
        } catch (e: Exception) { "" }

        @JavascriptInterface fun fetch(id: String, url: String) {
            io.execute { http(id, url, "GET", null, null) }
        }

        @JavascriptInterface fun post(id: String, url: String, headers: String, body: String) {
            io.execute { http(id, url, "POST", headers, body) }
        }

        @JavascriptInterface fun saveState(json: String) {
            try {
                val f = File(filesDir, "state.json")
                val tmp = File(filesDir, "state.json.tmp")
                tmp.writeText(json)
                if (!tmp.renameTo(f)) { f.writeText(json); tmp.delete() }
            } catch (e: Exception) { }
        }

        @JavascriptInterface fun loadState(): String = try {
            val f = File(filesDir, "state.json")
            if (f.exists()) f.readText() else ""
        } catch (e: Exception) { "" }

        @JavascriptInterface fun saveSecret(s: String) {
            prefs.edit().putString(KEY_SECRET, s).apply()
        }

        @JavascriptInterface fun loadSecret(): String = prefs.getString(KEY_SECRET, "") ?: ""

        @JavascriptInterface fun setTheme(dark: Boolean) {
            main.post { applyBars(dark) }
        }

        @JavascriptInterface fun printPage(title: String) {
            main.post {
                try {
                    val pm = getSystemService(Context.PRINT_SERVICE) as PrintManager
                    pm.print(title, web.createPrintDocumentAdapter(title), PrintAttributes.Builder().build())
                } catch (e: Exception) { toast("Printing is not available") }
            }
        }

        @JavascriptInterface fun shareFile(name: String, mime: String, data: String) {
            main.post { share(name, mime, data, null, null, null, null) }
        }

        @JavascriptInterface fun emailBackup(json: String, name: String, to: String, subject: String, body: String) {
            main.post { share(name, "application/json", json, to, subject, body, GMAIL) }
        }

        @JavascriptInterface fun linkDrive(name: String) {
            main.post {
                try { createDoc.launch(name) } catch (e: Exception) { js("window.onDriveLinked && onDriveLinked(false, '')") }
            }
        }

        @JavascriptInterface fun driveInfo(): String =
            if (prefs.getString(KEY_DRIVE, null) != null) prefs.getString(KEY_DRIVE_NAME, DEFAULT_BACKUP) ?: DEFAULT_BACKUP else ""

        @JavascriptInterface fun driveRead(): String {
            val u = driveUri() ?: return ""
            return try {
                contentResolver.openInputStream(u)?.bufferedReader()?.use { it.readText() } ?: ""
            } catch (e: Exception) { "" }
        }

        @JavascriptInterface fun driveBackup(json: String) {
            io.execute {
                val u = driveUri()
                if (u == null) {
                    js("window.onDriveSaved && onDriveSaved(false, ${q("Google Drive backup is not set up")})")
                } else {
                    try {
                        val out = contentResolver.openOutputStream(u, "wt") ?: throw IllegalStateException("Could not open the backup file")
                        out.use { it.write(json.toByteArray(Charsets.UTF_8)) }
                        js("window.onDriveSaved && onDriveSaved(true, '')")
                    } catch (e: SecurityException) {
                        js("window.onDriveSaved && onDriveSaved(false, ${q("Drive permission was lost. Set up the backup file again.")})")
                    } catch (e: Exception) {
                        js("window.onDriveSaved && onDriveSaved(false, ${q(e.message ?: "Could not save to Google Drive")})")
                    }
                }
            }
        }

        @JavascriptInterface fun unlinkDrive() {
            driveUri()?.let {
                try {
                    contentResolver.releasePersistableUriPermission(it, Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
                } catch (e: Exception) { }
            }
            prefs.edit().remove(KEY_DRIVE).remove(KEY_DRIVE_NAME).apply()
        }
    }

    // ------------------------------------------------------------------ helpers
    private fun http(id: String, url: String, method: String, headers: String?, body: String?) {
        var ok = false
        var text = ""
        try {
            val c = URL(url).openConnection() as HttpURLConnection
            c.instanceFollowRedirects = true
            c.connectTimeout = 20_000
            c.readTimeout = if (method == "POST") 300_000 else 45_000
            c.requestMethod = method
            c.setRequestProperty("User-Agent", UA)
            c.setRequestProperty("Accept", "application/json, text/plain, */*")
            if (headers != null) {
                val h = JSONObject(headers)
                val keys = h.keys()
                while (keys.hasNext()) { val k = keys.next(); c.setRequestProperty(k, h.optString(k)) }
            }
            if (body != null) {
                c.doOutput = true
                c.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            }
            val code = c.responseCode
            val stream = if (code in 200..399) c.inputStream else c.errorStream
            text = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() } ?: ""
            // POST callers (the AI) read error details from the body, so pass any body back.
            ok = if (method == "POST") text.isNotEmpty() else code in 200..299
            if (!ok) text = "HTTP $code"
            c.disconnect()
        } catch (e: Exception) {
            text = e.message ?: e.javaClass.simpleName
        }
        js("window.__nativeCb && window.__nativeCb(${q(id)}, $ok, ${q(text)})")
    }

    private fun share(name: String, mime: String, data: String, to: String?, subject: String?, body: String?, pkg: String?) {
        try {
            val dir = File(cacheDir, "share").apply { mkdirs() }
            val f = File(dir, name.replace(Regex("[^A-Za-z0-9._-]"), "_"))
            f.writeText(data)
            val uri = FileProvider.getUriForFile(this, "$packageName.files", f)
            val i = Intent(Intent.ACTION_SEND).apply {
                type = mime
                putExtra(Intent.EXTRA_STREAM, uri)
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                if (!to.isNullOrBlank()) putExtra(Intent.EXTRA_EMAIL, arrayOf(to))
                if (subject != null) putExtra(Intent.EXTRA_SUBJECT, subject)
                if (body != null) putExtra(Intent.EXTRA_TEXT, body)
            }
            if (pkg != null) {
                try { startActivity(Intent(i).setPackage(pkg)); return } catch (e: ActivityNotFoundException) { }
            }
            startActivity(Intent.createChooser(i, "Share"))
        } catch (e: Exception) {
            toast("Could not share: " + (e.message ?: "error"))
        }
    }

    private fun onDriveFileChosen(uri: Uri?) {
        if (uri == null) { js("window.onDriveLinked && onDriveLinked(false, '')"); return }
        try {
            contentResolver.takePersistableUriPermission(uri, Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
        } catch (e: Exception) { }
        val name = displayName(uri) ?: DEFAULT_BACKUP
        prefs.edit().putString(KEY_DRIVE, uri.toString()).putString(KEY_DRIVE_NAME, name).apply()
        js("window.onDriveLinked && onDriveLinked(true, ${q(name)})")
    }

    /** Carries the Drive backup link and AI key over from the previous app version, if stored under other names. */
    private fun migratePrefs() {
        try {
            val all = prefs.all
            val e = prefs.edit()
            if (!all.containsKey(KEY_DRIVE)) {
                val u = listOf("uri", "drive", "driveUri", "drive_uri").mapNotNull { all[it] as? String }.firstOrNull { it.startsWith("content://") }
                if (u != null) {
                    e.putString(KEY_DRIVE, u)
                    val n = listOf("name", "driveName", "drive_name").mapNotNull { all[it] as? String }.firstOrNull { it.isNotBlank() }
                    e.putString(KEY_DRIVE_NAME, n ?: DEFAULT_BACKUP)
                }
            }
            if (!all.containsKey(KEY_SECRET)) {
                val s = listOf("secret", "key", "ai", "aic").mapNotNull { all[it] as? String }.firstOrNull { it.trim().startsWith("{") }
                if (s != null) e.putString(KEY_SECRET, s)
            }
            e.apply()
        } catch (x: Exception) { }
    }

    private fun driveUri(): Uri? = prefs.getString(KEY_DRIVE, null)?.let { Uri.parse(it) }

    private fun displayName(uri: Uri): String? = try {
        contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
            if (c.moveToFirst()) c.getString(0) else null
        }
    } catch (e: Exception) { null }

    private fun handleIntent(i: Intent?) {
        if (i == null) return
        val open = i.getStringExtra("open")
        if (open != null) {
            i.removeExtra("open")
            if (pageReady) js("window.onNotifOpen && onNotifOpen(${q(open)})") else pendingOpen = open
            return
        }
        val uri: Uri? = when (i.action) {
            Intent.ACTION_VIEW -> i.data
            Intent.ACTION_SEND -> streamExtra(i)
            else -> null
        }
        val extraText = if (i.action == Intent.ACTION_SEND) i.getStringExtra(Intent.EXTRA_TEXT) else null
        if (uri == null && extraText == null) return
        io.execute {
            val txt = try {
                if (uri != null) contentResolver.openInputStream(uri)?.bufferedReader()?.use { it.readText() } else extraText
            } catch (e: Exception) { null }
            if (!txt.isNullOrBlank()) main.post { if (pageReady) deliverImport(txt) else pendingImport = txt }
        }
    }

    @Suppress("DEPRECATION")
    private fun streamExtra(i: Intent): Uri? =
        if (Build.VERSION.SDK_INT >= 33) i.getParcelableExtra(Intent.EXTRA_STREAM, Uri::class.java)
        else i.getParcelableExtra(Intent.EXTRA_STREAM)

    private fun deliverImport(t: String) = js("window.onNativeImport && onNativeImport(${q(t)})")

    @Suppress("DEPRECATION")
    private fun applyBars(dark: Boolean) {
        val bg = Color.parseColor(if (dark) "#0D1015" else "#F4F6F8")
        root.setBackgroundColor(bg)
        if (::web.isInitialized) web.setBackgroundColor(bg)
        val c = WindowCompat.getInsetsController(window, window.decorView)
        c.isAppearanceLightStatusBars = !dark
        c.isAppearanceLightNavigationBars = !dark
        if (Build.VERSION.SDK_INT < 35) {
            window.statusBarColor = Color.TRANSPARENT
            window.navigationBarColor = Color.TRANSPARENT
        }
    }

    private fun isNight(): Boolean =
        (resources.configuration.uiMode and android.content.res.Configuration.UI_MODE_NIGHT_MASK) ==
            android.content.res.Configuration.UI_MODE_NIGHT_YES

    private fun js(code: String) {
        main.post { if (::web.isInitialized) web.evaluateJavascript(code, null) }
    }

    private fun q(s: String?): String = JSONObject.quote(s ?: "")

    private fun toast(m: String) {
        main.post { Toast.makeText(this, m, Toast.LENGTH_LONG).show() }
    }

    companion object {
        private const val HOST = "appassets.androidplatform.net"
        private const val START = "https://$HOST/app/index.html"
        private const val GMAIL = "com.google.android.gm"
        private const val KEY_DRIVE = "drive_uri"
        private const val KEY_DRIVE_NAME = "drive_name"
        private const val KEY_SECRET = "ai_secret"
        private const val DEFAULT_BACKUP = "MyPortfolio-backup.json"
        private const val UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"
    }
}
