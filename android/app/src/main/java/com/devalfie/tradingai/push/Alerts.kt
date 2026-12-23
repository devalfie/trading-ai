package com.devalfie.tradingai.push

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.devalfie.tradingai.MainActivity

/** Posts alerts. Every notification is VISIBILITY_PRIVATE with a redacted public version. */
object Alerts {
    const val EXTRA_OPEN = "open"
    const val OPEN_ACTIVITY = "activity"

    fun createChannels(context: Context) {
        val manager = context.getSystemService(NotificationManager::class.java) ?: return
        AlertChannel.entries.forEach { c ->
            val importance = when (c) {
                AlertChannel.Critical -> NotificationManager.IMPORTANCE_HIGH
                AlertChannel.Info -> NotificationManager.IMPORTANCE_LOW
                else -> NotificationManager.IMPORTANCE_DEFAULT
            }
            manager.createNotificationChannel(
                NotificationChannel(c.id, c.title, importance).apply {
                    description = c.description
                    lockscreenVisibility = android.app.Notification.VISIBILITY_PRIVATE
                },
            )
        }
    }

    fun permitted(context: Context): Boolean =
        Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU ||
            ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED

    fun cancel(context: Context, activityId: Long) =
        NotificationManagerCompat.from(context).cancel((activityId % Int.MAX_VALUE).toInt())

    fun post(context: Context, alert: PlannedAlert) {
        if (!permitted(context)) return
        val open = PendingIntent.getActivity(
            context, 0,
            Intent(context, MainActivity::class.java).putExtra(EXTRA_OPEN, OPEN_ACTIVITY)
                .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val public = NotificationCompat.Builder(context, alert.channel.id)
            .setSmallIcon(android.R.drawable.stat_notify_more)
            .setContentTitle("Trading AI")
            .setContentText(alert.publicText)
            .build()
        val notification = NotificationCompat.Builder(context, alert.channel.id)
            .setSmallIcon(android.R.drawable.stat_notify_more)
            .setContentTitle(alert.title)
            .setContentText(alert.text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(alert.text))
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .setPublicVersion(public)
            .setCategory(if (alert.channel == AlertChannel.Critical) NotificationCompat.CATEGORY_ALARM else NotificationCompat.CATEGORY_STATUS)
            .setContentIntent(open)
            .setAutoCancel(true)
            .build()
        runCatching { NotificationManagerCompat.from(context).notify((alert.activityId % Int.MAX_VALUE).toInt(), notification) }
    }
}
