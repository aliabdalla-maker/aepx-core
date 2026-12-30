package com.equalitysoftware.agenticantivirus

import android.annotation.SuppressLint
import android.net.Uri
import android.os.Bundle
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.ScrollView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONObject
import android.view.View
import android.view.ViewGroup
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import com.equalitysoftware.agenticantivirus.ads.AdPacer
import com.equalitysoftware.agenticantivirus.ads.AdUnitRegistry
import com.equalitysoftware.agenticantivirus.ads.AdsConfigParser
import com.equalitysoftware.agenticantivirus.ads.AdsRuntime
import com.equalitysoftware.agenticantivirus.ads.Placement
import com.equalitysoftware.agenticantivirus.ads.RoutePlacement
import com.equalitysoftware.agenticantivirus.billing.ConsoleBridge
import com.equalitysoftware.agenticantivirus.billing.PlayBilling
import kotlinx.coroutines.launch

/**
 * Android client: wraps the accessible web console (same build as the PWA) and adds what only the
 * native app can do — AdMob (consent-first) and Google Play subscriptions verified by the control plane.
 * AdSense is disabled inside the WebView (the console detects the app's user agent).
 */
class MainActivity : AppCompatActivity() {
    private lateinit var web: WebView
    private lateinit var adHost: FrameLayout
    private var ads: AdsRuntime? = null
    private var billing: PlayBilling? = null
    private var pacer = AdPacer(1.0)

