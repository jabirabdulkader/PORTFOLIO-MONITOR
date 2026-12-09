package com.jabir.portfolio

import android.content.Context
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.time.LocalDate
import java.time.ZoneId
import java.time.ZonedDateTime
import java.util.Locale
import java.util.concurrent.TimeUnit
import kotlin.math.abs

/**
 * Runs about every 30 minutes in the background, even when the app is closed.
 * The app sends it a list of what to watch (setAlerts); this checks prices,
 * the research engine file and due dates, and posts notifications.
 */
class AlertWorker(ctx: Context, params: WorkerParameters) : Worker(ctx, params) {

    override fun doWork(): Result {
        try { check(applicationContext, false) } catch (e: Exception) { }
        return Result.success()
    }

    companion object {
        private const val UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"
        private val IST: ZoneId = ZoneId.of("Asia/Kolkata")

        fun schedule(ctx: Context) {
            val req = PeriodicWorkRequestBuilder<AlertWorker>(30, TimeUnit.MINUTES)
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .build()
            WorkManager.getInstance(ctx).enqueueUniquePeriodicWork("alerts", ExistingPeriodicWorkPolicy.UPDATE, req)
        }

        fun runNow(ctx: Context) {
            val req = OneTimeWorkRequestBuilder<AlertWorker>()
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .build()
            WorkManager.getInstance(ctx).enqueueUniqueWork("alerts-now", ExistingWorkPolicy.REPLACE, req)
        }

        private fun get(url: String): String? = try {
            val c = URL(url).openConnection() as HttpURLConnection
            c.connectTimeout = 15_000
            c.readTimeout = 30_000
            c.setRequestProperty("User-Agent", UA)
            c.setRequestProperty("Accept", "application/json, */*")
            val code = c.responseCode
            val t = if (code in 200..299) c.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() } else null
            c.disconnect()
            t
        } catch (e: Exception) { null }

        private fun money(v: Double): String {
            val a = abs(v)
            val s = when {
                a >= 1e7 -> String.format(Locale.US, "%.2f Cr", a / 1e7)
                a >= 1e5 -> String.format(Locale.US, "%.2f L", a / 1e5)
                else -> String.format(Locale.US, "%,.0f", a)
            }
            return (if (v < 0) "-₹" else "₹") + s
        }

        private fun pct(v: Double) = (if (v >= 0) "+" else "") + String.format(Locale.US, "%.1f%%", v)

        /** Latest price and previous close. */
        private fun quote(it: JSONObject): Pair<Double, Double?>? {
            return if (it.optString("kind") == "f") {
                val code = it.optString("code")
                val from = LocalDate.now(IST).minusDays(14)
                val txt = get("https://api.mfapi.in/mf/" + URLEncoder.encode(code, "UTF-8") + "?startDate=" + from + "&endDate=" + LocalDate.now(IST))
                    ?: get("https://api.mfapi.in/mf/" + URLEncoder.encode(code, "UTF-8"))
                    ?: return null
                val d = JSONObject(txt).optJSONArray("data") ?: return null
                if (d.length() == 0) return null
                val p = d.getJSONObject(0).optString("nav").toDoubleOrNull() ?: return null
                val prev = if (d.length() > 1) d.getJSONObject(1).optString("nav").toDoubleOrNull() else null
                Pair(p, prev)
            } else {
                val ys = it.optString("ysym")
                if (ys.isEmpty()) return null
                val txt = get("https://query1.finance.yahoo.com/v8/finance/chart/" + URLEncoder.encode(ys, "UTF-8") + "?range=1d&interval=1d") ?: return null
                val m = JSONObject(txt).getJSONObject("chart").getJSONArray("result").getJSONObject(0).getJSONObject("meta")
                val p = m.optDouble("regularMarketPrice", Double.NaN)
                if (p.isNaN()) return null
                val prev = m.optDouble("chartPreviousClose", Double.NaN)
                Pair(p, if (prev.isNaN()) null else prev)
            }
        }

