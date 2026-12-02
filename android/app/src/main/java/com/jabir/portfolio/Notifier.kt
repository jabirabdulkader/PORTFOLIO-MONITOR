package com.jabir.portfolio

import android.annotation.SuppressLint
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat

object Notifier {
    private const val CH = "alerts"

    fun enabled(ctx: Context): Boolean = NotificationManagerCompat.from(ctx).areNotificationsEnabled()

    private fun channel(ctx: Context) {
        if (Build.VERSION.SDK_INT >= 26) {
            val nm = ctx.getSystemService(NotificationManager::class.java)
            if (nm != null && nm.getNotificationChannel(CH) == null) {
                val c = NotificationChannel(CH, "Portfolio alerts", NotificationManager.IMPORTANCE_DEFAULT)
                c.description = "Price alerts, red-flag news, results, SIP and EMI reminders, daily summary"
                nm.createNotificationChannel(c)
            }
        }
    }

    @SuppressLint("MissingPermission")
    fun post(ctx: Context, key: String, title: String, text: String, open: String) {
        if (!enabled(ctx)) return
        channel(ctx)
        val i = Intent(ctx, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
            putExtra("open", open)
        }
        val pi = PendingIntent.getActivity(
            ctx, key.hashCode(), i,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val n = NotificationCompat.Builder(ctx, CH)
            .setSmallIcon(R.drawable.ic_notify)
            .setColor(0xFF0B5D4F.toInt())
            .setContentTitle(title)
            .setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(text))
            .setContentIntent(pi)
            .setAutoCancel(true)
            .build()
        try {
            NotificationManagerCompat.from(ctx).notify(key.hashCode(), n)
        } catch (e: SecurityException) { }
    }
}