    private lateinit var bridge: ConsoleBridge
    private val picker = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri?.scheme == "content") inspect(uri)
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val root = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        web = WebView(this).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.userAgentString = settings.userAgentString + " AgenticAntivirusApp/" + BuildConfig.VERSION_NAME
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f)
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean {
                    if (!req.isForMainFrame) return false
                    if (AavScope.accepts(BuildConfig.CONSOLE_URL, req.url.toString())) return false
                    if (req.hasGesture() && req.url.scheme == "https" &&
                        !Uri.parse(BuildConfig.CONSOLE_URL).host.equals(req.url.host, true)) {
                        runCatching { startActivity(android.content.Intent(android.content.Intent.ACTION_VIEW, req.url)) }
                    }
                    return true
                }

                override fun shouldInterceptRequest(view: WebView, req: WebResourceRequest): android.webkit.WebResourceResponse? {
                    val sameHost = Uri.parse(BuildConfig.CONSOLE_URL).host.equals(req.url.host, true)
                    if ((sameHost || req.isForMainFrame) && !AavScope.accepts(BuildConfig.CONSOLE_URL, req.url.toString())) {
                        return android.webkit.WebResourceResponse("text/plain", "UTF-8", 403,
                            "Outside AAV", emptyMap(), "Outside Agentic Antivirus".byteInputStream())
                    }
                    return null
                }

                override fun onPageStarted(view: WebView, url: String, favicon: android.graphics.Bitmap?) {
                    if (!AavScope.accepts(BuildConfig.CONSOLE_URL, url)) {
                        view.stopLoading()
                        view.removeJavascriptInterface("AavAndroid")
                        view.visibility = View.INVISIBLE
                        finish()
                    }
                }

                override fun onPageFinished(view: WebView, url: String) {
                    if (!AavScope.accepts(BuildConfig.CONSOLE_URL, url)) return
                    lifecycleScope.launch {
                        bridge.entitlement()?.let { pacer = AdPacer(it.adRate); ads?.onRateKnown(pacer) }
                        if (view.url == url) onRoute(Uri.parse(url).path ?: "/")
                    }
                }
            }
        }
        adHost = FrameLayout(this).apply { visibility = View.GONE }
        val tools = LinearLayout(this)
        fun tool(label: String, action: () -> Unit) {
            tools.addView(Button(this).apply {
                text = label
                isAllCaps = false
                setOnClickListener { action() }
            }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        }
        tool("Check file") { picker.launch(arrayOf("*/*")) }
        tool("Scans") { web.loadUrl(BuildConfig.CONSOLE_URL.trimEnd('/') + "/security/") }
        tool("Ask AAV") { advice("") }
        root.addView(tools)
        root.addView(web)
        root.addView(adHost, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        setContentView(root)

        bridge = ConsoleBridge(web, BuildConfig.CONSOLE_URL)
        billing = PlayBilling(this, BuildConfig.PLAY_SUBSCRIPTION_ID, bridge)
        web.addJavascriptInterface(billing!!.jsInterface(), "AavAndroid")

        val cfg = runCatching { AdsConfigParser.parse(assets.open("ads-config.json").bufferedReader().readText()) }.getOrNull()
        ads = AdsRuntime(this, AdUnitRegistry(cfg, BuildConfig.DEBUG)).also { it.start() }
        web.loadUrl(BuildConfig.CONSOLE_URL)
    }

    private fun inspect(uri: Uri) {
        val dialog = AlertDialog.Builder(this).setTitle("Local file check")
            .setMessage("Reading up to 32 MiB on this device…")
            .setNegativeButton("Close", null).show()
        val job = lifecycleScope.launch {
            val report = withContext(Dispatchers.IO) {
                runCatching { contentResolver.openInputStream(uri)?.use { LocalInspection.inspect(it) } }.getOrNull()
            }
            if (!dialog.isShowing) return@launch
            if (report == null) {
                dialog.setMessage("Check incomplete. Choose a readable file up to 32 MiB.")
                return@launch
            }
            dialog.dismiss()
            val result = AlertDialog.Builder(this@MainActivity).setTitle("Local file check")
                .setMessage(report.result + "\n\n" + report.bytes + " bytes\nSHA-256\n" + report.digest +
                    "\n\nHeader and fingerprint only. No file was uploaded.")
                .setPositiveButton("Ask about result") { _, _ ->
                    advice("Local check: " + report.result + " What should I check next?")
                }.setNegativeButton("Close", null)
            if (report.bytes in 1L..LocalInspection.REMOTE_LIMIT.toLong()) {
                result.setNeutralButton("Scan with AAV") { _, _ ->
                    AlertDialog.Builder(this@MainActivity).setTitle("Send this file to AAV?")
                        .setMessage("Upload the selected file to your signed-in AAV server for detection. " +
                            "This scan sends no content to a language model. AAV records the size, engine and result for audit. " +
                            "Only send files you are authorised to share.")
                        .setNegativeButton("Cancel", null)
                        .setPositiveButton("Upload and scan") { _, _ -> scan(uri, report) }.show()
                }
            }
            result.show()
        }
        dialog.setOnDismissListener { job.cancel() }
    }

    private fun scan(uri: Uri, report: FileFinding) {
        val progress = AlertDialog.Builder(this).setTitle("AAV file scan")
            .setMessage("Verifying file and requesting detection…").setNegativeButton("Close", null).show()
        lifecycleScope.launch {
            val bytes = withContext(Dispatchers.IO) {
                runCatching {
                    contentResolver.openInputStream(uri)?.use { LocalInspection.readVerified(it, report) }
                }.getOrNull()
            }
            val data = if (bytes == null) null else try { bridge.scan(bytes) } finally { bytes.fill(0) }
            val verdict = data?.takeIf { it.optString("sha256") == report.digest }?.optString("verdict")
            val summary = when (verdict) {
                "malicious" -> "Detection reported. Do not open the file. Contact your security team."
                "no_match" -> "No rule matched. This does not guarantee the file is safe."
                else -> "Scan incomplete. Check the file, AAV sign-in and scan service. No verdict is available."
            }
            if (!progress.isShowing) return@launch
            progress.dismiss()
            val result = AlertDialog.Builder(this@MainActivity).setTitle("AAV file scan")
                .setNegativeButton("Close", null)
            if (data != null && (verdict == "malicious" || verdict == "no_match")) {
                result.setMessage(summary + "\n\nEngine: " + data.optString("engine") +
                    if (verdict == "malicious") "\nRule: " + data.optString("rule") else "")
                result.setPositiveButton("Ask about result") { _, _ ->
                    advice("File scan: $summary What are appropriate next steps?")
                }
            } else result.setMessage(summary)
            result.show()
        }
    }

    private fun advice(initial: String) {
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(40, 24, 40, 24)
        }
        val input = EditText(this).apply {
            hint = "Ask about incidents, device health or scan coverage"
            filters = arrayOf(android.text.InputFilter.LengthFilter(2000))
            setText(initial)
        }
        val response = TextView(this).apply { accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE }
        box.addView(TextView(this).apply {
            text = "Advice only. Sign in first. Your question goes to AAV and may use your organisation’s model. Leave out secrets. No files are sent."
        })
        box.addView(input)
        if (initial.isEmpty()) box.addView(Button(this).apply {
            text = "Review open incidents"
            setOnClickListener { input.setText("Which incidents and security gaps need attention first? Cite the evidence and suggest safe next steps.") }
        })
        box.addView(response)
        val dialog = AlertDialog.Builder(this).setTitle("Ask AAV")
            .setView(ScrollView(this).apply { addView(box) })
            .setPositiveButton("Ask", null).setNegativeButton("Close", null).show()
        val ask = dialog.getButton(android.content.DialogInterface.BUTTON_POSITIVE)
        var job: kotlinx.coroutines.Job? = null
        dialog.setOnDismissListener { job?.cancel() }
        ask.setOnClickListener {
            val q = input.text.toString().trim()
            if (q.length < 2) { input.error = "Enter a question"; return@setOnClickListener }
            ask.isEnabled = false
            input.isEnabled = false
            response.text = "Checking AAV…"
            job = lifecycleScope.launch {
                val data = bridge.call("POST", "/v1/assistant/advice",
                    JSONObject().put("question", q).put("language", java.util.Locale.getDefault().language).toString())
                response.text = if (data != null && data.optBoolean("advice_only") && data.isNull("action")) {
                    val refs = data.optJSONArray("citations")
                    val evidence = if (refs != null && refs.length() > 0) "\nEvidence: " +
                        (0 until refs.length()).joinToString { refs.optString(it) } else ""
                    data.optString("engine") + "\n" + data.optString("answer") + evidence +
                        "\n\nVerify recommendations. No action was requested."
                } else "Advice unavailable. Check your AAV sign-in, workspace and server version. No action was requested."
                ask.isEnabled = true
                input.isEnabled = true
            }
        }
    }

    private fun onRoute(path: String) {
        val base = Uri.parse(BuildConfig.CONSOLE_URL).path?.trimEnd('/') ?: ""
        val placement: Placement? = RoutePlacement.forPath(path.removePrefix(base).ifEmpty { "/" })
        adHost.removeAllViews()
        adHost.visibility = View.GONE
        if (placement != null && pacer.next()) {
            ads?.banner(placement)?.let { adHost.addView(it); adHost.visibility = View.VISIBLE }
        }
    }

    override fun onDestroy() {
        billing?.close()
        super.onDestroy()
    }

    @Deprecated("Back navigation inside the console")
    override fun onBackPressed() {
        if (web.canGoBack()) web.goBack() else @Suppress("DEPRECATION") super.onBackPressed()
    }
}