        fun check(ctx: Context, test: Boolean) {
            val sp = ctx.getSharedPreferences("alerts", Context.MODE_PRIVATE)
            val raw = sp.getString("spec", null) ?: return
            val spec = JSONObject(raw)
            val pref = spec.optJSONObject("prefs") ?: JSONObject()
            val on = { k: String -> pref.optBoolean(k, true) }
            val sentArr = try { JSONArray(sp.getString("sent", "[]")) } catch (e: Exception) { JSONArray() }
            val sent = LinkedHashSet<String>()
            for (i in 0 until sentArr.length()) sent.add(sentArr.optString(i))
            val notify = { key: String, title: String, body: String, open: String ->
                if (sent.add(key)) Notifier.post(ctx, key, title, body, open)
            }

            val nowIst = ZonedDateTime.now(IST)
            val today = nowIst.toLocalDate()
            val local = ZonedDateTime.now()
            val weekday = nowIst.dayOfWeek.value <= 5
            val mins = nowIst.hour * 60 + nowIst.minute

            // ---- prices: alerts during market hours, MF alerts and summary in the evening
            val items = spec.optJSONArray("items") ?: JSONArray()
            val summaryKey = "sum:$today"
            val wantSummary = on("summary") && weekday && mins >= 21 * 60 + 30 && !sent.contains(summaryKey)
            val inMarket = weekday && mins in (9 * 60 + 20)..(16 * 60 + 30)
            val mfTime = mins >= 21 * 60 || mins < 9 * 60
            var value = 0.0
            var change = 0.0
            val moves = ArrayList<Pair<String, Double>>()
            for (i in 0 until items.length()) {
                val it = items.getJSONObject(i)
                val alerts = it.optJSONArray("alerts") ?: JSONArray()
                val isMf = it.optString("kind") == "f"
                val needAlert = on("price") && alerts.length() > 0 && (test || (if (isMf) mfTime else inMarket))
                val needSum = wantSummary && it.optBoolean("inr", true)
                val zone = it.optJSONObject("zone")
                val needZone = on("zones") && zone != null && !isMf && (test || inMarket)
                if (!needAlert && !needSum && !needZone) continue
                val q = try { quote(it) } catch (e: Exception) { null } ?: continue
                val (p, prev) = q
                val name = it.optString("name")
                val open = it.optString("open", "").ifEmpty { "holding:" + it.optString("id") }
                if (needZone && zone != null) {
                    val lo = zone.optDouble("lo", Double.NaN)
                    val hi = zone.optDouble("hi", Double.NaN)
                    val stop = zone.optDouble("stop", Double.NaN)
                    val res = zone.optDouble("res", Double.NaN)
                    val v = zone.optString("v")
                    val sc = zone.optInt("sc", 0)
                    val held = zone.optBoolean("held", false)
                    val zk = "z:" + it.optString("id") + ":"
                    if (!stop.isNaN() && p < stop)
                        notify(zk + "stop:" + today, "$name fell below support",
                            "$name is at ${money(p)}, below the stop-loss level ${money(stop)}" + (if (!lo.isNaN()) " (support ${money(lo)})" else "") +
                                ". " + (if (held) "Review this holding." else "Wait: don't buy a falling stock."), open)
                    else if (!lo.isNaN() && !hi.isNaN() && p <= hi && sc >= 50 && v != "Sell" && v != "Reduce")
                        notify(zk + "buy:" + today, "$name is in its buy zone",
                            "$name is at ${money(p)}, inside the buy zone ${money(lo)}–${money(hi)}. Verdict: $v (score $sc). Stop loss ${money(stop)}.", open)
                    else if (!res.isNaN() && p >= res * 0.99) {
                        val zoneTxt = if (!lo.isNaN()) " ${money(lo)}–${money(hi)}." else "."
                        val advice = if (held && (v == "Reduce" || v == "Sell")) "Consider booking some profit." else "Don't add now; wait for the buy zone$zoneTxt"
                        notify(zk + "top:" + today, "$name is near resistance", "$name is at ${money(p)}, near resistance ${money(res)}. $advice", open)
                    }
                }
                if (needAlert) for (j in 0 until alerts.length()) {
                    val a = alerts.getJSONObject(j)
                    val v = a.optDouble("v", Double.NaN)
                    if (v.isNaN()) continue
                    val key = "a:" + it.optString("id") + ":" + a.optString("type") + ":" + v + ":" + today
                    when (a.optString("type")) {
                        "above" -> if (p >= v) notify(key, "$name above your alert", "$name is at ${money(p)}, above your alert of ${money(v)}.", open)
                        "below" -> if (p <= v) notify(key, "$name below your alert", "$name is at ${money(p)}, below your alert of ${money(v)}.", open)
                        "drop" -> if (prev != null && prev > 0 && (p / prev - 1) * 100 <= -v)
                            notify(key, "$name fell ${pct((p / prev - 1) * 100)} today", "$name is at ${money(p)}; your alert was a ${v}% fall in a day.", open)
                        "gain" -> {
                            val avg = it.optDouble("avg", Double.NaN)
                            if (!avg.isNaN() && avg > 0 && (p / avg - 1) * 100 >= v)
                                notify("a:" + it.optString("id") + ":gain:" + v, "$name reached your profit target", "$name is up ${pct((p / avg - 1) * 100)} on your cost (target ${v}%).", open)
                        }
                    }
                }
                if (needSum && prev != null) {
                    val u = it.optDouble("units", 0.0)
                    value += u * p
                    change += u * (p - prev)
                    if (prev > 0) moves.add(Pair(name, (p / prev - 1) * 100))
                }
            }
            if (wantSummary && value > 0) {
                val base = value - change
                val best = moves.maxByOrNull { it.second }
                val worst = moves.minByOrNull { it.second }
                val body = StringBuilder("Market holdings now ${money(value)}.")
                if (best != null) body.append(" Best: ${best.first} ${pct(best.second)}.")
                if (worst != null && worst != best) body.append(" Worst: ${worst.first} ${pct(worst.second)}.")
                notify(summaryKey, "Today ${if (change >= 0) "+" else "-"}${money(abs(change)).removePrefix("-")} (${pct(if (base > 0) change / base * 100 else 0.0)})", body.toString(), "home")
            }

            // ---- dates the app worked out: SIP, EMI, FD maturity
            if (on("dates") && local.hour >= 8) {
                val dates = spec.optJSONArray("dates") ?: JSONArray()
                val lt = local.toLocalDate()
                for (i in 0 until dates.length()) {
                    val d = dates.getJSONObject(i)
                    val day = try { LocalDate.parse(d.optString("d")) } catch (e: Exception) { null } ?: continue
                    if (!lt.isBefore(day) && !lt.isAfter(day.plusDays(2)))
                        notify("d:" + d.optString("id"), d.optString("title"), d.optString("body"), d.optString("open", "events"))
                }
            }

            // ---- research engine: red-flag news, results and dividends tomorrow
            val eng = spec.optJSONObject("engine")
            if (eng != null && (on("news") || on("results") || on("opps") || on("vchg")) && local.hour >= 8 &&
                (test || System.currentTimeMillis() - sp.getLong("engAt", 0L) > 3 * 3600_000L)) {
                val u = eng.optString("url")
                val txt = if (u.isNotEmpty()) get(u + (if (u.contains("?")) "&" else "?") + "t=" + System.currentTimeMillis() / 600_000) else null
                if (txt != null) {
                    sp.edit().putLong("engAt", System.currentTimeMillis()).apply()
                    val e = JSONObject(txt)
                    val news = e.optJSONObject("news") ?: JSONObject()
                    val ev = e.optJSONObject("ev") ?: JSONObject()
                    val stocks = e.optJSONObject("stocks") ?: JSONObject()
                    val syms = eng.optJSONArray("syms") ?: JSONArray()
                    val ids = eng.optJSONObject("ids") ?: JSONObject()
                    val tomorrow = today.plusDays(1).toString()
                    // new opportunities from the daily Nifty 500 scan
                    if (on("opps") && !test) {
                        val opp = e.optJSONArray("opp") ?: JSONArray()
                        val day = e.optString("day")
                        var n = 0
                        for (i in 0 until opp.length()) {
                            if (n >= 3) break
                            val o = opp.optJSONObject(i) ?: continue
                            val s = o.optString("s")
                            val key = "o:$s:$day"
                            if (sent.contains(key)) continue
                            val s1 = o.optDouble("s1", Double.NaN)
                            notify(key, "Opportunity: ${o.optString("n")} at support",
                                "Score ${o.optInt("sc")}/100. Price ${money(o.optDouble("px"))}" + (if (!s1.isNaN()) " near support ${money(s1)}" else "") + ". Tap for the full check.", "idea:$s")
                            n++
                        }
                    }
                    // verdict changes for held and watched stocks
                    if (on("vchg")) {
                        val old = try { JSONObject(sp.getString("verd", "{}")) } catch (x: Exception) { JSONObject() }
                        for (i in 0 until syms.length()) {
                            val s = syms.optString(i)
                            val st = stocks.optJSONObject(s) ?: continue
                            val v = st.optJSONObject("sr")?.optString("v") ?: continue
                            if (v.isEmpty()) continue
                            val was = old.optString(s, "")
                            if (was.isNotEmpty() && was != v)
                                notify("v:$s:$v:$today", "${st.optString("n", s)}: $was → $v", "The verdict changed after the latest research data. Tap to see why.", if (ids.has(s)) "holding:" + ids.optString(s) else "idea:$s")
                            old.put(s, v)
                        }
                        sp.edit().putString("verd", old.toString()).apply()
                    }
                    for (i in 0 until syms.length()) {
                        val s = syms.optString(i)
                        val nm = stocks.optJSONObject(s)?.optString("n") ?: s
                        val open = if (ids.has(s)) "holding:" + ids.optString(s) else "events"
                        if (on("news")) {
                            val L = news.optJSONArray(s) ?: JSONArray()
                            for (j in 0 until L.length()) {
                                val n = L.getJSONObject(j)
                                val red = n.optJSONArray("red")
                                val d = try { LocalDate.parse(n.optString("d")) } catch (x: Exception) { null }
                                if (red != null && red.length() > 0 && d != null && !d.isBefore(today.minusDays(2)))
                                    notify("n:" + n.optString("u").hashCode(), "Red-flag news: $nm", n.optString("t"), open)
                            }
                        }
                        if (on("results")) {
                            val L = ev.optJSONArray(s) ?: JSONArray()
                            for (j in 0 until L.length()) {
                                val v = L.optJSONArray(j) ?: continue
                                val d = v.optString(0)
                                val type = v.optString(1)
                                if (d == tomorrow && type in setOf("Results", "Dividend", "Bonus", "Split", "Buyback", "Rights"))
                                    notify("e:$s:$d:$type", "$nm: $type tomorrow", v.optString(2), open)
                            }
                        }
                    }
                }
            }

            if (test) Notifier.post(ctx, "test:" + System.currentTimeMillis(), "My Portfolio", "Notifications are working. Alerts are checked about once an hour.", "notif")

            val keep = sent.toList().takeLast(400)
            sp.edit().putString("sent", JSONArray(keep).toString()).apply()
        }
    }
}
